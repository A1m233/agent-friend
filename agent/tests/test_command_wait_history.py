from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import pytest
from agent.command_runtime.models import CommandProcessSnapshot
from agent.conversation_engine.execution import Execution
from agent.conversation_events import (
    CommandProgressReply,
    ConversationEvent,
    ToolCallRequest,
    ToolCallResult,
)
from agent.runtime.cancellation import CancellationToken, CancelReason, RunCancelled
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.sessions import Event, SessionModelHistory
from agent.sessions.reading.result_text import select_result_text
from agent.sessions.recovery import ToolTransactionReconciler
from agent.system_prompt import DESKTOP_CHAT_SURFACE
from agent.tool_runtime.control import CommandWait, ToolInvocationControl

from agent import JsonlSessionStore, ToolRegistry, ToolResult
from llm_providers import LLMStreamEvent, LLMTextDelta, LLMToolCallDelta, LLMTurnDone, ModelRequest

from . import test_responses_session_lifecycle as transport
from .test_session_rollout import _CountingEcho, _create, _manager, _RecordingLLM, _ToolLoopLLM

responses_runtime = transport.runtime


class _BatchModel(_ToolLoopLLM):
    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.received.append(request.messages)
        if len(self.received) <= 2:
            calls = ["download", "stale"] if len(self.received) == 1 else ["verify"]
            for index, name in enumerate(calls):
                yield LLMToolCallDelta(
                    index=index,
                    tool_call_id=name,
                    tool_name="counting_echo",
                    args_json_delta='{"message":"' + name + '"}',
                )
            yield LLMTurnDone(stop_reason="tool_calls")
        else:
            yield LLMTextDelta(text="verified")
            yield LLMTurnDone(stop_reason="end_turn")


class _WaitingEcho(_CountingEcho):
    def __init__(self) -> None:
        self.buf: RunInputBuffer
        self.calls: list[str] = []
        self.release = threading.Event()

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        self.calls.append(args["message"])
        if args["message"] == "download":
            _hold_command(self.buf, self.release, "download")
        return ToolResult(text="finished " + args["message"])


def _hold_command(buf: RunInputBuffer, release: threading.Event, call: str) -> None:
    control = ToolInvocationControl.current()
    assert control is not None
    state = CommandProcessSnapshot("tracked", buf.session_id, buf.run_id, call, "buffered")
    with control.waiting_for_command(CommandWait(lambda: state, lambda: None)):
        assert buf.offer(UserInput("question-1", "question-1", surface=DESKTOP_CHAT_SURFACE))
        assert release.wait(10)


def _install_interjections(
    monkeypatch: pytest.MonkeyPatch,
    run: Execution,
    release: threading.Event,
    on_progress: Callable[[], None],
) -> None:
    def respond(*, messages: tuple[UserInput, ...], wait: CommandWait) -> str:
        assert wait.snapshot() is not None
        inputs = run.run.inputs
        assert inputs is not None
        # Even if the observation samples a new revision, the rest of
        # the old tool batch must stay fenced to the first input.
        list(inputs.sample(iter(())))
        return messages[-1].text.replace("question", "step")

    def observed(event: ConversationEvent) -> None:
        if not isinstance(event, CommandProgressReply):
            return
        assert run.run.inputs and run._session.raw_event_by_id(event.message_id)
        assert not release.is_set()
        if event.reply_to_user_message_id == "question-1":
            assert run.run.inputs.buffer.offer(
                UserInput("question-2", "question-2", surface=DESKTOP_CHAT_SURFACE)
            )
            return
        assert event.reply_to_user_message_id == "question-2"
        on_progress()
        release.set()

    monkeypatch.setattr(run.loop.command_progress, "respond", respond)
    monkeypatch.setattr(run.inputs, "control_event_callback", observed)


