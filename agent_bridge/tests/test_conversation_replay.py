"""A replay has an HTTP request and a receipt, but owns no new business turn."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
import test_human_input
from agent.runtime import AgentRuntime, RunCancelResult, RunOutcome, RunStatus
from agent.runtime.hooks import HookKind
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.routes.meta import register_routes as register_sessions
from agent_bridge.session_bridge import PersistentBootstrap
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent import Conversation, ToolRegistry, ToolResult
from llm_providers import (
    LanguageModel,
    LLMNetworkError,
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
)


class CountTool:
    tool_access = "query"
    name: ClassVar[str] = "work"
    description: ClassVar[str] = "count calls"
    parameters_schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

    def __init__(self) -> None:
        self.starts = 0

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        self.starts += 1
        return ToolResult(text="done")


class Model:
    context_window = 128_000

    def __init__(self, *, interrupt: bool) -> None:
        self.interrupt = interrupt
        self.calls = 0
        self.tool = CountTool()

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.calls += 1
        if self.calls in (1, 4):
            yield LLMToolCallDelta(
                index=0, tool_call_id=f"call-{self.calls}", tool_name="work", args_json_delta="{}"
            )
            yield LLMTurnDone(stop_reason="tool_calls")
            return
        yield LLMTextDelta(text=f"answer-{self.calls}")
        if self.calls == 3 and self.interrupt:
            raise LLMNetworkError("offline")
        yield LLMTurnDone(stop_reason="end_turn")


def body(run: str, message: str) -> dict[str, Any]:
    return {
        "thread_id": "room",
        "run_id": run,
        "messages": [{"id": message, "role": "user", "content": f"text-{message}"}],
        "tools": [],
        "context": [],
        "state": {},
        "forwarded_props": {},
    }


@contextmanager
def bridge(
    path: Path, model: Model, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, SessionRequestService, AgentRuntime]]:
    monkeypatch.setattr(
        test_human_input, "make_default_registry", lambda: ToolRegistry([model.tool])
    )
    runtime, manager, engine = test_human_input.make_runtime(
        path, lambda _: cast(LanguageModel, model)
    )
    service = SessionRequestService(runtime)
    app = FastAPI()
    runtime = replace(runtime, session_request_service=service)
    register_routes(app, runtime)
    register_sessions(app, runtime)
    engine.start()
    try:
        with TestClient(app) as client:
            yield client, service, engine
    finally:
        engine.stop()
        manager.close()


def check_recovery(client: TestClient) -> None:
    for suffix in ("", "?view=active", "?view=active&turn_limit=1", "/history?turn_limit=1"):
        response = client.get("/v1/sessions/room" + suffix)
        assert response.status_code == 200, response.text
        assert response.json()["recovery"]["sourceRunId"] == "second", suffix


@pytest.mark.parametrize("second", ["run", "input", "input/targeted"])
@pytest.mark.parametrize("interrupt", [False, True])
def test_replay_does_not_borrow_or_replace_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: str, interrupt: bool
) -> None:
    model = Model(interrupt=interrupt)
    with bridge(tmp_path, model, monkeypatch) as (client, service, _):
        initial = client.post("/ag-ui/run", json=body("first", "m1"))
        assert initial.status_code == 200 and "answer-2" in initial.text
        data = body("second", "m2")
        manager = service.runtime.persistent_session_manager
        if second == "input/targeted":
            data["forwarded_props"]["inputTarget"] = {
                "kind": "existing",
                "purpose": "ordinary",
                "createdAt": manager.reader.identity("room").created_at.isoformat(),
            }
        done = threading.Event()
        service.add_terminal_listener(lambda *_: done.set())
        response = client.post(f"/ag-ui/{second}", json=data)
        assert response.status_code == 200, response.text
        if second != "run":
            assert done.wait(10)
        assert (model.calls, model.tool.starts) == (3, 1)
        if interrupt:
            check_recovery(client)
        events = manager.open("room").events
        original = next(e for e in events if e.payload.get("content") == "answer-2")
        assert original.uuid in initial.text

    with bridge(tmp_path, model, monkeypatch) as (client, service, engine):
        post_turn: list[str] = []
        terminals: list[str] = []
        engine.register_hook(HookKind.POST_TURN, lambda ctx: post_turn.append(ctx.run_id))
        engine.add_terminal_observer(lambda s: terminals.append(s.run_id))
        conflict = client.post("/ag-ui/run", json=body("first", "m1"))
        assert conflict.status_code == 409
        settled = threading.Event()
        engine.add_run_observer(
            lambda s: settled.set() if s.run_id == "replay" and s.outcome else None
        )
        replay = client.post("/ag-ui/run", json=body("replay", "m1"))
        assert settled.wait(10)
        assert replay.status_code == 200
        assert (model.calls, model.tool.starts) == (3, 1)
        assert original.uuid in replay.text and "answer-2" in replay.text
        assert "answer-3" not in replay.text
        assert service.terminal_receipt("replay") == ("completed", "idempotent_replay")
        assert service.runtime.persistent_session_manager.open("room").events == events
        assert post_turn == terminals == []
        if interrupt:
            check_recovery(client)
            continued = threading.Event()
            engine.add_terminal_observer(
                lambda s: continued.set() if s.run_id == "continued" else None
            )
            response = client.post(
                "/v1/sessions/room/continue-tool-result",
                json={"runId": "continued", "sourceRunId": "second"},
            )
            assert response.status_code == 200 and "answer-5" in response.text
            assert (model.calls, model.tool.starts) == (5, 2)
            assert continued.wait(15)
            terminal = engine.get_run_snapshot("continued")
            assert terminal and terminal.outcome == RunOutcome.COMPLETED


def test_enqueued_twice_rechecks_after_first_writer_and_keeps_the_private_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = Model(interrupt=False)
    with bridge(tmp_path, model, monkeypatch) as (_, service, engine):
        manager = service.runtime.persistent_session_manager
        manager.create("default", service.runtime.default_model, session_id="room")
        boot = PersistentBootstrap("room", "original", "default", service.runtime.default_model)
        settled = threading.Event()
        engine.add_run_observer(
            lambda s: settled.set() if s.run_id == "read" and s.outcome else None
        )
        with engine.try_reserve_session_mutation("room"):
            first, duplicate = [
                service.submit(boot=boot, run_id=rid, user_event_id="msg", detached=True)
                for rid in ("write", "read")
            ]
            assert any(
                s.run_id == "write" and s.status == RunStatus.QUEUED
                for s in engine.list_run_snapshots()
            )
        assert first.wait(15) and duplicate.wait(15)
        assert settled.wait(15)
        assert duplicate.terminal and duplicate.terminal.reason_code == "idempotent_replay"
        journal = engine.listeners.run_event_journal("read")
        assert journal and "answer-2" in str(journal)
        assert {snap.run_id for snap in engine.list_run_snapshots()} == {"write"}
        assert (model.calls, model.tool.starts) == (2, 1)


def test_cancel_during_replay_leaves_no_business_or_cancellation_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = Model(interrupt=False)
    with bridge(tmp_path, model, monkeypatch) as (client, service, engine):
        finished = threading.Event()
        engine.add_terminal_observer(lambda s: finished.set() if s.run_id == "first" else None)
        assert "answer-2" in client.post("/ag-ui/run", json=body("first", "m1")).text
        assert finished.wait(15)
        manager = service.runtime.persistent_session_manager
        original = manager.open("room").events
        effects: list[str] = []
        engine.add_terminal_observer(lambda snapshot: effects.append(snapshot.run_id))
        engine.add_cancel_observer(lambda sid, rid: effects.append(rid))
        engine.register_hook(HookKind.POST_TURN, lambda ctx: effects.append(ctx.run_id))
        entered, release = threading.Event(), threading.Event()
        resolve = Conversation.replay_if_known

        def block(self: Conversation, *args: Any, **kwargs: Any) -> Iterator[Any]:
            events = resolve(self, *args, **kwargs)
            assert events is not None
            yield next(events)
            entered.set()
            assert release.wait(15)
            yield from events

        monkeypatch.setattr(Conversation, "replay_if_known", block)
        handle = service.submit(
            boot=PersistentBootstrap("room", "text-m1", "default", service.runtime.default_model),
            run_id="read",
            user_event_id="m1",
        )
        try:
            assert entered.wait(15)
            assert engine.get_run_snapshot("read") is not None
            assert {s.run_id for s in engine.list_run_snapshots()} == {"first"}
            assert (
                engine.cancel_run(
                    "read", expected_session_id="room", required_control_scope="desktop_text"
                )[0]
                == RunCancelResult.ACCEPTED
            )
        finally:
            release.set()
        terminal = handle.wait(15)
        assert terminal and terminal.outcome == RunOutcome.CANCELLED
        assert manager.open("room").events == original
        assert effects == [] and (model.calls, model.tool.starts) == (2, 1)


def test_scheduled_queue_remains_visible_and_cancellable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = Model(interrupt=False)
    with bridge(tmp_path, model, monkeypatch) as (_, service, engine):
        manager = service.runtime.persistent_session_manager
        session = manager.create("default", service.runtime.default_model, session_id="room")
        with engine.try_reserve_session_mutation("room"):
            handle = service.submit(
                boot=PersistentBootstrap(
                    "room", "scheduled", "default", service.runtime.default_model
                ),
                run_id="scheduled",
                user_event_id="scheduled:occ",
                expected_created_at=session.created_at,
                source={"kind": "scheduled_task", "occurrence_id": "occ"},
                detached=True,
            )
            assert engine.list_run_snapshots() == [handle.snapshot()]
            assert handle.status == RunStatus.QUEUED
            assert service.cancel("room", "scheduled")[0] == RunCancelResult.ACCEPTED
            assert handle.terminal and handle.terminal.outcome == RunOutcome.CANCELLED
            assert engine.list_run_snapshots() == [handle.snapshot()]
            assert not service.store.pending_scheduled("room")
        assert model.calls == 0


def test_known_input_revalidates_creation_after_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = Model(interrupt=False)
    with bridge(tmp_path, model, monkeypatch) as (_, service, engine):
        manager = service.runtime.persistent_session_manager
        default = service.runtime.default_model
        session = manager.create("default", default, session_id="room")
        list(manager.start_conversation(session).stream("text", user_event_id="message"))
        with engine.try_reserve_session_mutation("room"):
            pending = service.submit(
                boot=PersistentBootstrap("room", "text", "default", default),
                run_id="retry",
                user_event_id="message",
                allow_create=True,
                detached=True,
            )
            assert pending.status == RunStatus.QUEUED
            assert not engine.list_run_snapshots()
            manager.delete("room")
            replacement = manager.create("default", default, session_id="room")
            assert replacement.created_at != session.created_at
        outcome = pending.wait(15)
        assert outcome and outcome.outcome == RunOutcome.FAILED
        assert outcome.reason_code == "input_target_changed"
        assert manager.open("room").events == replacement.events
        assert (model.calls, model.tool.starts) == (2, 1)


def test_conflict_is_only_a_failed_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model = Model(interrupt=False)
    with bridge(tmp_path, model, monkeypatch) as (_, service, engine):
        manager = service.runtime.persistent_session_manager
        default = service.runtime.default_model
        session = manager.create("default", default, session_id="room")
        list(manager.start_conversation(session).stream("original", user_event_id="message"))
        before = manager.open("room").events
        done = threading.Event()
        engine.add_run_observer(lambda snapshot: done.set() if snapshot.outcome else None)
        pending = service.submit(
            boot=PersistentBootstrap("room", "changed", "default", default),
            run_id="conflict",
            user_event_id="message",
            detached=True,
        )
        assert done.wait(15)
        assert pending.terminal and pending.terminal.outcome == RunOutcome.FAILED
        assert service.terminal_receipt("conflict") == ("failed", "user_event_id_conflict")
        assert not engine.list_run_snapshots()
        assert manager.open("room").events == before
        assert (model.calls, model.tool.starts) == (2, 1)
