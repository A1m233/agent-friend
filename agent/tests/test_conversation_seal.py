"""A follow-up can arrive after sampling finishes but before the run seals."""

from __future__ import annotations

from pathlib import Path

import pytest
from agent.conversation_events import AssistantPhaseStatus, InputApplied, TextDelta, TurnDone
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.sessions.reading.turns import RecoveredEvents, completed_reply
from agent.system_prompt import DESKTOP_CHAT_SURFACE
from agent.tools.registry import ToolRegistry

from agent import JsonlSessionStore
from llm_providers import (
    LanguageModelCapabilities,
    LLMAssistantItemDone,
    LLMAssistantItemStart,
    LLMStreamEvent,
    LLMTextDelta,
    LLMTurnDone,
)

from .test_conversation_execution_contract import _action, _BoundModel, _conversation, _reply
from .test_tool_calling_integration import SpySocialAuthRequestTool, _make_conversation


def _phased_reply(key: str, *, progress: bool = False) -> list[LLMStreamEvent]:
    events: list[LLMStreamEvent] = [
        LLMAssistantItemStart(key, 0, "final_answer"),
        LLMTextDelta(key, item_id=key, output_index=0, phase="final_answer"),
        LLMAssistantItemDone(key, 0, "final_answer"),
    ]
    if progress:
        events.extend(
            [
                LLMAssistantItemStart("late", 1, "commentary"),
                LLMTextDelta("more", item_id="late", output_index=1, phase="commentary"),
                LLMAssistantItemDone("late", 1, "commentary"),
            ]
        )
    events.append(LLMTurnDone("end_turn"))
    return events


@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("native", [False, True])
def test_followup_starts_its_own_phase_validation(
    tmp_path: Path, conflict: bool, native: bool
) -> None:
    class FollowupBuffer(RunInputBuffer):
        def try_seal(self) -> bool:
            if self.revision == 1:
                assert self.offer(UserInput("second", "adjust", surface=DESKTOP_CHAT_SURFACE))
            return super().try_seal()

    class Model(_BoundModel):
        capabilities = LanguageModelCapabilities("native" if native else "unverified")

    action: list[LLMStreamEvent] = [
        LLMAssistantItemStart("update", 0, "commentary"),
        LLMTextDelta("working", item_id="update", output_index=0, phase="commentary"),
        LLMAssistantItemDone("update", 0, "commentary"),
        *_action("check"),
    ]
    model = Model(_phased_reply("initial", progress=conflict), action, _phased_reply("updated"))
    conv = _make_conversation(
        tmp_path, fake_llm=model, registry=ToolRegistry([SpySocialAuthRequestTool()])
    )
    inputs = FollowupBuffer(conv.session.session_id, "run")
    assert inputs.offer(UserInput("first", "begin", surface=DESKTOP_CHAT_SURFACE))
    events = list(
        conv.stream(
            "begin",
            user_event_id="first",
            run_id="run",
            surface=DESKTOP_CHAT_SURFACE,
            input_buffer=inputs,
        )
    )
    assert len(model.requests) == 3
    for request in model.requests:
        assert ("可见消息阶段" in request.messages[0]["content"]) == native
        assert all("phase_origin" not in message for message in request.messages)
    assert [ev.stop_reason for ev in events if isinstance(ev, TurnDone)] == ["end_turn"]
    saved = JsonlSessionStore(tmp_path / "sessions").load(conv.session.session_id).active_events
    phases = [ev for ev in saved if ev.type == "assistant_phase"]
    assert [(ev.meta["reply_to_user_message_id"], ev.payload["validation"]) for ev in phases] == [
        ("first", "pending"),
        ("first", "conflict" if conflict else "valid"),
        ("second", "pending"),
        ("second", "missing_final"),
        ("second", "valid"),
    ]
    assert [ev.meta["assistant_segment_id"] for ev in phases] == [
        ev.assistant_segment_id for ev in events if isinstance(ev, AssistantPhaseStatus)
    ]
    assert phases[0].meta["assistant_segment_id"] != phases[-1].meta["assistant_segment_id"]
    assert completed_reply(RecoveredEvents.for_run(saved, "run"), "run") == "updated"


@pytest.mark.parametrize("budget_exhausted", [False, True], ids=["ordinary", "budget"])
def test_followup_at_seal_keeps_completed_reply_and_finishes_once(
    tmp_path: Path, budget_exhausted: bool
) -> None:
    seals: list[bool] = []

    class RacingBuffer(RunInputBuffer):
        def try_seal(self) -> bool:
            # The first answer is complete. Exercise failed sealing, not sampling preemption.
            if not seals:
                followup = UserInput("second", "adjust", surface=DESKTOP_CHAT_SURFACE)
                assert self.offer(followup) is not None
            sealed = super().try_seal()
            seals.append(sealed)
            return sealed

    actions = [_action("one"), _action("two")] if budget_exhausted else []
    model = _BoundModel(*actions, _reply("original answer"), _reply("updated answer"))
    tool = SpySocialAuthRequestTool()
    conv = _conversation(tmp_path, model, _BoundModel(), tool)
    inputs = RacingBuffer("room", "run")
    assert inputs.offer(UserInput("first", "begin", surface=DESKTOP_CHAT_SURFACE)) is not None
    events = list(
        conv.stream(
            "begin",
            user_event_id="first",
            run_id="run",
            surface=DESKTOP_CHAT_SURFACE,
            input_buffer=inputs,
        )
    )

    assert seals == [False, True]
    assert inputs.offer(UserInput("late", "next run", surface=DESKTOP_CHAT_SURFACE)) is None
    assert [e.message_ids for e in events if isinstance(e, InputApplied)] == [
        ("first",),
        ("second",),
    ]
    (done,) = [e for e in events if isinstance(e, TurnDone)]
    assert done.stop_reason == ("budget_exhausted" if budget_exhausted else "end_turn")
    assert done.total_tool_calls == len(tool.seen_args) == len(actions)
    assert [bool(request.tools) for request in model.requests] == (
        [True, True, False, False] if budget_exhausted else [True, True]
    )
    assert sum(row.get("content") == "adjust" for row in model.requests[-1].messages) == 1
    replies = [("original answer", "first"), ("updated answer", "second")]
    assert [
        (e.text, e.reply_to_user_message_id) for e in events if isinstance(e, TextDelta)
    ] == replies
    saved = JsonlSessionStore(tmp_path / "sessions").load("room")
    assert [
        (e.payload["content"], e.meta["reply_to_user_message_id"], e.payload["partial"])
        for e in saved.active_events
        if e.type == "assistant_message"
    ] == [(text, target, False) for text, target in replies]
