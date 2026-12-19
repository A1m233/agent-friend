"""Journal ownership and legacy boundaries for direct Conversation callers."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agent.sessions.events import Event, EventType
from agent.sessions.manager import delivered_message_events
from agent.sessions.replay import ReplayConflict
from agent.sessions.steering import applied_input_event

from agent import AssistantPhaseStatus, TextDelta, TurnDone

from .test_assistant_phase import NativeModel, _make_conversation, items


def row(kind: EventType, uid: str, run: str | None, **payload: Any) -> Event:
    return Event(kind, uid, datetime.now(UTC), payload, {"run_id": run} if run else {})


@pytest.mark.parametrize("owner", [None, "original"])
def test_share_and_foreign_status_have_no_replay_ownership(
    tmp_path: Path, owner: str | None
) -> None:
    model = NativeModel()
    conv = _make_conversation(tmp_path, fake_llm=model)
    conv.session.append(row("user_message", "root", owner, content="question"))
    conv.session.append(row("assistant_message", "a", owner, content="before"))
    for delivery in delivered_message_events("d", "not my answer", "external", "source"):
        conv.session.append(replace(delivery, meta={**delivery.meta, "deferred_delivery": True}))
    conv.session.append(row("assistant_message", "alien", "foreign", content="x", partial=True))
    conv.session.append(row("run_terminal", "failed", "foreign", status="failed"))
    conv.session.append(row("assistant_message", "b", owner, content="after"))
    conv.session.append(row("system_trigger", "next", "another"))
    conv.session.append(row("assistant_message", "c", "another", content="independent"))
    before = list(conv.session.events)
    replay = list(conv.stream("question", user_event_id="root", run_id="read"))
    assert [(e.message_id, e.text) for e in replay if isinstance(e, TextDelta)] == [
        ("a", "before"),
        ("b", "after"),
    ]
    assert isinstance(replay[-1], TurnDone) and replay[-1].stop_reason == "idempotent_replay"
    assert model.received == [] and conv.session.events == before


@pytest.mark.parametrize(
    "fault",
    ["inactive", "duplicate", "receipt", "no_answer", "no_terminal", "partial", "wrong_reply"],
)
def test_known_but_unproven_input_never_starts_over(tmp_path: Path, fault: str) -> None:
    model = NativeModel()
    conv = _make_conversation(tmp_path, fake_llm=model)
    if fault == "no_terminal":
        conv.session.append(row("run_started", "start", "run", run_id="run"))
    user = row("user_message", "old", "run", content="goal")
    conv.session.append(replace(user, type="user_input_received") if fault == "receipt" else user)
    if fault != "no_answer":
        reply = row(
            "assistant_message", "answer", "run", content="answer", partial=fault == "partial"
        )
        if fault == "wrong_reply":
            reply = replace(reply, meta={**reply.meta, "reply_to_user_message_id": "other"})
        conv.session.append(reply)
    if fault == "inactive":
        conv.session.append(row("turn_rewrite", "edit", "new", inactive_event_uuids=["old"]))
    if fault == "duplicate":
        conv.session.append(user)
    before = list(conv.session.events)
    with pytest.raises(ReplayConflict):
        list(conv.stream("goal", run_id="retry", user_event_id="old"))
    assert conv.session.events == before and model.received == []


def test_edit_invalidates_the_original_and_source_cannot_change(tmp_path: Path) -> None:
    model = NativeModel(script=[items(), items()])
    conv = _make_conversation(tmp_path, fake_llm=model)
    list(conv.stream("first", run_id="original", user_event_id="old"))
    with pytest.raises(ReplayConflict):
        list(conv.stream("first", user_event_id="old", request_source={"kind": "scheduled_task"}))
    list(conv.edit_resend_latest("second", expected_user_uuid="old", run_id="new"))
    with pytest.raises(ReplayConflict):
        list(conv.stream("first", user_event_id="old"))
    assert len(model.received) == 2


def test_replay_keeps_adopted_supplement_and_its_segment_only(tmp_path: Path) -> None:
    model = NativeModel()
    conv = _make_conversation(tmp_path, fake_llm=model)
    conv.session.append(row("user_message", "root", "run", content="original"))
    conv.session.append(row("assistant_message", "first", "run", content="earlier"))
    receipt = row("user_input_received", "extra", "run", content="new instructions")
    conv.session.append(replace(receipt, meta={**receipt.meta, "input_starts_run": False}))
    conv.session.append(applied_input_event("run", 1, ["extra"]))
    final = row("assistant_message", "second", "run", content="updated")
    conv.session.append(
        replace(
            final,
            meta={
                **final.meta,
                "assistant_segment_id": "new-segment",
                "reply_to_user_message_id": "extra",
            },
        )
    )
    result = [
        event
        for event in conv.stream("original", user_event_id="root")
        if isinstance(event, TextDelta)
    ]
    assert [e.message_id for e in result] == ["first", "second"]
    assert result[-1].reply_to_user_message_id == "extra"
    assert result[-1].assistant_segment_id == "new-segment"
    assert not model.received


@pytest.mark.parametrize("scoped", [True, False], ids=["reply-segments", "legacy-run"])
def test_replay_preserves_phase_scope_and_orders_items_within_each_reply(
    tmp_path: Path, scoped: bool
) -> None:
    model = NativeModel()
    conv = _make_conversation(tmp_path, fake_llm=model)

    def append(event: Event, target: str) -> None:
        if scoped or event.type == "assistant_message":
            event = replace(
                event,
                meta={
                    **event.meta,
                    "assistant_segment_id": f"segment-{target}",
                    "reply_to_user_message_id": target,
                },
            )
        conv.session.append(event)

    conv.session.append(row("user_message", "root", "run", content="original"))
    append(row("assistant_phase", "p1", "run", mode="legacy", validation="pending"), "root")
    append(row("assistant_message", "late", "run", item_index=2, content="two"), "root")
    append(row("assistant_message", "early", "run", item_index=1, content="one"), "root")
    append(row("assistant_phase", "p2", "run", mode="legacy", validation="conflict"), "root")
    receipt = row("user_input_received", "extra", "run", content="new instructions")
    conv.session.append(replace(receipt, meta={**receipt.meta, "input_starts_run": False}))
    conv.session.append(applied_input_event("run", 1, ["extra"]))
    append(row("assistant_phase", "p3", "run", mode="legacy", validation="valid"), "extra")
    append(row("assistant_message", "last", "run", content="three", phase="final_answer"), "extra")
    before = list(conv.session.events)
    replay = list(conv.stream("original", user_event_id="root", run_id="read"))
    assert [e.message_id for e in replay if isinstance(e, TextDelta)] == ["early", "late", "last"]
    statuses = [e for e in replay if isinstance(e, AssistantPhaseStatus)]
    assert all(e.run_id == "read" and e.mode == "legacy" for e in statuses)
    assert [
        (e.assistant_segment_id, e.reply_to_user_message_id, e.validation) for e in statuses
    ] == (
        [("segment-root", "root", "conflict"), ("segment-extra", "extra", "valid")]
        if scoped
        else [(None, None, "valid")]
    )
    assert not model.received and conv.session.events == before