@pytest.mark.parametrize("outcome", ["exit", "cancel", "restart"])
def test_result_stays_with_original_proposal_after_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    model = _BatchModel()
    tool = _WaitingEcho()
    registry = ToolRegistry([tool])
    manager = _manager(tmp_path, model, registry=registry, runtime_instance_id="old")
    sid = _create(manager)
    conv = manager.start_conversation(manager.open(sid))
    run = conv.execution()
    buf = RunInputBuffer(sid, "run")
    tool.buf = buf
    buf.offer(UserInput("first", "download", surface=DESKTOP_CHAT_SURFACE))
    stop = CancellationToken()
    restart_root = tmp_path / "restart" if outcome == "restart" else tmp_path

    def on_progress() -> None:
        if outcome == "restart":
            # Reopen a journal ending immediately after the second answer.
            # No command outcome from the live process is visible to it.
            snapshot = restart_root / "sessions" / f"{sid}.jsonl"
            snapshot.parent.mkdir(parents=True)
            snapshot.write_bytes((tmp_path / "sessions" / snapshot.name).read_bytes())
        if outcome == "cancel":
            stop.cancel(CancelReason.EXPLICIT_REQUEST)

    _install_interjections(monkeypatch, run, tool.release, on_progress)
    events = run.stream(
        "download",
        user_event_id="first",
        run_id="run",
        surface=DESKTOP_CHAT_SURFACE,
        input_buffer=buf,
        cancel_check=stop.raise_if_cancelled,
    )
    try:
        if outcome == "cancel":
            with pytest.raises(RunCancelled):
                list(events)
        else:
            observed = list(events)
            original = next(e for e in observed if isinstance(e, ToolCallRequest))
            results = [e for e in observed if isinstance(e, ToolCallResult)]
            assert [e.reply_to_user_message_id for e in results] == ["first", "first", "question-2"]
            assert results[0].assistant_segment_id == original.assistant_segment_id
            assert results[1].error_code == "superseded_before_dispatch"
            assert tool.calls == ["download", "verify"]
            rows = model.received[1]
            ids = [row.get("tool_call_id") or row.get("content") for row in rows]
            assert ids[-6:] == ["download", "stale", "question-1", "step-1", "question-2", "step-2"]
        stored = [e for e in conv.session.events if e.type == "tool_call_result"]
        assert [e.meta["reply_to_user_message_id"] for e in stored[:2]] == ["first", "first"]
        assert conv._session_model_history.unmatched_tool_calls() == ()
    finally:
        tool.release.set()
        manager.close()

    before = list(tool.calls)
    restarted_model = _RecordingLLM()
    store = JsonlSessionStore(restart_root / "sessions")
    reconciler = ToolTransactionReconciler(store, runtime_instance_id="new")
    restored = _manager(
        restart_root,
        restarted_model,
        registry=registry,
        store=store,
        transaction_reconciler=reconciler,
        runtime_instance_id="new",
    )
    try:
        session = restored.open(sid)
        reopened = restored.start_conversation(session)
        if outcome == "restart":
            recovered = [e for e in reopened.session.events if e.type == "tool_call_result"]
            assert len(recovered) == 2
            assert all(e.meta["reply_to_user_message_id"] == "first" for e in recovered)
            assert all(e.payload["transaction_status"] == "interrupted" for e in recovered)
        cold = reopened.session.llm_messages
        step = next(i for i, m in enumerate(cold) if m.content == "step-2")
        assert "tool_calls" not in cold[step].meta
        assert [m.role for m in cold[step - 5 : step + 1]] == [
            "tool",
            "tool",
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        list(reopened.stream("next", surface=DESKTOP_CHAT_SURFACE))
        wire = restarted_model.received[0]
        SessionModelHistory.validate_provider_tool_history(wire)
        for item in ("step-1", "step-2"):
            assert sum(m.get("content") == item for m in wire) == 1
        assert [m["tool_call_id"] for m in wire if m["role"] == "tool"][:2] == ["download", "stale"]
        assert tool.calls == before
    finally:
        restored.close()


@pytest.mark.parametrize("channel", ["notification", "scheduled"])
def test_progress_is_not_a_completion_body(channel: Literal["notification", "scheduled"]) -> None:
    event = Event(
        "assistant_message",
        "update",
        datetime.now(UTC),
        {"content": "still working", "command_progress": True, "phase": "unknown"},
        {"run_id": "run"},
    )
    assert not select_result_text([event], "run", completed=True, channel=channel)


def test_progress_preserves_responses_tool_pairing_and_final_phase(
    responses_runtime: transport._Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, model, _, probe = responses_runtime
    sid = transport._create(manager)
    run = manager.start_conversation(manager.open(sid)).execution()
    buf = RunInputBuffer(sid, "run")
    buf.offer(UserInput("first", "inspect", surface=DESKTOP_CHAT_SURFACE))
    release = threading.Event()
    invoke = probe.invoke

    def hold_first_call(args: dict[str, Any]) -> ToolResult:
        if not release.is_set():
            _hold_command(buf, release, "call")
        return invoke(args)

    def ask_for_verification() -> None:
        model.invoke_tool = True

    monkeypatch.setattr(probe, "invoke", hold_first_call)
    model.invoke_tool = True
    _install_interjections(monkeypatch, run, release, ask_for_verification)
    try:
        list(
            run.stream(
                "inspect",
                user_event_id="first",
                run_id="run",
                surface=DESKTOP_CHAT_SURFACE,
                input_buffer=buf,
            )
        )
    finally:
        release.set()
    assert probe.calls == 2
    # The gateway repeats "call" for verification. Canonical remapping of
    # that ID forces a full third request, whereas the first suffix is safe.
    assert model.previous == [None, "response-1", None]
    suffix = model.frames[1]["input"]
    assert suffix[0]["type"] == "function_call_output"
    assert suffix[0]["call_id"] == "call"
    assert [m.get("role") for m in suffix[1:]] == ["user", "assistant", "user", "assistant"]
    assert str(suffix).count("data:image/") == 1
    assert all(str(suffix).count(f"step-{i}") == 1 for i in (1, 2))
    complete = model.frames[2]["input"]
    calls = [m["call_id"] for m in complete if m.get("type") == "function_call"]
    outputs = [m["call_id"] for m in complete if m.get("type") == "function_call_output"]
    assert len(set(calls)) == 2 and calls == outputs
    assert all(str(complete).count(f"step-{i}") == 1 for i in (1, 2))
    latest = [e for e in run._session.events if e.type == "assistant_phase"][-1]
    assert latest.payload["validation"] == "valid"
    assert latest.meta["reply_to_user_message_id"] == "question-2"
