"""Freeze the action's evidence at the request that emitted the tool call."""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import pytest
from agent.memory_feed import CoreActionInputs, project_core_action_input
from agent.session_requests.user_input import UserInput
from agent.sessions import Event, Session
from agent.sessions.manager import delivered_message_events
from agent.sessions.steering import applied_input_event, received_user_input

from memory import ConversationFragment

NOW = datetime(2026, 7, 1, tzinfo=UTC)


def session() -> Session:
    source = Session.new(
        "action", "default", "test", session_id="s", created_at=NOW, persona_id="p"
    )
    source.use_committed_history()
    return source


def expected(source: Session, start: int, end: int) -> ConversationFragment:
    return project_core_action_input(
        source.events[start:end],
        session_id="s",
        persona_id="p",
        session_creation_identity=NOW.isoformat(),
    )


def share(delivery: str) -> list[Event]:
    return [
        replace(event, meta={**event.meta, "deferred_delivery": True})
        for event in delivered_message_events(delivery, "independent", "other", "task")
    ]


def test_request_scope_and_partial_share_match_reference_projection() -> None:
    from .test_message_references import _reference

    source = session()
    source.append(Event("user_message", "before", NOW, {"content": "prior task"}))
    start = len(source.events)
    inputs = CoreActionInputs(source, start)
    receipt = received_user_input(
        UserInput("receipt", "owner", references=(_reference(),)), "prior"
    )
    source.append(receipt)
    source.append(
        Event(
            "run_started",
            "resume",
            NOW,
            {"run_id": "now", "source_run_id": "prior"},
            {"run_id": "now"},
        )
    )
    source.append(applied_input_event("now", 1, ["receipt"]))
    for record in (
        received_user_input(UserInput("pending", "late"), "now"),
        Event(
            "user_message",
            "auto",
            NOW,
            {"content": "scheduled", "request_source": {"kind": "scheduled_task"}},
        ),
    ):
        source.append(record)
    read = inputs.for_request()
    action = read()
    assert action == expected(source, start, len(source.events))
    assert action and [u.source_ref for u in action.utterances] == ["s#receipt"]
    assert "assistant" in action.utterances[0].text and action.utterances[0].text.endswith("owner")
    assert read() is action
    source.append(applied_input_event("now", 2, ["pending"]))
    assert read() == expected(source, start, len(source.events))
    marker, prepared = share("example")
    source.append(marker)
    before_pair = inputs.for_request()
    assert before_pair() == expected(source, start, len(source.events))
    source.append(prepared)
    assert before_pair() == expected(source, start, len(source.events))
    assert inputs.for_request()() == expected(source, start, len(source.events))
    source.append(replace(prepared, meta={**prepared.meta, "message_source": {"kind": "other"}}))
    assert inputs.for_request()() == expected(source, start, len(source.events))


def test_replacement_and_untracked_list_recompute_the_current_sources() -> None:
    source = session()
    word = Event("user_message", "u", NOW, {"content": "original"})
    source.append(word)
    inputs = CoreActionInputs(source, 1)
    read = inputs.for_request()
    materialized = inputs.for_request()
    assert materialized() == expected(source, 1, len(source.events))
    source.events[-1] = replace(word, payload={"content": "replacement"})
    assert read() == materialized() == expected(source, 1, len(source.events))
    assert inputs.for_request()() == expected(source, 1, len(source.events))
    source.events = list(source.events)
    read = inputs.for_request()
    source.events[-1] = word
    assert read() == expected(source, 1, len(source.events))


