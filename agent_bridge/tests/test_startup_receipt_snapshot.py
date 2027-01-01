"""An early desktop receipt must preserve the current journal checkpoint."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from threading import Event as Signal
from typing import cast

import pytest
from agent.runtime import RunOutcome
from agent.sessions.errors import SessionCorruptError, SessionPersistError
from agent.sessions.execution_cache.receipts import ReceiptSuffixes
from agent.sessions.query import CancelCheck
from agent.sessions.steering import received_input_event
from agent.sessions.store_types import SourceVersion
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_human_input import make_runtime
from test_startup_input_contention import RecordingModel, seed_committed_conversation

from agent import Event, JsonlSessionStore, Session
from llm_providers import LanguageModel


def _receipt(uid: str = "pending") -> Event:
    return received_input_event(
        uid, "next", {"content": "continue"}, request_fingerprint=uid, source={}
    )


@pytest.mark.parametrize("turns", [1, 12])
def test_early_submission_does_not_replay_rollout_or_publish_before_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turns: int
) -> None:
    original = seed_committed_conversation(tmp_path, turns)
    sid = original.session_id
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    store = cast(JsonlSessionStore, runtime.persistent_store)
    # Bootstrap business reads separately. No in-memory execution state or hash.
    assert store.reader.event(sid, sid) is not None
    service = SessionRequestService(runtime)
    done, blocked, release = Signal(), Signal(), Signal()
    service.add_terminal_listener(lambda *_: done.set())
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    load = store.load_execution
    assert not (store.base_dir / ".execution").exists()

    def block_once(session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        if not blocked.is_set():
            blocked.set()
            assert release.wait(15)
        return load(session_id, cancel_check=cancel_check)

    def no_replay(*args: object, **kwargs: object) -> None:
        raise AssertionError("must reuse the committed prefix")

    monkeypatch.setattr(store, "iter_events", no_replay)
    monkeypatch.setattr(store, "_hash_source", no_replay)
    monkeypatch.setattr(store, "load_execution", block_once)
    engine.start()
    try:
        assert manager.prepare_execution(sid) == "preparing"
        assert blocked.wait(10)
        body = {
            "thread_id": sid,
            "run_id": "next",
            "messages": [{"id": "first", "role": "user", "content": "continue"}],
            "tools": [],
            "context": [],
            "state": {},
            "forwarded_props": {
                "inputTarget": {"kind": "existing", "createdAt": original.created_at.isoformat()}
            },
        }
        with TestClient(app) as client:
            response = client.post("/ag-ui/input/targeted", json=body)
            assert response.status_code == 200, response.text
            assert not (store.base_dir / ".execution").exists()
            release.set()
            assert done.wait(10)
            result = engine.get_run_snapshot("next")
            assert result is not None and result.outcome is RunOutcome.COMPLETED
            assert client.post("/ag-ui/input/targeted/receipt", json=body).json() == response.json()
        (request,) = model.calls
        users = [m.get("content") for m in request.messages if m.get("role") == "user"]
        assert "earlier turn 0" in users and users.count("continue") == 1
        assert not (store.base_dir / ".execution").exists()
    finally:
        release.set()
        engine.stop()
        manager.close()


def test_verified_receipts_are_restored_from_disk_and_rechecked_under_lease(tmp_path: Path) -> None:
    sid = seed_committed_conversation(tmp_path, 1).session_id
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, RecordingModel()))
    store = cast(JsonlSessionStore, runtime.persistent_store)
    path = store.base_dir / f"{sid}.jsonl"
    try:
        version = store._source_version(path)
        marker = store._checkpoints.read(sid, version)
        assert marker is not None
        start, end = marker.start, marker.end
        with path.open("rb") as source:
            header = len(source.readline())
            source.seek(end)
            prior_rows = len(source.readlines())
        receipt = manager.append_received_input(sid, _receipt())
        receipt.payload["content"] = "mutated after fsync"
        manager.append_received_input(sid, _receipt("next-input"))
        loaded = manager.open_for_execution(sid)
        assert [e.uuid for e in loaded.events[-2:]] == ["pending", "next-input"]
        assert all(e.payload["content"] == "continue" for e in loaded.events[-2:])
        assert loaded.execution_snapshot_digest and loaded.execution_snapshot_digest.startswith(
            "edges-v1:"
        )
        observed = store.execution_cache_observation(sid)
        assert observed.status == "hit" and observed.suffix_rows == prior_rows + 2
        assert observed.snapshot_bytes == 0 and observed.suffix_bytes == path.stat().st_size - end
        required = 16384 + header + 1 + end - start + observed.suffix_bytes
        # An initial parent check can visit the small pre-checkpoint prefix.
        assert required <= observed.source_bytes <= required + start
        manager.start_conversation(loaded)
        assert store.execution_cache_observation(sid).lease_verified is True
        assert store.execution_cache_observation(sid).lease_source_bytes == 8192
    finally:
        manager.close()


@pytest.mark.parametrize("fault", ["prefix", "receipt", "sync", "no-lease", "other", "fresh"])
def test_recovery_distinguishes_failed_writes_from_durable_business_growth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    sid = seed_committed_conversation(tmp_path, 1).session_id
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, RecordingModel()))
    store = cast(JsonlSessionStore, runtime.persistent_store)
    path = store.base_dir / f"{sid}.jsonl"
    try:
        if fault == "sync":
            target = path.stat()
            sync = os.fsync

            def failed(fd: int) -> None:
                if os.path.samestat(target, os.fstat(fd)):
                    raise OSError("failed journal synchronization")
                sync(fd)

            with monkeypatch.context() as interrupted:
                interrupted.setattr(os, "fsync", failed)
                with pytest.raises(SessionPersistError):
                    manager.append_received_input(sid, _receipt())
        elif fault == "no-lease":
            store.append_event(sid, _receipt())
        else:
            manager.append_received_input(sid, _receipt())
        if fault in {"prefix", "receipt"}:
            version = store.reader.version(sid)
            original = path.read_bytes()
            row = b'"session_meta"' if fault == "prefix" else b'"user_input_received"'
            changed = original.replace(row, b"!" * len(row), 1)
            assert original != changed
            path.write_bytes(changed)
            monkeypatch.setattr(store, "_source_version", lambda _: version)
            monkeypatch.setattr(store, "_handle_version", lambda *args: version)
        elif fault == "other":
            store.append_event(
                sid,
                Event(
                    type="user_message", uuid="late", ts=_receipt().ts, payload={"content": "other"}
                ),
            )
        elif fault == "fresh":
            store = JsonlSessionStore(store.base_dir)
        replayed = []
        replay = store.iter_events

        def read(*args: object, **kwargs: object) -> object:
            replayed.append(True)
            return replay(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(store, "iter_events", read)
        if fault == "prefix":
            with pytest.raises(SessionCorruptError):
                store.load_execution(sid)
        else:
            result = store.load_execution(sid)
            assert result.load_diagnostics.unhandled_tail_corruption == (fault == "receipt")
        if fault in {"sync", "prefix", "receipt"}:
            # A known fsync failure and damaged bytes still require full recovery.
            assert replayed == [True]
        else:
            # A verified business tail no longer needs the writer's in-memory hint.
            assert not replayed
            assert store.execution_cache_observation(sid).status == "hit"
            assert result.active_events == JsonlSessionStore(store.base_dir).load(sid).active_events
            assert [row.uuid for row in result.events if row.uuid == "pending"] == ["pending"]
            assert result.restored_rollout is not None
            if fault == "other":
                assert result.restored_rollout.reason == "business_history_changed"
                assert not result.restored_rollout.exact_continuation_candidate
            else:
                assert result.restored_rollout.exact_continuation_candidate
    finally:
        manager.close()


def test_receipt_hints_require_bounded_contiguous_unexpired_growth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proofs = ReceiptSuffixes()
    before: SourceVersion = (1, 2, 10, 3, 4)
    after: SourceVersion = (1, 2, 12, 4, 5)
    monkeypatch.setattr("agent.sessions.execution_cache.receipts.monotonic", lambda: 1)
    proofs.record("sid", before, after, b"x")
    assert proofs.get("sid", after) is None
    proofs.record("sid", before, after, b"x\n")
    assert proofs.get("sid", before) is None
    assert proofs.get("sid", after) is not None
    monkeypatch.setattr("agent.sessions.execution_cache.receipts.monotonic", lambda: 65)
    assert proofs.get("sid", after) is None
    huge = (1, 2, 12 + 2**20 + 1, 5, 6)
    proofs.record("sid", after, huge, b"x" * (2**20 + 1))
    assert proofs.get("sid", huge) is None
