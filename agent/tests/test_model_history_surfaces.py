"""One task crossing the real conversation entries, with or without cold reloads."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent.conversation_events import AssistantSegmentStarted, InputApplied, InputReceived
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.sessions.steering import received_user_input
from agent.system_prompt import DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE, VOICE_CALL_SURFACE
from agent.time_provider import CallableTimeProvider

from agent import JsonlSessionStore
from memory import MemoryContext

from .test_session_rollout import _create, _manager, _RecordingLLM, _SequencedMemory

_CLOCK = CallableTimeProvider(lambda: datetime(2026, 12, 18, 6, 10, tzinfo=UTC))
_GOALS = ("draft the itinerary", "change to Saturday", "use the train", "confirm the route")
_SURFACES = ('type="desktop_chat"', 'provider="qq"', 'type="voice_call"', 'available="false"')


def _cross_surfaces(path: Path, *, reopen: bool) -> list[list[dict[str, Any]]]:
    memory = _SequencedMemory([MemoryContext(f"recall-{index}", []) for index in range(4)])
    model = _RecordingLLM([f"answer-{index}" for index in range(4)])
    manager = _manager(path, model, memory=memory, time_provider=_CLOCK)
    try:
        sid = _create(manager)
        conv = manager.start_conversation(manager.open_for_execution(sid))
        for index, goal in enumerate(_GOALS):
            if index and reopen:
                manager.close()
                manager = _manager(path, model, memory=memory, time_provider=_CLOCK)
                conv = manager.start_conversation(manager.open_for_execution(sid))
            if index < 2:
                surface = DESKTOP_CHAT_SURFACE if index == 0 else IM_QQ_SURFACE
                destination = None if index == 0 else "qq|bind|c2c|chat|im:qq:chat"
                run, mid = f"run-{index}", f"input-{index}"
                buffer = RunInputBuffer(sid, run)
                buffer.offer(
                    UserInput(mid, goal, surface=surface, interaction_destination_id=destination)
                )
                events = list(
                    conv.stream(
                        goal, user_event_id=mid, run_id=run, surface=surface, input_buffer=buffer
                    )
                )
                assert [e.message_id for e in events if isinstance(e, InputReceived)] == [mid]
                assert [e.message_ids for e in events if isinstance(e, InputApplied)] == [(mid,)]
                (segment,) = [e for e in events if isinstance(e, AssistantSegmentStarted)]
                assert segment.reply_to_user_message_id == mid
                assert segment.interaction_destination_id == destination
                assert segment.surface == surface
            else:
                # The OpenAI-compatible route passes no surface for ordinary text.
                list(
                    conv.stream(
                        goal,
                        channel="voice" if index == 2 else "text",
                        surface=VOICE_CALL_SURFACE if index == 2 else None,
                    )
                )
            if index == 1:
                manager.append_received_input(
                    sid,
                    received_user_input(UserInput("waiting", "not adopted"), "other-run"),
                )
            assert len(model.received) == index + 1
            request = model.received[-1]
            contents = [row["content"] for row in request]
            assert "not adopted" not in contents
            assert [part for part in contents if part in _GOALS] == list(_GOALS[: index + 1])
            assert [row["content"] for row in request if row["role"] == "assistant"] == [
                f"answer-{previous}" for previous in range(index)
            ]
            assert _SURFACES[index] in next(
                text for text in reversed(contents) if 'contributor="surface"' in text
            )
            channel = "voice" if index == 2 else "text"
            assert f'channel="{channel}"' in next(
                text
                for text in reversed(contents)
                if text.startswith("<agent_friend_channel_context")
            )
            for previous in range(index + 1):
                (position,) = [i for i, part in enumerate(contents) if f"recall-{previous}" in part]
                assert position == contents.index(_GOALS[previous]) + 1
        assert not memory.values
    finally:
        manager.close()
    stored = JsonlSessionStore(path / "sessions").load(sid)
    assert [e.uuid for e in stored.events if e.type == "user_input_received"] == [
        "input-0",
        "input-1",
        "waiting",
    ]
    assert [e.payload["message_ids"] for e in stored.events if e.type == "input_applied"] == [
        ["input-0"],
        ["input-1"],
    ]
    return model.received


def test_cross_surface_task_continuity(tmp_path: Path) -> None:
    assert _cross_surfaces(tmp_path / "cold", reopen=True) == _cross_surfaces(
        tmp_path / "resident", reopen=False
    )


def test_autonomous_wakeup_retains_its_own_recall_without_adopting_a_human_input(
    tmp_path: Path,
) -> None:
    model = _RecordingLLM(["wakeup result", "human answer"])
    memory = _SequencedMemory([MemoryContext("activity clue", []), MemoryContext("new clue", [])])
    manager = _manager(tmp_path, model, memory=memory, time_provider=_CLOCK)
    try:
        sid = _create(manager)
        conversation = manager.start_conversation(manager.open_for_execution(sid))
        list(
            conversation.dispatch_system_turn(
                source_kind="companionship",
                system_prompt_addendum="check the activity",
                presentation="none",
                tool_mode="normal",
                recall_query="private retrieval query",
                run_id="activity",
            )
        )
    finally:
        manager.close()
    manager = _manager(tmp_path, model, memory=memory, time_provider=_CLOCK)
    try:
        conversation = manager.start_conversation(manager.open_for_execution(sid))
        list(conversation.stream("human followup", surface=DESKTOP_CHAT_SURFACE))
        wakeup, followup = model.received
        assert followup[: len(wakeup)] == wakeup
        assert "private retrieval query" not in str(followup)
        for text in ("check the activity", "wakeup result", "activity clue", "new clue"):
            assert str(followup).count(text) == 1
        events = conversation.session.events
        assert [e.payload["source_kind"] for e in events if e.type == "system_trigger"] == [
            "companionship"
        ]
        assert [e.payload["content"] for e in events if e.type == "user_message"] == [
            "human followup"
        ]
    finally:
        manager.close()
