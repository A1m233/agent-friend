"""The desktop receives committed replies while the original worker is still waiting."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest
import test_human_input
from agent.command_runtime.models import CommandProcessSnapshot
from agent.command_runtime.tools import (
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
)
from agent.conversation_events import CommandProgressReply
from agent.runtime import RunOutcome, Subscriber
from agent.tool_runtime.control import CommandWait, ToolInvocationControl
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.push.protocol import encode_envelope_sse
from agent_bridge.routes.meta import register_routes as register_sessions
from agent_bridge.routes.runs import register_routes as register_runs
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent import ToolRegistry, ToolResult
from llm_providers import (
    LanguageModel,
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
)


class WaitingCommand:
    """A shared, controllable download for desktop and QQ transport tests."""

    tool_access = "command"
    name: ClassVar[str] = "exec_command"
    description: ClassVar[str] = "Exercise a gated local command"
    parameters_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"cmd": {"type": "string"}},
        "required": ["cmd"],
        "additionalProperties": False,
    }

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.calls: list[str] = []

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        self.calls.append(args["cmd"])
        if args["cmd"] == "verify":
            return ToolResult(text="checksum matched")
        snapshot = CommandProcessSnapshot(
            process_id="test-process",
            session_id=args[COMMAND_SESSION_ID_ARG],
            run_id=args[COMMAND_RUN_ID_ARG],
            tool_call_id=args[COMMAND_TOOL_CALL_ID_ARG],
            mode="buffered",
            stdout_tail=b"downloaded 42 bytes",
        )
        control = ToolInvocationControl.current()
        assert control is not None
        wait = CommandWait(snapshot=lambda: snapshot, stop=lambda: pytest.fail("unexpected stop"))
        with control.waiting_for_command(wait):
            self.started.set()
            assert self.release.wait(30)
        self.finished.set()
        return ToolResult(text="download finished")


class _Model:
    context_window = 128_000

    def __init__(self) -> None:
        self.commands = iter(["download", "verify"])
        self.progress_requests: list[ModelRequest] = []

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        trace = request.control.trace_context
        if trace and trace.call_kind == "command_progress":
            self.progress_requests.append(request)
            text = "42 bytes" if len(self.progress_requests) == 1 else "still working"
            yield LLMTextDelta(text=text)
            yield LLMTurnDone(stop_reason="end_turn")
            return
        if command := next(self.commands, None):
            yield LLMToolCallDelta(
                index=0,
                tool_call_id=command,
                tool_name="exec_command",
                args_json_delta=json.dumps({"cmd": command}),
            )
            yield LLMTurnDone(stop_reason="tool_calls")
            return
        yield LLMTextDelta(text="verified")
        yield LLMTurnDone(stop_reason="end_turn")


def assert_progress_request(request: ModelRequest, question: str) -> None:
    messages = request.messages
    (index,) = [i for i, message in enumerate(messages) if message.get("tool_calls")]
    assert messages[index]["role"] == "assistant"
    (call,) = messages[index]["tool_calls"]
    assert call["function"]["name"] == "exec_command"
    (result,) = [message for message in messages if message["role"] == "tool"]
    assert messages[index + 1] == result and result["tool_call_id"] == call["id"] == "download"
    state = json.loads(result["content"])
    assert state["status"] == "running" and state["stdout"] == "downloaded 42 bytes"
    assert request.control.trace_context
    assert state["surface"] == request.control.trace_context.surface
    assert messages[-1]["role"] == "user" and question in messages[-1]["content"]
    for message in messages:
        if message["role"] == "user":
            assert "<agent_friend_host_advisory" not in message["content"]


async def test_progress_is_visible_on_push_and_reconnect_before_command_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "log"))
    command = WaitingCommand()
    model = _Model()
    monkeypatch.setattr(test_human_input, "make_default_registry", lambda: ToolRegistry([command]))
    runtime, manager, engine = test_human_input.make_runtime(
        tmp_path, lambda _: cast(LanguageModel, model)
    )
    service = SessionRequestService(runtime)
    runtime = replace(runtime, session_request_service=service)
    app = FastAPI()
    register_routes(app, runtime)
    register_runs(app, runtime)
    register_sessions(app, runtime)
    client = TestClient(app)
    sub = Subscriber(loop=asyncio.get_running_loop(), accept_kinds=frozenset({"run_event"}))
    engine.listeners.register(sub)
    replies: list[str] = []
    service.add_output_listener(
        lambda sid, rid, event: (
            replies.append(event.message_id) if isinstance(event, CommandProgressReply) else None
        )
    )
    finished = threading.Event()
    outcomes: list[RunOutcome] = []

    def on_terminal(sid: str, rid: str, outcome: RunOutcome, reason: str) -> None:
        outcomes.append(outcome)
        finished.set()

    service.add_terminal_listener(on_terminal)
    session = manager.create("default", runtime.default_model, session_id="room")
    target = {"kind": "existing", "createdAt": session.created_at.isoformat()}

    def submit(mid: str, text: str) -> None:
        response = client.post(
            "/ag-ui/input/targeted",
            json={
                "thread_id": "room",
                "run_id": mid,
                "messages": [{"id": mid, "role": "user", "content": text}],
                "tools": [],
                "context": [],
                "state": {},
                "forwarded_props": {"inputTarget": target},
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["ownerRunId"] == "initial"

    engine.start()
    try:
        submit("initial", "Download and verify")
        assert await asyncio.to_thread(command.started.wait, 5)
        live: list[dict[str, Any]] = []
        for mid, question, answer in (
            ("first", "How much?", "42 bytes"),
            ("second", "Still running?", "still working"),
        ):
            submit(mid, question)
            async with asyncio.timeout(5):
                while True:
                    envelope = await sub.queue.get()
                    wire = json.loads(encode_envelope_sse(envelope).split(b"data: ", 1)[1])
                    (event,) = wire["events"]
                    if event["type"] == "text_delta":
                        break
            assert not command.finished.is_set() and not finished.is_set()
            assert command.calls == ["download"]
            assert len(model.progress_requests) == len(live) + 1
            assert_progress_request(model.progress_requests[-1], question)
            assert event["text"] == answer and event["phase"] == "unknown"
            assert event["reply_to_user_message_id"] == mid and event["assistant_segment_id"]
            live.append(event)
            submit(mid, question)  # Retry after a lost receipt must not generate another reply.
            seq = wire["run_event_seq"]
            replay = client.get(f"/v1/runs/initial/events?afterSeq={seq - 1}").json()
            assert replay["events"] == [{"event_seq": seq, "event": event}]
            history = client.get("/v1/sessions/room/history").json()["active_events"]
            (persisted,) = [row for row in history if row["uuid"] == event["message_id"]]
            assert persisted["payload"]["content"] == answer
            assert persisted["payload"]["command_progress"] is True
            assert persisted["meta"]["assistant_segment_id"] == event["assistant_segment_id"]
        command.release.set()
        assert await asyncio.to_thread(finished.wait, 8)
        assert outcomes == [RunOutcome.COMPLETED]
        assert command.calls == ["download", "verify"]
        assert len(model.progress_requests) == 2
        assert replies == [item["message_id"] for item in live]
        records = client.get("/v1/runs/initial/events").json()["events"]
        events = [row["event"] for row in records]
        texts = [event for event in events if event["type"] == "text_delta"]
        assert texts[:-1] == live and texts[-1]["text"] == "verified"
        results = [event for event in events if event["type"] == "tool_call_result"]
        assert [event["reply_to_user_message_id"] for event in results] == ["initial", "second"]
    finally:
        command.release.set()
        engine.listeners.unregister(sub.id)
        client.close()
        engine.stop()
        manager.close()
