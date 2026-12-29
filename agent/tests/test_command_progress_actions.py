"""Exercise the real progress request and its action boundary during an open tool call."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import Mock

import pytest
from agent.command_runtime.models import CommandProcessSnapshot
from agent.command_runtime.tools import COMMAND_RUN_CONTEXT_ARG, COMMAND_TOOL_CALL_ID_ARG
from agent.conversation_events import CommandProgressReply, ConversationEvent, TextDelta
from agent.filesystem import make_filesystem_tools
from agent.runtime.cancellation import CancellationToken, CancelReason, RunCancelled
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.system_prompt import DESKTOP_CHAT_SURFACE
from agent.tool_runtime.control import CommandWait, ToolInvocationControl
from agent.tools.builtin.calculate.tool import CalculateTool

from agent import ToolRegistry, ToolResult
from llm_providers import LLMStreamEvent, LLMTextDelta, LLMToolCallDelta, LLMTurnDone, ModelRequest

from .test_conversation_steering import Model, Work, setup_turn

_Action = tuple[str, dict[str, Any] | str]
_STOP = "stop_current_command"
_QUOTE = "请停止这次下载，保留已下载的部分。"
_VALID_STOP: _Action = (_STOP, {"request_quote": _QUOTE})
_CALCULATE: _Action = ("calculate", {"operation": "evaluate", "expression": "21/84*100"})


class _Download(Work):
    name: ClassVar[str] = "exec_command"
    parameters_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"cmd": {"type": "string"}},
    }

    def __init__(self, buf: RunInputBuffer) -> None:
        super().__init__()
        self.buf = buf
        self.release = threading.Event()
        self.stops = 0
        self.question = _QUOTE
        self.file: Path | None = None
        self.scope_id: str | None = None

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        self.starts += 1
        if self.starts != 1:
            return ToolResult(text="unexpected second command")
        control = ToolInvocationControl.current()
        assert control
        state = CommandProcessSnapshot(
            "bound-process",
            "s",
            "r",
            args[COMMAND_TOOL_CALL_ID_ARG],
            "buffered",
            stdout_tail=b"21 of 84 bytes",
        )
        if self.file:
            ledger = args[COMMAND_RUN_CONTEXT_ARG].filesystem_authorizations
            self.scope_id = ledger.grant_scope(
                root=self.file, root_kind="file", permissions=frozenset({"search_metadata"})
            ).scope_id

        def stop() -> CommandProcessSnapshot:
            self.stops += 1
            self.release.set()
            return replace(state, status="cancelled")

        wait = CommandWait(lambda: None if self.release.is_set() else state, stop)
        with control.waiting_for_command(wait):
            assert self.buf.offer(UserInput("second", self.question, surface=DESKTOP_CHAT_SURFACE))
            assert self.release.wait(8)
        return ToolResult(text="worker stopped" if self.stops else "worker finished")


class _ProgressModel(Model):
    def __init__(self) -> None:
        super().__init__(tools=True)
        self.progress: list[ModelRequest] = []
        self.command: _Download
        self.actions: tuple[_Action, ...] = ()
        self.race = ""
        self.cancel = CancellationToken()
        self.stat_calls = 0
        self.events: list[ConversationEvent] = []

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        trace = request.control.trace_context
        if trace and trace.call_kind == "command_progress":
            self.progress.append(request)
            if len(self.progress) == 1 or self.race == "repeat":
                for index, (name, args) in enumerate(self.actions):
                    if name == "filesystem_stat" and self.command.scope_id and not args:
                        args = {"filesystem_scope_id": self.command.scope_id}
                    yield LLMToolCallDelta(
                        index=index,
                        tool_call_id=f"observe-{index}",
                        tool_name=name,
                        args_json_delta=args if isinstance(args, str) else json.dumps(args),
                    )
                if not self.actions:
                    yield LLMTextDelta(text="obsolete draft")
                # Intervene after the proposal or first text has arrived, before commitment.
                if self.race == "transport":
                    raise TimeoutError("observation failed")
                elif self.race == "truncated":
                    return
                elif self.race == "exit":
                    self.command.release.set()
                elif self.race == "cancel":
                    self.cancel.cancel(CancelReason.EXPLICIT_REQUEST)
                elif self.race == "correct":
                    self.command.buf.offer(
                        UserInput("third", "继续下载", surface=DESKTOP_CHAT_SURFACE)
                    )
                yield LLMTurnDone(stop_reason="tool_calls" if self.actions else "end_turn")
                return
            yield LLMTextDelta(text="progress reply")
        else:
            self.requests.append(request)
            if len(self.requests) == 1:
                yield LLMToolCallDelta(
                    index=0,
                    tool_call_id="download",
                    tool_name="exec_command",
                    args_json_delta='{"cmd":"download"}',
                )
                yield LLMTurnDone(stop_reason="tool_calls")
                return
            yield LLMTextDelta(text="final reply")
        yield LLMTurnDone(stop_reason="end_turn")

    @property
    def replies(self) -> list[CommandProgressReply]:
        return [event for event in self.events if isinstance(event, CommandProgressReply)]


def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *actions: _Action,
    question: str = _QUOTE,
    race: str = "",
    grant: Path | None = None,
) -> _ProgressModel:
    model = _ProgressModel()
    conv, buf = setup_turn(tmp_path, model)
    command = model.command = _Download(buf)
    command.question, command.file = question, grant
    model.actions, model.race = actions, race
    stat = next(tool for tool in make_filesystem_tools() if tool.name == "filesystem_stat")
    invoke_stat = Mock(wraps=stat.invoke)
    monkeypatch.setattr(stat, "invoke", invoke_stat)
    conv._tool_registry = ToolRegistry([command, CalculateTool(), stat])
    conv.set_control_event_callback(model.events.append)
    execution = conv.execution()
    progress = execution.loop.command_progress
    on_wait = progress.on_wait

    def observe(*args: Any, **kwargs: Any) -> None:
        # Even a rejected tool proposal may produce no reply. Finish the worker
        # only after the real owner has handled the last pending interjection.
        on_wait(*args, **kwargs)
        if model.progress and not buf.has_unreceived() and not buf.pending_inputs():
            command.release.set()

    monkeypatch.setattr(progress, "on_wait", observe)
    stream = execution.stream(
        "initial request",
        user_event_id="first",
        run_id="r",
        surface=DESKTOP_CHAT_SURFACE,
        input_buffer=buf,
        cancel_check=model.cancel.raise_if_cancelled,
    )
    try:
        if race == "cancel":
            with pytest.raises(RunCancelled):
                model.events.extend(stream)
        else:
            model.events.extend(stream)
            assert len(model.requests) == 2
            (result,) = [row for row in model.requests[-1].messages if row["role"] == "tool"]
            assert result["tool_call_id"] == "download"
            assert ("worker stopped" if command.stops else "worker finished") in result["content"]
    finally:
        command.release.set()
    assert model.progress and command.starts == 1
    assert all(
        event.text != "obsolete draft"
        for event in model.events
        if isinstance(event, (TextDelta, CommandProgressReply))
    )
    assert not any(e.payload.get("content") == "obsolete draft" for e in conv.session.events)
    model.stat_calls = invoke_stat.call_count
    return model


def test_exact_stop_is_bound_to_the_open_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _run(tmp_path, monkeypatch, _VALID_STOP)
    assert model.command.stops == 1
    assert not model.replies
    (request,) = model.progress
    tools = {t["function"]["name"]: t["function"] for t in request.tools or []}
    assert set(tools) == {"calculate", _STOP}
    schema = tools[_STOP]["parameters"]
    assert schema["required"] == ["request_quote"]
    assert set(schema["properties"]) == {"request_quote"} and not schema["additionalProperties"]


@pytest.mark.parametrize(
    "actions",
    [
        ((_STOP, {"request_quote": "请停止这次下载"}),),
        ((_STOP, {"request_quote": _QUOTE + " "}),),
        ((_STOP, {"request_quote": "initial request"}),),
        ((_STOP, {"request_quote": _QUOTE, "process_id": "elsewhere"}),),
        ((_STOP, {"request_quote": None}),),
        ((_STOP, {}),),
        ((_STOP, '{"request_quote":'),),
        ((_STOP, '{"request_quote":"old","request_quote":' + json.dumps(_QUOTE) + "}"),),
        (_VALID_STOP, _CALCULATE),
        (_VALID_STOP, _VALID_STOP),
        (("exec_command", {"cmd": "replace download"}),),
        (("filesystem_stat", {"filesystem_scope_id": "scope_other_turn"}),),
    ],
)
def test_rejected_proposals_cannot_act_on_the_command_or_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actions: tuple[_Action, ...]
) -> None:
    model = _run(tmp_path, monkeypatch, *actions)
    assert model.command.stops == model.stat_calls == 0


def test_invalid_length_cannot_stop_even_when_quote_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_text = _QUOTE * 32
    model = _run(tmp_path, monkeypatch, (_STOP, {"request_quote": long_text}), question=long_text)
    assert model.command.stops == 0


@pytest.mark.parametrize("race", ["exit", "cancel", "correct"])
@pytest.mark.parametrize("stop", [False, True])
def test_obsolete_draft_and_stop_are_discarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: str, stop: bool
) -> None:
    actions = (_VALID_STOP,) if stop else ()
    model = _run(tmp_path, monkeypatch, *actions, race=race)
    assert model.command.stops == 0
    if race == "correct":
        (reply,) = model.replies
        assert reply.reply_to_user_message_id == "third" and reply.text == "progress reply"
    else:
        assert not model.replies


def test_calculation_stays_inside_the_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _run(tmp_path, monkeypatch, _CALCULATE, question="下载了百分之几？")
    assert model.command.stops == 0
    first, second = model.progress
    assert _STOP in {tool["function"]["name"] for tool in first.tools or ()}
    result = second.messages[-1]
    assert result["role"] == "tool" and result["tool_call_id"] == "observe-0"
    assert json.loads(result["content"])["result"] == "25"
    (reply,) = model.replies
    assert reply.reply_to_user_message_id == "second" and reply.text == "progress reply"


@pytest.mark.parametrize("race", ["truncated", "transport"])
@pytest.mark.parametrize("stop", [False, True])
def test_incomplete_observation_does_not_stop_or_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: str, stop: bool
) -> None:
    actions = (_VALID_STOP,) if stop else ()
    model = _run(tmp_path, monkeypatch, *actions, race=race)
    assert not model.replies and model.command.stops == 0
    (request,) = model.progress
    assert not request.control.allow_retries and request.control.responses_run is None


def test_observation_budget_does_not_create_an_unbounded_tool_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = _run(tmp_path, monkeypatch, _CALCULATE, question="下载进度？", race="repeat")
    assert len(model.progress) == 3
    assert len({r.control.deadline_monotonic for r in model.progress}) == 1
    assert not model.replies and model.command.stops == 0


def test_metadata_uses_the_current_file_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "partial.bin"
    path.write_bytes(b"x" * 21)
    model = _run(tmp_path, monkeypatch, ("filesystem_stat", {}), question="文件多大？", grant=path)
    first, second = model.progress
    assert "filesystem_stat" in {t["function"]["name"] for t in first.tools or ()}
    result = second.messages[-1]
    assert result["role"] == "tool" and json.loads(result["content"])["size"] == 21
    assert model.command.stops == 0 and model.stat_calls == 1


def test_metadata_cannot_use_a_foreign_scope_when_another_grant_is_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "partial.bin"
    path.write_bytes(b"x" * 21)
    model = _run(
        tmp_path,
        monkeypatch,
        ("filesystem_stat", {"filesystem_scope_id": "scope_other_turn"}),
        question="文件多大？",
        grant=path,
    )
    (request,) = model.progress
    assert "filesystem_stat" in {t["function"]["name"] for t in request.tools or ()}
    assert model.command.stops == model.stat_calls == 0
