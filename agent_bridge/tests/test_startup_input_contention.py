"""Start a desktop conversation while another worker owns its speculative preparation."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import Event as Signal
from threading import get_ident
from time import monotonic, sleep
from typing import BinaryIO, Literal, cast

import pytest
from agent.runtime import RunOutcome
from agent.sessions.business_index import reads
from agent.sessions.errors import (
    SessionCorruptError,
    SessionPersistError,
    SessionWriterConflictError,
)
from agent.sessions.execution_cache.revision import revision
from agent.sessions.query import CancelCheck
from agent.sessions.recovery import ToolTransactionReconciler
from agent.sessions.steering import received_input_event
from agent.sessions.store_types import SourceVersion
from agent_bridge.app import _make_lifespan
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.routes.meta import register_routes as register_meta_routes
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_human_input import make_runtime

from agent import Event, JsonlSessionStore, Session, SessionManager
from llm_providers import (
    LanguageModel,
    LLMStreamEvent,
    LLMTextDelta,
    LLMTurnDone,
    ModelRequest,
    ModelRuntimeConfig,
)


class RecordingModel:
    context_window = 128_000

    def __init__(self) -> None:
        self.calls: list[ModelRequest] = []

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.calls.append(request)
        yield LLMTextDelta(text="ok")
        yield LLMTurnDone(stop_reason="end_turn")


def seed_committed_conversation(tmp_path: Path, turns: int) -> Session:
    runtime, first, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, RecordingModel()))
    try:
        session = first.create("default", runtime.default_model, session_id="room")
        conv = first.start_conversation(session)
        for i in range(turns):
            list(conv.stream(f"earlier turn {i}"))
        return session
    finally:
        first.close()


def wait_for_ready_preparation(manager: SessionManager, sid: str) -> None:
    assert manager.prepare_execution(sid) == "preparing"
    deadline = monotonic() + 10
    while manager.preparation_status(sid) == "preparing" and monotonic() < deadline:
        sleep(0.01)
    assert manager.preparation_status(sid) == "ready"


@pytest.mark.parametrize("shared", [False, True])
def test_blocked_startup_recovery_yields_to_input_and_exits_before_runtime_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    model = RecordingModel()
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    session = manager.create("default", runtime.default_model, session_id="room")
    store = cast(JsonlSessionStore, runtime.persistent_store)
    service = SessionRequestService(runtime)
    runtime = replace(
        runtime,
        session_request_service=service,
        transaction_reconciler=ToolTransactionReconciler(store, runtime_instance_id="new"),
    )
    if shared:
        manager._transaction_reconciler = runtime.transaction_reconciler
    reading, stopped, completed = Signal(), Signal(), Signal()
    reads = []
    service.add_terminal_listener(lambda *_: completed.set())
    worker: int | None = None
    verify, read = store.load_verified_business, store._read_snapshot_bytes

    def verify_in_worker(sid: str, *, cancel_check: CancelCheck) -> Session:
        nonlocal worker
        reads.append(sid)
        worker = get_ident()
        return verify(sid, cancel_check=cancel_check)

    def block_snapshot(reader: BinaryIO, length: int, check: CancelCheck) -> Iterator[bytes]:
        if get_ident() == worker:
            assert check is not None
            reading.set()
            deadline = monotonic() + 20
            while monotonic() < deadline:
                try:
                    check()
                except Exception:
                    stopped.set()
                    raise
                sleep(0.01)
            pytest.fail("runtime never stopped its startup reader")
        yield from read(reader, length, check)

    monkeypatch.setattr(store, "load_verified_business", verify_in_worker)
    monkeypatch.setattr(store, "_read_snapshot_bytes", block_snapshot)
    close_manager = manager.close

    def close_after_reader() -> None:
        assert stopped.is_set()
        close_manager()

    monkeypatch.setattr(manager, "close", close_after_reader)
    app = FastAPI(lifespan=_make_lifespan(runtime))
    register_routes(app, runtime)
    with TestClient(app) as client:
        assert reading.wait(10)
        response = client.post(
            "/ag-ui/input/targeted",
            json={
                "thread_id": "room",
                "run_id": "first",
                "messages": [{"id": "input", "role": "user", "content": "hello"}],
                "tools": [],
                "context": [],
                "state": {},
                "forwarded_props": {
                    "inputTarget": {"kind": "existing", "createdAt": session.created_at.isoformat()}
                },
            },
        )
        assert response.status_code == 200, response.text
        assert completed.wait(10) and len(model.calls) == 1
        if shared:
            assert stopped.wait(2)
        else:
            assert not stopped.is_set()
    assert stopped.is_set() and reads == ["room"]


@pytest.mark.parametrize("shutdown", [False, True])
def test_deferred_recovery_drains_other_sessions_and_retries_unbound_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shutdown: bool
) -> None:
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, RecordingModel()))
    store = cast(JsonlSessionStore, runtime.persistent_store)
    rec = ToolTransactionReconciler(store, runtime_instance_id="current")
    manager._transaction_reconciler = rec
    session = manager.create("default", runtime.default_model, session_id="room")
    manager.create("default", runtime.default_model, session_id="other")
    store.append_event(
        "room",
        Event(
            "run_started",
            "old",
            session.created_at,
            {"run_id": "lost"},
            {"owner_runtime_instance_id": "previous"},
        ),
    )
    waiting, scanned_other, stop = Signal(), Signal(), Signal()
    verify = store.load_verified_business

    def observe(sid: str, *, cancel_check: CancelCheck) -> Session:
        result = verify(sid, cancel_check=cancel_check)
        if sid == "other":
            scanned_other.set()
        return result

    status = manager.startup_recovery_status

    def binding(
        owner: ToolTransactionReconciler, sid: str, created_at: datetime
    ) -> Literal["idle", "binding", "resident"]:
        result = status(owner, sid, created_at)
        if result == "binding":
            waiting.set()
        return result

    monkeypatch.setattr(store, "load_verified_business", observe)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with manager.foreground_execution("room"):
                future = pool.submit(
                    rec.reconcile_known_sessions,
                    mutation=manager.mutation,
                    binding_status=binding,
                    stopping=stop,
                )
                assert waiting.wait(5) and scanned_other.wait(5)
                assert not future.done()
                assert store.load("room").events[-1].type == "run_started"
                if shutdown:
                    stop.set()
                    assert len(future.result(timeout=2)) == 1
            if not shutdown:
                reports = future.result(timeout=5)
                assert len(reports) == 2 and not any(r.failed for r in reports)
                assert sum(r.appended_run_terminals for r in reports) == 1
        assert store.load("room").events[-1].type == ("run_started" if shutdown else "run_terminal")
    finally:
        manager.close()


def test_targeted_input_can_claim_preload_after_index_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = RecordingModel()
    outcomes: list[RunOutcome] = []
    preload_started, release_preload, preload_timed_out, terminal = (
        Signal(),
        Signal(),
        Signal(),
        Signal(),
    )

    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    session = manager.create("default", runtime.default_model, session_id="room")
    store = cast(JsonlSessionStore, runtime.persistent_store)
    assert store.reader.event("room", "room") is not None
    load_preparation = manager._load_for_preparation

    def pause_preload(sid: str, cancel_check: CancelCheck) -> Session:
        # ExecutionPreparation holds a real writer lease by the time it calls this loader.
        if cancel_check is not None:
            preload_started.set()
            if not release_preload.wait(20):
                preload_timed_out.set()
                raise TimeoutError("test did not release paused preload")
            cancel_check()
        return load_preparation(sid, cancel_check)

    monkeypatch.setattr(manager, "_load_for_preparation", pause_preload)
    service = SessionRequestService(runtime)

    def complete(sid: str, run_id: str, outcome: RunOutcome, reason: str) -> None:
        outcomes.append(outcome)
        terminal.set()

    service.add_terminal_listener(complete)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    body = {
        "thread_id": "room",
        "run_id": "run",
        "messages": [{"id": "first", "role": "user", "content": "hello"}],
        "tools": [],
        "context": [],
        "state": {},
        "forwarded_props": {
            "inputTarget": {"kind": "existing", "createdAt": session.created_at.isoformat()}
        },
    }
    endpoint = "/ag-ui/input/targeted"
    engine.start()
    try:
        assert manager.prepare_execution("room") == "preparing"
        assert preload_started.wait(10)
        with TestClient(app) as http:
            with closing(
                sqlite3.connect(store._business_index.path("room"), check_same_thread=False)
            ) as writer:
                assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
                writer.execute("BEGIN EXCLUSIVE")
                unseen = http.post(endpoint + "/receipt", json=body)
                assert unseen.status_code == 503, unseen.text
                assert not model.calls and not outcomes

                # Drop the index writer once the foreground actually sees SQLite BUSY.
                with monkeypatch.context() as contention:
                    contention.setattr(reads, "sleep", lambda seconds: writer.rollback())
                    receipt = http.post(endpoint, json=body)
                assert not writer.in_transaction
            assert receipt.status_code == 200, receipt.text
            assert receipt.json()["ownerRunId"] == "run"
            assert terminal.wait(10)
            assert outcomes == [RunOutcome.COMPLETED]
            assert not preload_timed_out.is_set()

            # The client might have missed that first response. An index lock during
            # confirmation keeps the receipt unknown without triggering another execution.
            # Projection publication may have installed a fresh WAL database.
            with closing(sqlite3.connect(store._business_index.path("room"))) as confirmer:
                assert confirmer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
                confirmer.execute("BEGIN EXCLUSIVE")
                committed = http.post(endpoint + "/receipt", json=body)
                assert committed.status_code == 503, committed.text
            assert http.post(endpoint + "/receipt", json=body).json() == receipt.json()
            assert http.post(endpoint, json=body).json() == receipt.json()
        assert len(model.calls) == 1
        events = JsonlSessionStore(store.base_dir).load("room").events
        assert [e.uuid for e in events if e.type == "user_input_received"] == ["first"]
        assert [e.payload["message_ids"] for e in events if e.type == "input_applied"] == [
            ["first"]
        ]
    finally:
        release_preload.set()
        engine.stop()
        manager.close()


@pytest.mark.parametrize("read_page", [True, False])
def test_missing_index_admits_once_without_building_display_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read_page: bool
) -> None:
    session = seed_committed_conversation(tmp_path, 2)
    sid = session.session_id
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    store = cast(JsonlSessionStore, runtime.persistent_store)
    store.discard_business_index(sid)
    if read_page:
        store.history_window(sid, turn_limit=10)
    service = SessionRequestService(runtime)
    terminal = Signal()
    service.add_terminal_listener(lambda *_: terminal.set())
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    body = {
        "thread_id": sid,
        "run_id": "next",
        "messages": [{"id": "first", "role": "user", "content": "continue"}],
        "tools": [],
        "context": [],
        "state": {},
        "forwarded_props": {
            "inputTarget": {"kind": "existing", "createdAt": session.created_at.isoformat()}
        },
    }
    endpoint = "/ag-ui/input/targeted"
    rebuilds = []
    validation_states = []
    validate = store._business_index.rebuild_receipts

    def record_validation(*args: object, **kwargs: object) -> bool:
        validation_states.append(manager.preparation_status(sid))
        return validate(*args, **kwargs)  # type: ignore[arg-type]

    entering, release, received = Signal(), Signal(), Signal()
    append = manager.append_received_input
    rebuild = store._business_index.rebuild_stream

    def pause_append(*args: object, **kwargs: object) -> Event:
        entering.set()
        assert release.wait(10)
        event = append(*args, **kwargs)  # type: ignore[arg-type]
        received.set()
        return event

    def after_receipt_only(*args: object, **kwargs: object) -> bool:
        rebuilds.append(received.is_set())
        assert received.is_set(), "input admission built the complete business index"
        return rebuild(*args, **kwargs)  # type: ignore[arg-type]

    engine.start()
    try:
        with monkeypatch.context() as patch, TestClient(app) as http:
            patch.setattr(store._business_index, "rebuild_stream", after_receipt_only)
            patch.setattr(store._business_index, "rebuild_receipts", record_validation)
            patch.setattr(manager, "append_received_input", pause_append)
            with ThreadPoolExecutor(max_workers=2) as pool:
                submitted = pool.submit(http.post, endpoint, json=body)
                try:
                    assert entering.wait(5)
                    checking = pool.submit(http.post, endpoint + "/receipt", json=body)
                    other = {**body, "messages": [{"id": "other", "role": "user", "content": "x"}]}
                    assert http.post(endpoint + "/receipt", json=other).status_code == 404
                    assert not checking.done()
                finally:
                    release.set()
                response = submitted.result(timeout=10)
                assert checking.result(timeout=10).json() == response.json()
            assert response.status_code == 200, response.text
            assert terminal.wait(10)
            changed = {
                **body,
                "messages": [{"id": "first", "role": "user", "content": "different"}],
            }
            assert http.post(endpoint + "/receipt", json=changed).status_code == 409
            assert http.post(endpoint + "/receipt", json=body).json() == response.json()
            assert http.post(endpoint, json=body).json() == response.json()
            assert len(model.calls) == 1
            assert rebuilds == [True]
            assert validation_states == ["preparing"]
        events = store.query(sid).events
        assert [e.uuid for e in events if e.type == "user_input_received"] == ["first"]
        assert [e.payload["message_ids"] for e in events if e.type == "input_applied"] == [
            ["first"]
        ]
    finally:
        engine.stop()
        manager.close()


def test_prepare_polling_cannot_restart_during_foreground_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = seed_committed_conversation(tmp_path, 1)
    sid = original.session_id
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    manager.create("default", runtime.default_model, session_id="other")
    store = cast(JsonlSessionStore, runtime.persistent_store)
    service = SessionRequestService(runtime)
    done = Signal()
    service.add_terminal_listener(lambda *_: done.set())
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    register_meta_routes(app, runtime)
    path = f"/v1/sessions/{sid}/prepare"
    loading, resume, verifying, finish = (Signal() for _ in range(4))
    load = store.load_execution
    verify = store.revalidate_execution_snapshot
    loads: list[str] = []

    def pause_load(session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        loads.append(session_id)
        if session_id == sid:
            loading.set()
            assert resume.wait(15)
        return load(session_id, cancel_check=cancel_check)

    def pause_verify(session: Session, *, cancel_check: CancelCheck = None) -> bool:
        verifying.set()
        assert finish.wait(15)
        return verify(session, cancel_check=cancel_check)

    monkeypatch.setattr(store, "load_execution", pause_load)
    monkeypatch.setattr(store, "revalidate_execution_snapshot", pause_verify)
    engine.start()
    try:
        with TestClient(app) as http:
            response = http.post(
                "/ag-ui/input/targeted",
                json={
                    "thread_id": sid,
                    "run_id": "next",
                    "messages": [{"id": "first", "role": "user", "content": "continue"}],
                    "tools": [],
                    "context": [],
                    "state": {},
                    "forwarded_props": {
                        "inputTarget": {
                            "kind": "existing",
                            "createdAt": original.created_at.isoformat(),
                        }
                    },
                },
            )
            assert response.status_code == 200, response.text
            assert loading.wait(5)
            wait_for_ready_preparation(manager, "other")
            for paused, release in ((loading, resume), (verifying, finish)):
                assert paused.wait(5)
                assert http.get(path).json()["state"] == "preparing"
                assert http.post(path).json()["state"] == "preparing"
                assert http.delete(path).status_code == 200
                assert http.get(path).json()["state"] == "preparing"
                assert http.post(path).json()["state"] == "preparing"
                assert manager.preparation_status("other") == "ready"
                release.set()
            assert done.wait(10)
            assert http.get(path).json()["state"] == "ready"
            assert http.post(path).json()["state"] == "ready"
        assert loads == [sid, "other"]
        assert len(model.calls) == 1
    finally:
        resume.set()
        finish.set()
        engine.stop()
        manager.close()


@pytest.mark.parametrize(("turns", "change_model"), [(1, False), (12, True)])
def test_targeted_first_input_advances_verified_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turns: int, change_model: bool
) -> None:
    original = seed_committed_conversation(tmp_path, turns)
    model = RecordingModel()
    selected_models: list[str] = []

    def configure(config: ModelRuntimeConfig) -> LanguageModel:
        selected_models.append(config.model_id)
        return cast(LanguageModel, model)

    runtime, manager, engine = make_runtime(tmp_path, configure)
    store = cast(JsonlSessionStore, runtime.persistent_store)
    service = SessionRequestService(runtime)
    terminal = Signal()
    service.add_terminal_listener(lambda *_: terminal.set())
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    engine.start()
    try:
        wait_for_ready_preparation(manager, original.session_id)
        props: dict[str, object] = {
            "inputTarget": {"kind": "existing", "createdAt": original.created_at.isoformat()}
        }
        if change_model:
            props.update(
                applyModelConfig=True,
                modelConfig={"model": "kimi/kimi-k2.6", "reasoningPreset": "off"},
            )

        def fail_replay(*args: object, **kwargs: object) -> None:
            raise AssertionError("startup input attempted to re-read already verified history")

        monkeypatch.setattr(store, "load_execution", fail_replay)
        monkeypatch.setattr(store, "iter_events", fail_replay)
        monkeypatch.setattr(store, "_hash_source", fail_replay)
        body = {
            "thread_id": "room",
            "run_id": "next",
            "messages": [{"id": "first", "role": "user", "content": "continue the conversation"}],
            "tools": [],
            "context": [],
            "state": {},
            "forwarded_props": props,
        }
        with TestClient(app) as http:
            receipt = http.post("/ag-ui/input/targeted", json=body)
            assert receipt.status_code == 200, receipt.text
            assert terminal.wait(10)
            result = engine.get_run_snapshot("next")
            assert result is not None and result.outcome is RunOutcome.COMPLETED
            assert http.post("/ag-ui/input/targeted/receipt", json=body).json() == receipt.json()
        (request,) = model.calls
        assert selected_models[-1] == ("kimi/kimi-k2.6" if change_model else original.current_model)
        user_messages = [
            item.get("content") for item in request.messages if item.get("role") == "user"
        ]
        assert "earlier turn 0" in user_messages
        assert "continue the conversation" in user_messages
    finally:
        engine.stop()
        manager.close()


@pytest.mark.parametrize("cancel_during_append", [True, False])
def test_committed_append_preserves_proof_only_while_preparation_is_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_during_append: bool
) -> None:
    original = seed_committed_conversation(tmp_path, 1)
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, RecordingModel()))
    store = cast(JsonlSessionStore, runtime.persistent_store)
    sid = original.session_id
    entered, release = Signal(), Signal()
    event = received_input_event(
        "pending", "next", {"content": "hello"}, request_fingerprint="p", source={}
    )
    append = store.append_prepared_event

    def wait_after_fsync(
        sid: str, item: Event, version: SourceVersion
    ) -> tuple[SourceVersion, str] | None:
        result = append(sid, item, version)
        entered.set()
        assert release.wait(15)
        return result

    try:
        wait_for_ready_preparation(manager, sid)
        monkeypatch.setattr(store, "append_prepared_event", wait_after_fsync)
        with ThreadPoolExecutor(1) as pool, monkeypatch.context() as append_guard:
            append_guard.setattr(
                store, "_hash_source", lambda *_: pytest.fail("append rescanned the journal")
            )
            pending = pool.submit(manager.append_received_input, sid, event)
            try:
                assert entered.wait(10)
                if cancel_during_append:
                    manager.cancel_preparation(sid)
            finally:
                release.set()
            assert pending.result(timeout=10).uuid == "pending"
        if cancel_during_append:
            assert manager.preparation_status(sid) == "idle"
            store.acquire_writer_lease(sid).release()
            assert store.reader.event(sid, "pending") is not None
        else:
            ready = manager.open_for_execution(sid)
            version = ready.loaded_source_version
            path = store.base_dir / f"{sid}.jsonl"
            source = path.read_bytes()
            assert version is not None and version[2] == len(source)
            with path.open("rb") as journal:
                anchor = revision(journal, version, len(source))
            assert ready.execution_snapshot_digest in (anchor.token, sha256(source).hexdigest())
            manager.cancel_preparation(sid)
            altered = source.replace(b'"session_meta"', b'"session_fail"', 1)
            assert altered != source and len(altered) == len(source)
            path.write_bytes(altered)
            monkeypatch.setattr(store, "_source_version", lambda _: version)
            monkeypatch.setattr(store, "_handle_version", lambda *args: version)
            with pytest.raises(SessionCorruptError):
                manager.start_conversation(ready)
    finally:
        release.set()
        manager.close()


def test_prepared_receipt_with_failed_fsync_is_rechecked_from_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = seed_committed_conversation(tmp_path, 1).session_id
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, RecordingModel()))
    store = cast(JsonlSessionStore, runtime.persistent_store)
    target = (store.base_dir / f"{sid}.jsonl").stat()
    sync = os.fsync
    event = received_input_event(
        "pending", "next", {"content": "hello"}, request_fingerprint="p", source={}
    )

    def reject_sync(fd: int) -> None:
        if os.path.samestat(os.fstat(fd), target):
            raise OSError("failed journal synchronization")
        sync(fd)

    try:
        wait_for_ready_preparation(manager, sid)
        with monkeypatch.context() as failure:
            failure.setattr(os, "fsync", reject_sync)
            with pytest.raises(SessionPersistError):
                manager.append_received_input(sid, event)
            assert manager.preparation_status(sid) == "idle"
            with pytest.raises(SessionPersistError):
                manager.append_received_input(sid, event)
        assert manager.append_received_input(sid, event).uuid == "pending"
        assert [e.uuid for e in store.load(sid).events if e.type == "user_input_received"] == [
            "pending"
        ]
    finally:
        manager.close()


@pytest.mark.parametrize("anchor_available", [False, True])
def test_evicted_digest_preserves_receipt_and_requires_fresh_proof_to_reuse_preload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, anchor_available: bool
) -> None:
    sid = seed_committed_conversation(tmp_path, 1).session_id
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, RecordingModel()))
    store = cast(JsonlSessionStore, runtime.persistent_store)
    event = received_input_event(
        "pending", "next", {"content": "hello"}, request_fingerprint="p", source={}
    )
    try:
        wait_for_ready_preparation(manager, sid)
        store._source_digests.discard(sid)

        def unavailable(*_: object) -> None:
            raise OSError("cannot read the journal edges")

        with monkeypatch.context() as append_guard:
            if not anchor_available:
                append_guard.setattr(store, "_journal_revision", unavailable)
            committed = manager.append_received_input(sid, event)
        assert manager.preparation_status(sid) == ("ready" if anchor_available else "idle")
        if anchor_available:
            ready = manager.open_for_execution(sid)
            assert ready.loaded_source_version is not None
            path = store.base_dir / f"{sid}.jsonl"
            with path.open("rb") as journal:
                expected = revision(journal, ready.loaded_source_version, path.stat().st_size)
            assert ready.execution_snapshot_digest == expected.token
        assert manager.append_received_input(sid, event) == committed
        assert [e.uuid for e in manager.open_for_execution(sid).events if e.uuid == "pending"] == [
            "pending"
        ]
    finally:
        manager.close()


@pytest.mark.parametrize("change", ["edit", "recreate"])
def test_receipt_handoff_cannot_restore_history_replaced_by_a_later_owner(
    tmp_path: Path, change: str
) -> None:
    sid = seed_committed_conversation(tmp_path, 1).session_id
    model = RecordingModel()
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    _, other, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, RecordingModel()))
    try:
        wait_for_ready_preparation(manager, sid)
        manager.append_received_input(
            sid,
            received_input_event(
                "target", "next", {"content": "old message"}, request_fingerprint="p", source={}
            ),
        )
        first_view = manager.open_for_execution(sid)
        assert first_view.execution_snapshot_digest is not None
        if change == "recreate":
            manager.delete(sid)
            replacement = other.create("default", runtime.default_model, session_id=sid)
            assert replacement.created_at != first_view.created_at
            with pytest.raises(SessionWriterConflictError):
                manager.start_conversation(first_view)
            assert manager.reader.event(sid, "target") is None
            assert not model.calls
        else:
            manager.cancel_preparation(sid)
            editor = other.start_conversation(other.open_for_execution(sid))
            list(editor.edit_resend_latest("new message", expected_user_content="old message"))
            other.close()
            current = manager.start_conversation(first_view)
            list(current.stream("follow up"))
            (request,) = model.calls
            users = [m.get("content") for m in request.messages if m.get("role") == "user"]
            assert "new message" in users and "old message" not in users
    finally:
        other.close()
        manager.close()
