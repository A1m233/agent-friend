"""Keep the actual command worker blocked until the owner delivers a progress reply."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from agent.approvals import ApprovalBroker
from agent.command_runtime import CommandRuntime, ExecCommandTool, HostProcessStartTool
from agent.command_runtime.models import CommandProcessSnapshot
from agent.command_runtime.tools import WriteStdinTool
from agent.conversation_events import (
    CommandProgressReply,
    ConversationEvent,
    ToolCallResult,
    TurnDone,
)
from agent.session_requests.user_input import UserInput
from agent.sessions import SessionModelHistory
from agent.system_prompt import DESKTOP_CHAT_SURFACE

from agent import ToolRegistry
from llm_providers import LLMStreamEvent, LLMTextDelta, LLMToolCallDelta, LLMTurnDone, ModelRequest

from . import test_command_runtime as commands
from .test_conversation_steering import Model, setup_turn

command_runtime = commands.runtime
_QUESTION = "构建进度怎么样？"
_CHANGE = "构建继续，完成后别发布。"
_STOP = "请停止当前构建。"


class _Build(Model):
    def __init__(self, tool: str, mode: str, cwd: Path, command: str) -> None:
        super().__init__(tools=True)
        self.tool = tool
        self.mode = mode
        self.launch = {"argv": [commands.COMMAND_PYTHON, command], "workdir": str(cwd)}
        self.progress: list[ModelRequest] = []

    @staticmethod
    def _call(name: str, call_id: str, args: dict[str, Any], index: int = 0) -> LLMToolCallDelta:
        return LLMToolCallDelta(
            index=index, tool_call_id=call_id, tool_name=name, args_json_delta=json.dumps(args)
        )

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        trace = request.control.trace_context
        if trace and trace.call_kind == "command_progress":
            self.progress.append(request)
            latest = request.messages[-1]["content"]
            if latest == _STOP:
                yield self._call("stop_current_command", "stop", {"request_quote": latest})
                yield LLMTurnDone(stop_reason="tool_calls")
                return
            if latest == _QUESTION:
                facts = json.loads(request.messages[-2]["content"])
                yield LLMTextDelta(text=facts["stdout"] or "尚无进度数据")
            else:
                yield LLMTextDelta(text="好的，不发布。")
            yield LLMTurnDone(stop_reason="end_turn")
            return

        self.requests.append(request)
        if len(self.requests) == 1:
            yield self._call(
                self.tool, "build", {**self.launch, "timeout_seconds": 6, "mode": self.mode}
            )
            if self.mode == "buffered":
                # The correction must prevent dispatch of this sibling, even after adoption.
                publish = {**self.launch, "argv": [commands.COMMAND_PYTHON, "fake:buffered"]}
                yield self._call(self.tool, "publish", publish, 1)
        elif self.mode == "streaming" and len(self.requests) == 2:
            launch = next(row for row in request.messages if row["role"] == "tool")
            process_id = json.loads(launch["content"])["process_id"]
            yield self._call(
                "write_stdin",
                "wait",
                {"process_id": process_id, "wait_for": "exit", "timeout_seconds": 6},
            )
        else:
            yield LLMTextDelta(text="已处理")
            yield LLMTurnDone(stop_reason="end_turn")
            return
        yield LLMTurnDone(stop_reason="tool_calls")


@pytest.mark.parametrize(
    ("host", "mode", "output", "outcome"),
    [
        (False, "buffered", "", "exited"),
        (True, "buffered", "120 bytes", "exited"),
        (True, "streaming", "step 2 of 8", "cancelled"),
        (False, "buffered", "working", "runtime_lost"),
    ],
)
def test_progress_during_real_command_wait(
    command_runtime: CommandRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: bool,
    mode: str,
    output: str,
    outcome: str,
) -> None:
    runtime = command_runtime
    broker = ApprovalBroker()
    approvals: list[str] = []

    def approve(item: dict[str, object]) -> None:
        if item["status"] == "pending":
            (proposal,) = broker.pending(kind="command")
            approvals.append(proposal.details.argv[-1])
            broker.decide(proposal.request_id, proposal.fully_approved_decision())

    broker.add_listener(approve)
    start = (HostProcessStartTool if host else ExecCommandTool)(
        runtime, broker, session_workspaces_root=tmp_path / "workspaces"
    )
    followup = _CHANGE if outcome == "exited" else _STOP
    command = "fake:terminate-missing" if outcome == "runtime_lost" else "fake:hold"
    model = _Build(start.name, mode, tmp_path, command)
    conv, buf = setup_turn(tmp_path, model)
    conv._tool_registry = ToolRegistry([start, WriteStdinTool(runtime)])
    waits: list[str] = []
    replies: list[CommandProgressReply] = []
    wait = runtime.wait

    def enter_wait(process_id: str, **kwargs: Any) -> CommandProcessSnapshot:
        if kwargs.get("control") is not None:
            waits.append(process_id)
            if output:
                runtime._handle_notification(
                    "process/output",
                    {
                        "processId": process_id,
                        "seq": 1,
                        "stream": "stdout",
                        "chunk": base64.b64encode(output.encode()).decode(),
                    },
                )
            buf.offer(UserInput("question", _QUESTION, surface=DESKTOP_CHAT_SURFACE))
        return wait(process_id, **kwargs)

    def deliver(event: ConversationEvent) -> None:
        if not isinstance(event, CommandProgressReply):
            return
        replies.append(event)
        (process_id,) = waits
        assert wait(process_id, session_id="s", run_id="r", timeout_seconds=0).status == "running"
        if len(replies) == 1:
            buf.offer(UserInput("change", followup, surface=DESKTOP_CHAT_SURFACE))
        else:
            runtime._handle_notification("process/exited", {"processId": process_id, "exitCode": 0})
            runtime._handle_notification("process/closed", {"processId": process_id})

    monkeypatch.setattr(runtime, "wait", enter_wait)
    conv.set_control_event_callback(deliver)
    events = list(
        conv.stream(
            "initial request",
            user_event_id="first",
            run_id="r",
            surface=DESKTOP_CHAT_SURFACE,
            input_buffer=buf,
        )
    )
    assert approvals == [command]
    (process_id,) = waits
    assert [r.text for r in replies] == [output or "尚无进度数据"] + (
        ["好的，不发布。"] if followup == _CHANGE else []
    )
    assert replies[0].reply_to_user_message_id == "question"
    active = "build" if mode == "buffered" else "wait"
    assert len(model.progress) == 2
    for request in model.progress:
        SessionModelHistory.validate_provider_tool_history(request.messages)
        calls = [call for row in request.messages for call in row.get("tool_calls", [])]
        assert calls[-1]["function"]["name"] == (
            start.name if mode == "buffered" else "write_stdin"
        )
        tools = [row for row in request.messages if row["role"] == "tool"]
        assert [row["tool_call_id"] for row in tools] == (
            ["build"] if mode == "buffered" else ["build", "wait"]
        )
        assert json.loads(tools[-1]["content"]) == {
            "status": "running",
            "mode": mode,
            "tool": start.name,
            "surface": DESKTOP_CHAT_SURFACE,
            "stdout": output,
            "stderr": "",
            "pty": "",
            "dropped_bytes": 0,
        }
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert [r.tool_call_id for r in results] == (
        ["build", "publish"] if mode == "buffered" else ["build", "wait"]
    )
    if mode == "buffered":
        assert not results[1].executed and results[1].error_code == "superseded_before_dispatch"
    final = model.requests[-1].messages
    SessionModelHistory.validate_provider_tool_history(final)
    assert sum(row.get("content") == followup for row in final) == 1
    (completed,) = [r for r in final if r.get("tool_call_id") == active]
    terminal = json.loads(completed["content"])
    assert terminal["process_id"] == process_id
    assert terminal["status"] == outcome
    assert terminal["stdout"] == output
    stored = [e for e in conv.session.events if e.type == "tool_call_result"]
    assert [e.payload["tool_call_id"] for e in stored] == [r.tool_call_id for r in results]
    (done,) = [e for e in events if isinstance(e, TurnDone)]
    assert done.stop_reason == "end_turn"
