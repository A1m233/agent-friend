"""Committed append and rewrite boundaries for resident model projections."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as Latch
from typing import Any

import pytest
from agent.sessions import Event, Session, SessionModelHistory
from agent.sessions.errors import SessionCorruptError
from agent.sessions.events import EventType
from agent.sessions.history_sequence import HistorySequence
from agent.sessions.model_history import model_relevant_event_uuids

NOW = datetime(2026, 12, 12, tzinfo=UTC)


def event(kind: EventType, uid: str, *, run: str = "r", **payload: Any) -> Event:
    return Event(kind, uid, NOW, payload, {"run_id": run})


def session() -> Session:
    return Session.new(title="test", persona="p", model="fake", session_id="s", created_at=NOW)


def test_receipts_across_checkpoints_and_rewrite_match_fresh_replay() -> None:
    current = session()
    current.use_committed_history()
    history = SessionModelHistory.from_session(current)
    source = current.committed_event_generation
    rows = [
        event("user_input_received", "a", content="first"),
        event("user_input_received", "b", content="supplement"),
        event("model_transcript_item", "rollout", content="internal"),
        replace(
            event("assistant_message", "share", content="share"), meta={"deferred_delivery": True}
        ),
        event("input_applied", "applied", message_ids=["b", "a"], delivery_event_ids=["share"]),
        event("turn_rewrite", "undo", inactive_event_uuids=["a", "share"]),
        event("user_input_received", "pending", content="later"),
    ]
    for row in rows:
        current.append(row)
        history.note_active_events(current)
        fresh = Session.from_events(current.events)
        assert current.active_events == fresh.active_events
        assert history.active_event_uuids == model_relevant_event_uuids(fresh)
        assert [m.to_dict() for m in current.business_llm_messages] == [
            m.to_dict() for m in fresh.business_llm_messages
        ]
    assert "b" in history.active_event_uuids
    assert "share" not in history.active_event_uuids and "a" not in history.active_event_uuids
    assert "pending" not in history.active_event_uuids
    assert current.committed_event_generation is not source
    snapshot = current.active_events
    snapshot.clear()
    assert current.active_events


def test_mutable_source_alias_and_in_place_list_replacement() -> None:
    current = session()
    receipt = event("user_input_received", "a", content="a")
    checkpoint = event("input_applied", "take", message_ids=["a"])
    current.use_committed_history()
    current.append(receipt)
    current.append(checkpoint)
    assert current.model_event_uuids() == ("s", "a")
    checkpoint.payload["message_ids"].clear()
    receipt.meta["deferred_delivery"] = True
    assert current.model_event_uuids() == ("s", "a")
    current.events[1:3] = [event("user_message", "b", content="b"), event("run_started", "other")]
    assert current.committed_event_generation is None
    assert current.model_event_uuids() == ("s", "b")
    current.events = [current.events[0], receipt]
    assert current.model_event_uuids() == ("s",)
    current.events = [current.events[0], event("user_message", "c", content="mutable")]
    current.events[1].payload["content"] = "changed"
    assert current.business_llm_messages[-1].content == "changed"


def test_bad_checkpoint_repeats_same_failure_until_rewritten() -> None:
    current = session()
    current.use_committed_history()
    current.append(event("user_input_received", "u", content="human"))
    current.append(event("input_applied", "bad", message_ids=["u", "missing"]))
    for _ in range(2):
        with pytest.raises(SessionCorruptError, match="no active unconsumed receipt"):
            current.model_event_uuids()
    current.append(event("turn_rewrite", "fix", inactive_event_uuids=["bad"]))
    current.append(event("input_applied", "good", message_ids=["u"]))
    assert current.model_event_uuids() == ("s", "u")


def test_stable_and_legacy_tool_presence_match_model_pairing_after_each_append() -> None:
    current = session()
    current.use_committed_history()
    rows = [
        event("tool_call_request", "a", event_tool_call_id="stable-a", tool_call_id="same"),
        event("tool_call_result", "answer", event_tool_call_id="stable-a", tool_call_id="same"),
        event("tool_call_request", "b", event_tool_call_id="stable-b", tool_call_id="same"),
        event("tool_call_result", "alias", event_tool_call_id="future", tool_call_id="same"),
        event("tool_call_request", "c", event_tool_call_id="future", tool_call_id="same"),
        event("tool_call_result", "c-answer", event_tool_call_id="future", tool_call_id="same"),
        event("tool_call_result", "b-answer", tool_call_id="same"),
        event("turn_rewrite", "e", inactive_event_uuids=["answer"]),
        event("tool_call_result", "restored", event_tool_call_id="stable-a", tool_call_id="same"),
        event("tool_call_result", "finally-b", event_tool_call_id="stable-b", tool_call_id="same"),
    ]
    got = []
    for row in rows:
        current.append(row)
        result = current.has_unresolved_tool_transactions()
        assert result == Session.from_events(current.events).has_unresolved_tool_transactions()
        got.append(result)
    assert got == [True, False, True, False, True, True, False, True, True, False]


@pytest.mark.parametrize("size", [10, 1000, 10_000])
def test_committed_cost_and_raw_scope_with_irrelevant_prefix(
    size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = session()
    for i in range(size):
        current.append(event("run_started", str(i)))
    current.use_committed_history()
    assert current.model_event_uuids() == ("s",)
    assert not current.has_unresolved_tool_transactions()
    reads = 0

    def iteration(rows: HistorySequence[Event]) -> Iterator[Event]:
        nonlocal reads
        for row in list.__iter__(rows):
            reads += 1
            yield row

    def item(rows: HistorySequence[Event], pos: int | slice) -> Event | list[Event]:
        nonlocal reads
        reads += 1 if isinstance(pos, int) else len(range(*pos.indices(len(rows))))
        return list.__getitem__(rows, pos)

    monkeypatch.setattr(HistorySequence, "__iter__", iteration)
    monkeypatch.setattr(HistorySequence, "__getitem__", item)
    start = len(current.events)
    r = event("user_input_received", "r", content="target")
    c = event("input_applied", "c", message_ids=["r"])
    current.append(r)
    current.append(c)
    assert current.model_event_uuids() == ("s", "r")
    assert not current.has_unresolved_tool_transactions()
    assert reads <= 6
    reads = 0
    assert current.model_event_uuids() == ("s", "r")
    assert not current.has_unresolved_tool_transactions()
    assert reads == 0
    assert current.events_in_range(start, start + 2, frozenset({"input_applied"})) == [
        (start + 1, c)
    ]
    assert current.last_receipt_or_share("user_input_received", "r", start, start + 2) == (start, r)
    assert reads <= 6
    share1 = replace(
        event("assistant_message", "same", content="one"), meta={"deferred_delivery": True}
    )
    share2 = replace(share1, payload={"content": "two"})
    current.append(share1)
    current.append(share2)
    assert current.last_receipt_or_share("assistant_message", "same", start, start + 4) == (
        start + 3,
        share2,
    )
    assert current.last_receipt_or_share("assistant_message", "same", start, start + 3) == (
        start + 2,
        share1,
    )


def test_targeted_sources_and_configuration_preserve_order_after_rewrite() -> None:
    current = session()
    current.use_committed_history()
    current.append(event("user_message", "duplicate", content="first"))
    current.append(event("persona_change", "persona1", to="one", to_id="one-id"))
    current.append(event("user_input_received", "duplicate", content="last"))
    current.append(event("persona_change", "legacy", to="two"))
    assert current.active_inputs_for({"duplicate"})[0].payload["content"] == "last"
    assert current.current_persona_id is None and current.current_persona_name == "two"
    current.append(event("turn_rewrite", "edit", inactive_event_uuids=["legacy"]))
    assert current.current_persona_name == "one" and current.current_persona_id == "one-id"
    current.append(event("run_started", "extra"))
    assert current.active_inputs_for({"missing"}) == []


def test_resident_admission_and_concurrent_durable_append_share_the_session_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.sessions.mutations import append_to_session
    from agent.sessions.store import JsonlSessionStore

    current = session()
    store = JsonlSessionStore(tmp_path)
    store.create(current)
    started, release, writer_started = Latch(), Latch(), Latch()
    original = Session._committed_event
    item = event("user_message", "concurrent", content="saved")

    def pause(e: Event) -> Event:
        if e.type == "session_meta":
            started.set()
            assert release.wait(5)
        return original(e)

    def persist() -> None:
        writer_started.set()
        append_to_session(store, current, item)

    monkeypatch.setattr(Session, "_committed_event", staticmethod(pause))
    with ThreadPoolExecutor(2) as pool:
        owner = pool.submit(current.use_committed_history)
        assert started.wait(5)
        writer = pool.submit(persist)
        assert writer_started.wait(5)
        release.set()
        owner.result(5)
        writer.result(5)
    assert current.active_events == store.load("s").active_events
    assert current.model_event_uuids() == ("s", "concurrent")
