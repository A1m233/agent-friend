"""A follow-up can arrive after sampling finishes but before the run seals."""

from __future__ import annotations

from pathlib import Path

import pytest
from agent.conversation_events import InputApplied, TextDelta, TurnDone
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.system_prompt import DESKTOP_CHAT_SURFACE

from agent import JsonlSessionStore

from .test_conversation_execution_contract import _action, _BoundModel, _conversation, _reply
from .test_tool_calling_integration import SpySocialAuthRequestTool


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
