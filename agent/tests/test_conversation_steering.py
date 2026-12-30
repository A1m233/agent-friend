from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest
from agent.approvals import ApprovalBroker
from agent.command_runtime.models import CommandApprovalDetails, PendingCommandApproval
from agent.conversation_events import (
    AssistantSegmentStarted,
    InputReceived,
    TextDelta,
    ToolCallRequest,
    TurnDone,
)
from agent.runtime.steering import RunControl, RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.sessions.events import Event
from agent.sessions.manager import delivered_message_events
from agent.sessions.steering import received_user_input
from agent.system_prompt import DESKTOP_CHAT_SURFACE

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    Session,
    ToolRegistry,
    ToolResult,
)
from llm_providers import (
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
    ModelResponse,
)


class Model:
    context_window = 128_000

    def __init__(self, tools: bool) -> None:
        self.tools = tools
        self.requests: list[ModelRequest] = []

    def generate(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("unexpected non-streaming call")

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.requests.append(request)
        if len(self.requests) == 1:
            if self.tools:
                yield LLMToolCallDelta(
                    index=0, tool_call_id="call", tool_name="work", args_json_delta="{}"
                )
                yield LLMTurnDone(stop_reason="tool_calls")
                return
            yield LLMTextDelta(text="visible prefix")
            yield LLMTextDelta(text="obsolete tail")
        else:
            yield LLMTextDelta(text="new answer")
        yield LLMTurnDone(stop_reason="end_turn")


class Work:
    tool_access = "command"
    name: ClassVar[str] = "work"
    description: ClassVar[str] = "Test action"
    parameters_schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

    def __init__(self, broker: ApprovalBroker | None = None) -> None:
        self.starts = 0
        self.broker = broker

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        if self.broker:
            proposal = PendingCommandApproval.create(
                session_id="s",
                run_id="r",
                tool_call_id="call",
                reason="test",
                details=CommandApprovalDetails(
                    cmd="echo result",
                    argv=("echo", "result"),
                    execution="host_user",
                    workdir="C:/work",
                    cwd_source="explicit",
                    mode="buffered",
                    timeout_seconds=5,
                    filesystem_access="unrestricted",
                    additional_roots=(),
                    host_derived_roots=(),
                    network_access="disabled",
                    interactive=False,
                ),
            )
            approved = self.broker.request(proposal, timeout_seconds=6)
            if not approved or not approved.approved:
                return ToolResult(text="denied", is_error=True)
        self.starts += 1
        return ToolResult(text="real result")


def setup_turn(
    tmp_path: Path, model: Model, tool: Work | None = None
) -> tuple[Conversation, RunInputBuffer]:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(
        title="steering",
        persona="default",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        model="deepseek/deepseek-chat",
        session_id="s",
    )
    store.create(session)
    catalog = PersonaCatalog(external_dir=tmp_path / "personas")
    conv = Conversation(
        session=session,
        store=store,
        llm_client=model,
        catalog=catalog,
        prompt_builder=MarkdownPromptBuilder(
            persona_id=BUILTIN_DEFAULT_PERSONA_ID, catalog=catalog
        ),
        context_manager=NaiveContextManager(),
        tool_registry=ToolRegistry([tool] if tool else []),
    )
    buf = RunInputBuffer("s", "r")
    buf.offer(UserInput("first", "initial request", surface=DESKTOP_CHAT_SURFACE))
    return conv, buf


@pytest.mark.parametrize("tool_mode", [False, True])
def test_followup_changes_active_sampling_or_prevents_dispatch(
    tmp_path: Path, tool_mode: bool
) -> None:
    model = Model(tool_mode)
    tool = Work() if tool_mode else None
    conv, buf = setup_turn(tmp_path, model, tool)
    visible = []
    segments = []
    for event in conv.stream(
        "initial request",
        user_event_id="first",
        run_id="r",
        surface=DESKTOP_CHAT_SURFACE,
        input_buffer=buf,
    ):
        if isinstance(event, TextDelta):
            visible.append(event.text)
        if isinstance(event, AssistantSegmentStarted):
            segments.append(event.reply_to_user_message_id)
        if isinstance(event, ToolCallRequest) or (
            isinstance(event, TextDelta) and event.text == "visible prefix"
        ):
            for i in range(3):
                buf.offer(UserInput(f"new-{i}", f"followup {i}", surface=DESKTOP_CHAT_SURFACE))
    assert len(model.requests) == 2
    messages = model.requests[-1].messages
    users = [m["content"] for m in messages if m["role"] == "user"]
    assert [x for x in users if x.startswith("followup")] == [f"followup {i}" for i in range(3)]
    assert segments == ["first", "new-2"]
    if tool:
        assert tool.starts == 0
        results = [m["content"] for m in messages if m["role"] == "tool"]
        assert (
            len(results) == 1
            and "用户补充了新信息，本次工具调用在派发前中止，尚未执行。" in results[0]
        )
    else:
        assert visible == ["visible prefix", "new answer"]
        assert any(
            m["role"] == "assistant" and m.get("content") == "visible prefix" for m in messages
        )
        visible_event = next(
            e for e in conv.session.events if e.payload.get("content") == "visible prefix"
        )
        assert visible_event.payload["interruption_reason"] == "sampling_preempted"
        assert visible_event.meta["reply_to_user_message_id"] == "first"
        assert conv.session.events.index(visible_event) < next(
            i for i, e in enumerate(conv.session.events) if e.uuid == "new-0"
        )


def test_explicit_resume_applies_interrupted_inputs_without_resending_root(tmp_path: Path) -> None:
    model = Model(False)
    conv, buf = setup_turn(tmp_path, model)
    list(conv.stream("initial request", user_event_id="first", run_id="r", input_buffer=buf))
    now = datetime.now(UTC)
    receipt = received_user_input(
        UserInput("later", "remember this", surface=DESKTOP_CHAT_SURFACE), "r"
    )
    for event in (
        receipt,
        Event(
            type="run_terminal",
            uuid="stopped",
            ts=now,
            payload={"run_id": "r", "status": "interrupted"},
        ),
        Event(
            type="run_started",
            uuid="resume",
            ts=now,
            payload={"run_id": "next", "source_run_id": "r", "root_run_id": "r"},
        ),
    ):
        conv._store.append_event("s", event)
        conv.session.append(event)
    list(conv.continue_after_tool_error(run_id="next", source_run_id="r"))
    rows = model.requests[-1].messages
    assert sum(row.get("content") == "remember this" for row in rows) == 1
    assert [
        e.uuid for e in conv.session.events if e.type in {"user_input_received", "user_message"}
    ] == ["first", "later"]
    assert [e.payload["message_ids"] for e in conv.session.events if e.type == "input_applied"] == [
        ["first"],
        ["later"],
    ]


def test_approval_wait_receives_without_retiring_the_original_proposal(tmp_path: Path) -> None:
    model = Model(True)
    broker = ApprovalBroker()
    tool = Work(broker)
    conv, buf = setup_turn(tmp_path, model, tool)
    pending, received = threading.Event(), threading.Event()
    delivery_received = threading.Event()
    owner = RunControl()
    broker.add_listener(lambda item: pending.set() if item["status"] == "pending" else None)
    conv.set_control_event_callback(
        lambda ev: (
            received.set() if isinstance(ev, InputReceived) and ev.message_id == "second" else None
        )
    )

    def run() -> list[Any]:
        owner.bind_receipt_owner()
        return list(
            conv.stream(
                "initial request",
                user_event_id="first",
                run_id="r",
                surface=DESKTOP_CHAT_SURFACE,
                input_buffer=buf,
                cancel_check=owner.raise_if_cancelled,
            )
        )

    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(run)
        try:
            assert pending.wait(4)
            earlier = buf.offer(UserInput("before", "before share", surface=DESKTOP_CHAT_SURFACE))
            assert earlier and earlier.wait(3).message_id == "before"

            def receive_share() -> None:
                for raw in delivered_message_events("p", "prepared share", "inner", "wake"):
                    fact = replace(raw, meta={**raw.meta, "deferred_delivery": True})
                    conv._store.append_event("s", fact)
                    conv.session.append(fact)
                delivery_received.set()

            assert owner.offer_receipt("p", receive_share)
            assert delivery_received.wait(3)
            assert not any(
                m.content == "prepared share" for m in conv.session.business_llm_messages
            )
            ticket = buf.offer(
                UserInput("second", "while approval pending", surface=DESKTOP_CHAT_SURFACE)
            )
            assert ticket and ticket.wait(3).message_id == "second"
            assert received.wait(1)
            (proposal,) = broker.pending()
            assert proposal.status == "pending" and tool.starts == 0
            assert broker.decide(
                proposal.request_id,
                proposal.fully_approved_decision(),
                session_id="s",
                run_id="r",
                expected_version=proposal.version,
            )
            assert any(isinstance(e, TurnDone) for e in task.result(5))
        finally:
            broker.cancel_run("s", "r")
    assert tool.starts == 1 and len(model.requests) == 2
    rows = model.requests[-1].messages
    tool_index = next(
        i for i, m in enumerate(rows) if m["role"] == "tool" and "real result" in m["content"]
    )
    texts = [m.get("content") for m in rows]
    assert (
        tool_index
        < texts.index("before share")
        < texts.index("prepared share")
        < texts.index("while approval pending")
    )


def test_stop_at_approval_return_blocks_the_action(tmp_path: Path) -> None:
    from agent.runtime.cancellation import CancelReason, RunCancelled

    owner = RunControl()
    model = Model(True)
    broker = ApprovalBroker()
    tool = Work(broker)
    conv, buf = setup_turn(tmp_path, model, tool)
    decisions: list[str] = []

    def approve(item: dict[str, object]) -> None:
        if item["status"] != "pending":
            return
        (proposal,) = broker.pending()
        if broker.decide(
            proposal.request_id,
            proposal.fully_approved_decision(),
            session_id="s",
            run_id="r",
            expected_version=proposal.version,
        ):
            decisions.append(proposal.status)
        # The decision was recorded but has not yet returned to the tool worker.
        owner.cancel(CancelReason.EXPLICIT_REQUEST)
        broker.cancel_run("s", "r")

    broker.add_listener(approve)
    with pytest.raises(RunCancelled):
        list(
            conv.stream(
                "initial request",
                user_event_id="first",
                run_id="r",
                surface=DESKTOP_CHAT_SURFACE,
                input_buffer=buf,
                cancel_check=owner.raise_if_cancelled,
            )
        )
    assert decisions == ["approved"]
    assert not broker.pending()
    assert tool.starts == 0
    assert len(model.requests) == 1