@pytest.mark.parametrize("size", [10, 1000])
def test_second_request_reuses_verified_deliveries_and_skips_unadopted_receipts(size: int) -> None:
    source = session()
    first = received_user_input(UserInput("first", "owner"), "r")
    source.append(first)
    source.append(applied_input_event("r", 0, ["first"]))
    for i in range(size):
        source.append(received_user_input(UserInput(f"p{i}", "pending"), "r"))
        source.append(Event("tool_call_result", f"tool{i}", NOW, {"content": "external"}))
        for record in share(str(i)):
            source.append(record)
    inputs = CoreActionInputs(source, 1)
    reference = expected(source, 1, len(source.events))
    assert inputs.for_request()() == reference
    source.append(Event("tool_call_result", "new", NOW, {"content": "external"}))
    type_reads = 0

    def counted_field(event: Event, name: str) -> Any:
        nonlocal type_reads
        if name == "type":
            type_reads += 1
        return object.__getattribute__(event, name)

    with (
        patch.object(Event, "__getattribute__", counted_field),
        patch.object(source, "events_in_range", wraps=source.events_in_range) as ranges,
        patch.object(source, "last_receipt_or_share", wraps=source.last_receipt_or_share) as points,
    ):
        read = inputs.for_request()
        for _ in range(6):
            assert read() == reference
        assert type_reads < 64
        assert ranges.call_count == 1
        assert points.call_count == 2
        # One selected receipt and its negative predecessor lookup. All pairs
        # validated for the first request survived the ordinary append.
        assert {call.args[0] for call in points.call_args_list} == {"user_input_received"}


def test_conversation_uses_one_action_input_for_the_model_request(tmp_path: Path) -> None:
    from agent.conversation_events import ToolCallRequest
    from agent.memory_feed import CORE_MEMORY_BARRIER_ARG
    from agent.sessions.mutations import append_to_session

    from agent import ToolRegistry, ToolResult
    from llm_providers import LLMStreamEvent, LLMTextDelta, LLMToolCallDelta, LLMTurnDone

    from .test_conversation_tool_hook import _ScriptedLLMClient
    from .test_tool_calling_integration import _DynamicMemory, _make_conversation

    fragments: list[ConversationFragment] = []

    class Memory(_DynamicMemory):
        def ensure_core_profile(
            self,
            fragment: ConversationFragment,
            fields: tuple[str, ...],
            *,
            cancel_check: Callable[[], None],
        ) -> dict[str, str]:
            assert fields == ("user.bilibili_uid",)
            fragments.append(fragment)
            return {"status": "ready"}

    class Reply:
        tool_access = "social_comment"
        name: ClassVar[str] = "bilibili_reply"
        description: ClassVar[str] = "Local test reply"
        parameters_schema: ClassVar[dict[str, object]] = {
            "type": "object",
            "properties": {"mention_user": {"type": "boolean"}},
        }

        def invoke(self, args: dict[str, Any]) -> ToolResult:
            assert args[CORE_MEMORY_BARRIER_ARG](lambda: None)["status"] == "ready"
            return ToolResult(text="local fixture")

    calls: list[LLMStreamEvent] = [
        LLMToolCallDelta(i, f"call-{i}", "bilibili_reply", '{"mention_user":true}')
        for i in range(3)
    ]
    calls.append(LLMTurnDone("tool_use"))
    llm = _ScriptedLLMClient(
        script=[
            calls,
            [LLMTextDelta("done"), LLMTurnDone("end_turn")],
        ]
    )
    conv = _make_conversation(
        tmp_path, fake_llm=llm, registry=ToolRegistry([Reply()]), memory=Memory()
    )
    late = False
    for item in conv.stream("owner identity", user_event_id="asked", run_id="fixture"):
        if not late and isinstance(item, ToolCallRequest):
            # The model already returned its calls. The persisted suffix can grow
            # while a tool waits and before the batch invokes its first tool.
            append_to_session(
                conv._store,
                conv.session,
                Event("user_message", "later", NOW, {"content": "new claim"}),
            )
            late = True
    assert late and len(llm.received) == 2 and len(fragments) == 3
    assert all(fragment is fragments[0] for fragment in fragments)
    assert [(u.text, u.source_ref) for u in fragments[0].utterances] == [
        ("owner identity", f"{conv.session.session_id}#asked"),
        ("new claim", f"{conv.session.session_id}#later"),
    ]
