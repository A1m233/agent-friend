"""Pause the actual journal owner while cancellation and receipt queries race it."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import pytest
from agent.runtime import RunOutcome
from agent.runtime.steering import InputTicket, RunInputBuffer
from agent.session_requests.user_input import InputReceipt, UserInput
from agent.sessions.errors import SessionHistoryChanged
from agent.sessions.events import Event
from agent.sessions.mutations import serialized_session
from agent.steering.conversation import ConversationInputs
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.routes.runs import register_routes as register_run_routes
from agent_bridge.session_requests import SessionRequestService
from agent_bridge.session_requests import human as human_requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_human_input import make_runtime
from test_startup_input_contention import RecordingModel
from test_startup_input_target import body

from agent import Conversation
from llm_providers import LanguageModel

SUBMIT = "/ag-ui/input/targeted"
LOOKUP = SUBMIT + "/receipt"
STOP = "/v1/sessions/target/runs/startup-run/cancel"


@pytest.mark.parametrize("conflict", [PermissionError("busy"), ValueError("history_changed")])
def test_read_collision_waits_only_for_the_stopping_owner(
    tmp_path: Path, conflict: Exception
) -> None:
    from agent.runtime import UserEvent
    from agent.runtime.models import RunCancelResult

    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    service = SessionRequestService(runtime)
    ready, release = threading.Event(), threading.Event()
    stops: list[tuple[str, str]] = []
    engine.add_cancel_observer(lambda sid, rid: stops.append((sid, rid)))

    def prepare(check: Callable[[], None]) -> Conversation:
        ready.set()
        assert release.wait(10)
        check()
        raise AssertionError("the stopped worker must not bind a conversation")

    engine.start()
    try:
        handle = engine.submit(
            UserEvent(session_id="room", user_input="hold"),
            conversation_preparer=prepare,
            control_scope="desktop_text",
        )
        assert ready.wait(5)
        assert not engine.wait_for_stopping_owner("room", timeout=0)
        assert service.cancel("room", handle.run_id)[0] is RunCancelResult.ACCEPTED
        assert service.cancel("room", handle.run_id)[0] is RunCancelResult.ALREADY_REQUESTED
        assert stops == [("room", handle.run_id)]
        assert not engine.wait_for_stopping_owner("other", timeout=0)
        assert not engine.wait_for_stopping_owner("room", timeout=0)
        reads = 0

        def read() -> str:
            nonlocal reads
            reads += 1
            if reads == 1:
                raise conflict
            assert engine.activity_snapshot().running == 0
            return "verified"

        def wait() -> bool:
            with engine._scheduler._condition:
                release.set()
                return engine.wait_for_stopping_owner("room", timeout=5)

        assert human_requests.read_input_fact(read, wait) == "verified"
        assert reads == 2
        assert service.cancel("room", handle.run_id)[0] is RunCancelResult.ALREADY_TERMINAL
        assert len(stops) == 1
    finally:
        release.set()
        engine.stop()
        manager.close()


def test_last_receipt_retry_serializes_with_same_session_writer_only() -> None:
    raced = threading.Event()
    released = threading.Event()
    attempts = 0

    def lookup() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raced.set()
        if attempts <= 2:
            raise SessionHistoryChanged()
        assert released.is_set()
        return "verified"

    with ThreadPoolExecutor(max_workers=2) as pool:
        with serialized_session("race"):
            result = pool.submit(
                human_requests.read_input_fact, lookup, lambda: False, session_id="race"
            )
            assert raced.wait(timeout=5)
            other = pool.submit(
                human_requests.read_input_fact, lambda: "ok", lambda: False, session_id="other"
            )
            assert other.result(timeout=5) == "ok"
            assert not result.done()
            released.set()
        assert result.result(timeout=5) == "verified"
    assert attempts == 3


def test_repeated_denial_does_not_imply_a_missing_receipt() -> None:
    from agent.runtime.steering import InputNotConfirmed

    attempts = 0

    def unavailable() -> None:
        nonlocal attempts
        attempts += 1
        raise PermissionError("unreadable")

    with pytest.raises(InputNotConfirmed):
        human_requests.read_input_fact(unavailable, lambda: True)
    assert attempts == 2
    with pytest.raises(InputNotConfirmed):
        human_requests.read_input_fact(unavailable, lambda: False)
    assert attempts == 3


@pytest.mark.parametrize("lost_ack", [False, True])
def test_stop_cannot_cancel_a_terminal_commit_or_change_a_synced_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost_ack: bool
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    service = SessionRequestService(runtime)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    register_run_routes(app, runtime)
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    calls: list[tuple[str, str]] = []
    results: list[RunOutcome] = []
    engine.add_cancel_observer(lambda sid, rid: calls.append((sid, rid)))
    original = Conversation.append_run_terminal_event

    def commit(conv: Conversation, **kwargs: Any) -> bool:
        saved = original(conv, **kwargs)
        entered.set()
        assert release.wait(10)
        if lost_ack:
            raise OSError("lost the acknowledgement, not the durable record")
        return saved

    def finished(sid: str, rid: str, outcome: RunOutcome, reason: str) -> None:
        results.append(outcome)
        done.set()

    service.add_terminal_listener(finished)
    monkeypatch.setattr(Conversation, "append_run_terminal_event", commit)
    session = manager.create("default", runtime.default_model, session_id="target")
    request = body({"kind": "existing", "createdAt": session.created_at.isoformat()})
    engine.start()
    try:
        with TestClient(app) as http:
            assert http.post(SUBMIT, json=request).status_code == 200
            assert entered.wait(8)
            response = http.post(STOP)
            assert response.status_code == 409
            assert response.json()["detail"]["error"] == "run_finalizing"
            assert not done.is_set()
            release.set()
            assert done.wait(8)
            late = http.post(STOP).json()
            assert late["result"] == "already_terminal"
            assert late["run"]["outcome"] == "completed"
            assert not calls
            assert results == [RunOutcome.COMPLETED]
            assert len(model.calls) == 1
            events = runtime.persistent_store.load("target").events
            records = [e for e in events if e.type == "run_terminal"]
            assert len(records) == 1
            assert records[0].payload["status"] == "completed"
            assert datetime.fromisoformat(
                records[0].payload["finished_at"]
            ) == datetime.fromisoformat(late["run"]["finished_at"])
    finally:
        release.set()
        engine.stop()
        manager.close()


@pytest.mark.parametrize("phase", ["before", "committed", "announced"])
def test_stop_at_input_checkpoint_leaves_one_interrupted_owner_and_one_successor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    service = SessionRequestService(runtime)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    register_run_routes(app, runtime)
    paused, release, queued, done = (threading.Event() for _ in range(4))
    results: list[tuple[str, RunOutcome, str]] = []

    def settled(sid: str, run_id: str, outcome: RunOutcome, reason: str) -> None:
        results.append((run_id, outcome, reason))
        if len(results) == 2:
            done.set()

    service.add_terminal_listener(settled)
    apply = ConversationInputs.apply
    commit = Conversation._commit_input_checkpoint
    offer = RunInputBuffer.offer

    def pause() -> None:
        paused.set()
        assert release.wait(10)

    def around_apply(
        inputs: ConversationInputs, *, first_only: bool = False
    ) -> tuple[UserInput, ...]:
        original = first_only and inputs.buffer.run_id == "startup-run"
        if original and phase == "before":
            pause()
        batch = apply(inputs, first_only=first_only)
        if original and phase == "announced":
            pause()
        return batch

    def after_commit(conv: Conversation, event: Event) -> None:
        commit(conv, event)
        if phase == "committed" and event.payload.get("message_ids") == ["first-input"]:
            pause()

    def record_offer(inputs: RunInputBuffer, message: UserInput) -> InputTicket | None:
        ticket = offer(inputs, message)
        if ticket and ticket.run_id == "next":
            queued.set()
        return ticket

    monkeypatch.setattr(ConversationInputs, "apply", around_apply)
    monkeypatch.setattr(Conversation, "_commit_input_checkpoint", after_commit)
    monkeypatch.setattr(RunInputBuffer, "offer", record_offer)
    session = manager.create("default", runtime.default_model, session_id="target")
    request = body({"kind": "existing", "createdAt": session.created_at.isoformat()})
    successor = {
        **request,
        "run_id": "next",
        "messages": [{"role": "user", "id": "second", "content": "new instruction"}],
    }
    engine.start()
    try:
        with TestClient(app) as http, ThreadPoolExecutor(1) as pool:
            original = http.post(SUBMIT, json=request)
            assert original.status_code == 200
            assert paused.wait(5)
            assert http.post(STOP).json()["result"] == "accepted"
            waiting = pool.submit(http.post, SUBMIT, json=successor)
            try:
                assert queued.wait(5)
                assert not model.calls and not waiting.done()
            finally:
                release.set()
            assert waiting.result(timeout=5).json()["ownerRunId"] == "next"
            assert done.wait(5)
            assert http.post(LOOKUP, json=request).json() == original.json()
            assert http.post(STOP).json()["result"] == "already_terminal"
        assert len(model.calls) == 1
        assert len(results) == 2
        assert ("startup-run", RunOutcome.CANCELLED, "explicit_request") in results
        assert any(run == "next" and state is RunOutcome.COMPLETED for run, state, _ in results)
        events = runtime.persistent_store.load("target").events
        assert [(e.uuid, e.meta["run_id"]) for e in events if e.type == "user_input_received"] == [
            ("first-input", "startup-run"),
            ("second", "next"),
        ]
        assert [e.payload["message_ids"] for e in events if e.type == "input_applied"] == (
            [["second"]] if phase == "before" else [["first-input"], ["second"]]
        )
        assert [
            (e.payload["run_id"], e.payload["status"]) for e in events if e.type == "run_terminal"
        ] == [("startup-run", "interrupted"), ("next", "completed")]
    finally:
        release.set()
        engine.stop()
        manager.close()


@pytest.mark.parametrize("commit", [True, False])
def test_lookup_waits_for_writer_after_stop_has_released_the_http_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commit: bool
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    service = SessionRequestService(runtime)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    register_run_routes(app, runtime)
    entered, release, terminal = (threading.Event() for _ in range(3))
    service.add_terminal_listener(lambda *_: terminal.set())
    append = manager.append_received_input
    session = manager.create("default", runtime.default_model, session_id="target")
    data = body({"kind": "existing", "createdAt": session.created_at.isoformat()})
    writes: list[str] = []

    def pause(sid: str, event: Event, **kwargs: Any) -> Event:
        writes.append(event.uuid)
        entered.set()
        assert release.wait(10)
        if not commit and len(writes) == 1:
            raise OSError("before append")
        return append(sid, event, **kwargs)

    monkeypatch.setattr(manager, "append_received_input", pause)
    engine.start()
    try:
        with TestClient(app) as http, ThreadPoolExecutor(1) as pool:
            submitting = pool.submit(http.post, SUBMIT, json=data)
            try:
                assert entered.wait(5)
                assert http.post(STOP).json()["result"] == "accepted"
                assert submitting.result(timeout=3).status_code == 503
                assert http.post(SUBMIT, json={**data, "run_id": "retry"}).status_code == 503
                with monkeypatch.context() as immediate:
                    immediate.setattr(human_requests, "_RECEIPT_WAIT_SECONDS", 0)
                    assert http.post(LOOKUP, json=data).status_code == 503
                    assert http.get("/v1/sessions/target/inputs/first-input").status_code == 503
                checking = pool.submit(http.post, LOOKUP, json=data)
                other = {**data, "messages": [{"role": "user", "id": "other", "content": "x"}]}
                assert http.post(LOOKUP, json=other).status_code == 404
                assert not checking.done()
            finally:
                release.set()
            lookup = checking.result(timeout=5)
            assert lookup.status_code == (200 if commit else 404), lookup.text
            assert terminal.wait(5)
            assert [run.run_id for run in engine.list_run_snapshots()] == ["startup-run"]
            assert writes == ["first-input"] and not model.calls
            if commit:
                assert lookup.json()["ownerRunId"] == "startup-run"
                assert http.post(SUBMIT, json=data).json() == lookup.json()
                assert manager.reader.latest("target", "input_applied") is None
            else:
                terminal.clear()
                retry = http.post(SUBMIT, json=data)
                assert retry.status_code == 200, retry.text
                assert retry.json()["ownerRunId"] != "startup-run"
                assert terminal.wait(5)
                assert http.post(LOOKUP, json=data).json() == retry.json()
                assert writes == ["first-input", "first-input"] and len(model.calls) == 1
    finally:
        release.set()
        engine.stop()
        manager.close()


def test_repeated_new_target_shares_ticket_but_conflict_cannot_claim_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    service = SessionRequestService(runtime)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    writing, joined, release, terminal = (threading.Event() for _ in range(4))
    service.add_terminal_listener(lambda *_: terminal.set())
    append = manager.append_received_input
    wait = InputTicket.wait
    waiters: list[InputTicket] = []

    def pause(sid: str, event: Event, **kwargs: Any) -> Event:
        writing.set()
        assert release.wait(10)
        return append(sid, event, **kwargs)

    def on_wait(ticket: InputTicket, timeout: float | None = None) -> InputReceipt:
        waiters.append(ticket)
        if len(waiters) == 2:
            joined.set()
        return wait(ticket, timeout)

    monkeypatch.setattr(manager, "append_received_input", pause)
    monkeypatch.setattr(InputTicket, "wait", on_wait)
    data = body({"kind": "new"})
    changed = {**data, "messages": [{**data["messages"][0], "content": "different"}]}
    engine.start()
    try:
        with TestClient(app) as http, ThreadPoolExecutor(2) as pool:
            first = pool.submit(http.post, SUBMIT, json=data)
            try:
                assert writing.wait(5)
                retry = pool.submit(http.post, SUBMIT, json={**data, "run_id": "retry"})
                assert joined.wait(5)
                assert waiters[0] is waiters[1]
                # Neither waiter may hold the session admission lock.
                assert http.post(SUBMIT, json=changed).status_code == 409
            finally:
                release.set()
            receipt = first.result(timeout=5)
            assert receipt.status_code == 200, receipt.text
            assert retry.result(timeout=5).json() == receipt.json()
            assert terminal.wait(5)
            # Compare replayed receipts on the stable journal. The simultaneous
            # submitters above already received the same in-flight result.
            assert http.post(LOOKUP, json=changed).status_code == 409
            assert http.post(LOOKUP, json=data).json() == receipt.json()
            assert len(model.calls) == 1 and engine.get_run_snapshot("retry") is None
        events = runtime.persistent_store.load("target").events
        assert [e.uuid for e in events if e.type == "user_input_received"] == ["first-input"]
    finally:
        release.set()
        engine.stop()
        manager.close()


def test_request_ledger_lock_does_not_authorize_reuse_of_an_unverified_run_id(
    tmp_path: Path,
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    service = SessionRequestService(runtime)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    done = threading.Event()
    service.add_terminal_listener(lambda *_: done.set())
    session = manager.create("default", runtime.default_model, session_id="target")
    data = body({"kind": "existing", "createdAt": session.created_at.isoformat()})
    engine.start()
    try:
        with TestClient(app) as http:
            with closing(sqlite3.connect(service.store.path)) as blocker:
                blocker.execute("BEGIN EXCLUSIVE")
                response = http.post(SUBMIT, json=data)
                assert response.status_code == 503, response.text
                assert response.json()["detail"]["error"] == "input_unconfirmed"
                assert not engine.list_run_snapshots() and not model.calls
            assert http.post(LOOKUP, json=data).status_code == 404
            receipt = http.post(SUBMIT, json=data)
            assert receipt.status_code == 200, receipt.text
            assert receipt.json()["ownerRunId"] == "startup-run"
            assert done.wait(5)
            assert http.post(SUBMIT, json=data).json() == receipt.json()
            assert len(model.calls) == 1
    finally:
        engine.stop()
        manager.close()
