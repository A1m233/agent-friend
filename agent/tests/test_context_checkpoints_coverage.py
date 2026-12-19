"""A shortened transcript does not grant memory a contiguous full-prefix cutoff."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from agent.context.checkpoints import (
    bind_business_boundary,
    checkpoint_prefix_digest,
    compaction_payload,
    resolve_prior_summary,
    summary_message,
    with_summary_coverage,
)
from agent.context.errors import ContextCompactionUnavailableError
from agent.context.protocol import CompactionRecord, PriorSummary
from agent.context.task_anchor import (
    TASK_ANCHOR_VERSION,
    anchor_content_digest,
    message_user_source_digest,
    task_anchor_message,
)
from agent.memory_feed import project_post_turn_observation
from agent.messages import Message
from agent.sessions import Event, Session

from agent import memory_feed
from memory import Utterance


def _turns() -> tuple[Session, list[Message]]:
    session = Session.new(title="synthetic", persona="default", model="m", session_id="s")
    history: list[Message] = []
    for label in "ABCDE":
        user = Message(role="user", content=f"ask {label}", uuid=f"u{label}")
        reply = Message(role="assistant", content=f"done {label}", uuid=f"a{label}")
        history.extend((user, reply))
        for item in (user, reply):
            session.append(
                Event(
                    type="user_message" if item.role == "user" else "assistant_message",
                    uuid=item.uuid,
                    ts=datetime.now(UTC),
                    payload={"content": item.content},
                )
            )
    return session, history


def _record(history: list[Message], cut: int, label: str) -> CompactionRecord:
    return CompactionRecord(
        summary=f"summary {label}",
        activity_id=f"cp-{label}",
        scope="model",
        checkpoint_version=3,
        summary_message_uuid=f"summary-{label}",
        summary_source_from_uuid=history[0].uuid,
        covered_through_uuid=history[cut - 1].uuid,
        retained_from_uuid=history[cut].uuid,
        model_prefix_sha256=checkpoint_prefix_digest(item.uuid for item in history[:cut]),
    )


def _save(session: Session, record: CompactionRecord, history: list[Message]) -> Message:
    bound = bind_business_boundary(record, history, session.active_events)
    checkpoint = Event(
        type="compaction",
        uuid=bound.activity_id,
        ts=datetime.now(UTC),
        payload=compaction_payload(bound),
    )
    session.append(Event.from_jsonl(checkpoint.to_jsonl()))
    return summary_message(bound.summary, bound.summary_message_uuid, bound.activity_id)


def _prior(session: Session, history: list[Message]) -> PriorSummary:
    resolved = session.model_summary(history)
    assert resolved.prior_summary is not None, resolved.invalid_reason
    return resolved.prior_summary


@pytest.mark.parametrize("parent_materialized", [True, False])
def test_omission_is_inherited_but_later_sources_are_not_memory_coverage(
    parent_materialized: bool,
) -> None:
    session, history = _turns()
    first = _save(session, _record(history, 2, "A"), history)
    assert "coverage" not in session.events[-1].payload
    folded = [first, *history[2:]]
    raw = folded if parent_materialized else history
    prior = _prior(session, raw)
    assert prior.materialized == parent_materialized
    # A was summarized before. Skip B, summarize A's summary and C, retain D+E.
    candidate = with_summary_coverage(
        _record(folded, 5, "AC"),
        folded[:5],
        (("uB", "aB"),),
        prior,
        [first, *folded[3:5]],
    )
    assert candidate.checkpoint_version == 5
    second = _save(session, candidate, raw)
    assert session.model_summary(raw).status == "valid"
    next_window = [second, *history[6:]]
    current = _prior(session, next_window)
    assert current.materialized and current.business_covered_through_uuid == "aA"
    assert current.coverage is not None
    assert current.coverage.parent_checkpoint_id == "cp-A"
    assert current.coverage.summary_source_uuids == ("summary-A", "uC", "aC")
    assert current.coverage.omitted_turns == (("uB", "aB"),)
    assert current.coverage.replaced_uuids == tuple(item.uuid for item in raw[:-4])

    # A normal later compaction of D inherits the gap, without copying it.
    ordinary = with_summary_coverage(
        _record(next_window, 3, "ACD"), next_window[:3], (), current, next_window[:3]
    )
    assert ordinary.checkpoint_version == 5
    third = _save(session, ordinary, next_window)
    final = [third, *history[8:]]
    for _ in range(10):
        recovered = [Event.from_jsonl(event.to_jsonl()) for event in session.events]
        proof = resolve_prior_summary(recovered, final, scope="model")
        assert proof.status == "materialized"
        assert proof.prior_summary and proof.prior_summary.coverage
        assert proof.prior_summary.coverage.omitted_turns == ()
        assert proof.prior_summary.coverage.parent_checkpoint_id == "cp-AC"
        recalled = resolve_prior_summary(recovered, history, scope="business")
        assert recalled.prior_summary and recalled.prior_summary.covered_through_uuid == "aA"
    target = next(i for i, item in enumerate(session.events) if item.uuid == "uE")
    observation = project_post_turn_observation(
        session, turn_start_idx=target, persona_id="default"
    )
    context = observation.semantic_update_context
    assert context is not None
    assert context.covered_through_source_ref == "s#aA"
    assert context.source_refs == ("s#uB", "s#aB", "s#uC", "s#aC", "s#uD", "s#aD")
    for removed in ("uA", "uB", "aC", "cp-A", "cp-AC"):
        changed = [ev for ev in session.active_events if ev.uuid != removed]
        assert resolve_prior_summary(changed, final, scope="model").status == "invalid"
        assert resolve_prior_summary(changed, history, scope="business").prior_summary is None


def test_skip_without_an_earlier_summary_does_not_invent_a_memory_boundary() -> None:
    session, history = _turns()
    temporary = Message(role="system", content="host", uuid="tmp", meta={"model_only": True})
    window = [temporary, *history]
    record = with_summary_coverage(
        _record(window, 5, "B"), window[:5], (("uA", "aA"),), None, history[2:4]
    )
    summary = _save(session, record, window)
    window_after = [summary, *history[4:]]
    proof = _prior(session, window_after)
    assert proof.coverage and proof.coverage.summary_source_uuids == ("uB", "aB")
    assert proof.coverage.omitted_turns == (("uA", "aA"),)
    assert proof.business_covered_through_uuid == ""
    assert resolve_prior_summary(session.active_events, history).prior_summary is None
    assert session.model_summary([summary, history[0], *history[4:]]).status == "invalid"


def test_v5_revalidates_the_task_anchor_and_original_user() -> None:
    session, history = _turns()
    user = history[2]
    anchor = task_anchor_message(user)
    record = replace(
        _record(history, 4, "B"),
        checkpoint_version=4,
        task_anchor_version=TASK_ANCHOR_VERSION,
        source_user_event_uuid=user.uuid,
        task_anchor_uuid=anchor.uuid,
        source_user_sha256=message_user_source_digest(user),
        task_anchor_sha256=anchor_content_digest(anchor),
    )
    record = with_summary_coverage(record, history[:4], (("uA", "aA"),), None, history[2:4])
    summary = _save(session, record, history)
    proof = _prior(session, [summary, anchor, *history[4:]])
    assert proof.task_anchor and proof.task_anchor.uuid == anchor.uuid
    assert session.model_summary([summary, *history[4:]]).status == "invalid"
    changed = [
        replace(item, payload={"content": "other"}) if item.uuid == user.uuid else item
        for item in session.active_events
    ]
    assert (
        resolve_prior_summary(changed, history, scope="model").invalid_reason
        == "task_anchor_source_mismatch"
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("replaced_uuids", ["uB", "aB"]),
        ("summary_source_uuids", ["uB", "aA", "aB"]),
        ("summary_source_uuids", ["uB", "uA", "aB"]),
        ("omitted_turns", [["uA", "aB"]]),
        ("omitted_turns", [["uA"]]),
        ("omitted_turns", [[]]),
        ("omitted_turns", []),
        ("source_event_uuids", [["uA"], ["aA"], ["inactive"], ["aB"]]),
        ("source_event_uuids", [["uA"]]),
        ("parent_checkpoint_id", "not-active"),
        ("business_source_sha256", "bad"),
    ],
)
def test_v5_inconsistent_coverage_is_unusable(key: str, value: Any) -> None:
    session, history = _turns()
    record = with_summary_coverage(
        _record(history, 4, "B"), history[:4], (("uA", "aA"),), None, history[2:4]
    )
    summary = _save(session, record, history)
    events = session.active_events
    bad = Event.from_jsonl(events[-1].to_jsonl())
    bad.payload["coverage"][key] = value
    proof = resolve_prior_summary([*events[:-1], bad], [summary, *history[4:]], scope="model")
    assert proof.invalid_reason == "summary_coverage_mismatch"


@pytest.mark.parametrize("omitted", [(("uA",),), (("uB", "aB"),), (("aA",),)])
def test_rejects_a_partial_or_non_leading_turn(omitted: tuple[tuple[str, ...], ...]) -> None:
    _, history = _turns()
    with pytest.raises(ContextCompactionUnavailableError):
        with_summary_coverage(_record(history, 6, "C"), history[:6], omitted, None, history[4:6])


def test_omitted_receipt_must_still_have_proof_of_application_before_checkpoint() -> None:
    session, history = _turns()
    session.events[1] = replace(session.events[1], type="user_input_received")
    history[0] = replace(history[0], uuid="model-A", meta={"source_user_event_uuid": "uA"})
    applied = Event(
        type="input_applied",
        uuid="apply",
        ts=datetime.now(UTC),
        payload={"message_ids": ["uA"]},
        meta={"run_id": "run-A"},
    )
    session.events.insert(2, applied)
    record = with_summary_coverage(
        _record(history, 4, "B"), history[:4], (("model-A", "aA"),), None, history[2:4]
    )
    message = _save(session, record, history)
    folded = [message, *history[4:]]
    prior = _prior(session, folded)
    assert prior.materialized and prior.coverage
    assert prior.coverage.source_event_uuids[0] == ("uA",)
    for uid in ("apply", "uA"):
        edited = [event for event in session.active_events if event.uuid != uid]
        assert resolve_prior_summary(edited, folded, scope="model").status == "invalid"
    late = [event for event in session.active_events if event.uuid != "apply"]
    assert resolve_prior_summary([*late, applied], folded, scope="model").status == "invalid"


def test_business_digest_alone_cannot_close_a_gap_or_downgrade_its_child() -> None:
    session, history = _turns()
    record = with_summary_coverage(
        _record(history, 4, "B"), history[:4], (("uA", "aA"),), None, history[2:4]
    )
    summary = _save(session, record, history)
    folded = [summary, *history[4:]]
    events = session.active_events
    bad = Event.from_jsonl(events[-1].to_jsonl())
    bad.payload["business_covered_through_uuid"] = "aB"
    bad.payload["business_prefix_sha256"] = checkpoint_prefix_digest(
        event.uuid for event in events[:5]
    )
    assert resolve_prior_summary([*events[:-1], bad], history).prior_summary is None
    with pytest.raises(ContextCompactionUnavailableError):
        bind_business_boundary(_record(folded, 3, "C"), folded, events)


def test_normal_recompaction_over_an_unmaterialized_parent_verifies_raw_prefix() -> None:
    session, history = _turns()
    first = _save(session, _record(history, 2, "A"), history)
    folded = [first, *history[2:]]
    second = _save(session, _record(folded, 3, "AB"), history)
    assert session.model_summary(history).status == "valid"
    assert session.model_summary([second, *history[4:]]).status == "materialized"
    changed = [replace(history[0], uuid="replaced"), *history[1:]]
    assert session.model_summary(changed).status == "invalid"


def test_verified_memory_boundary_does_not_require_model_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, history = _turns()
    first = _save(session, _record(history, 2, "A"), history)
    folded = [first, *history[2:]]
    next_record = with_summary_coverage(
        _record(folded, 5, "AC"),
        folded[:5],
        (("uB", "aB"),),
        _prior(session, folded),
        [first, *folded[3:5]],
    )
    _save(session, next_record, folded)

    def fail_replay(_: Session) -> list[Message]:
        raise AssertionError("a business boundary must not project all model messages")

    monkeypatch.setattr(Session, "llm_messages", property(fail_replay))
    resolved = session.business_summary()
    assert resolved.prior_summary and resolved.prior_summary.covered_through_uuid == "aA"
    observation = project_post_turn_observation(session, turn_start_idx=9, persona_id="default")
    assert observation.semantic_update_context
    assert observation.semantic_update_context.covered_through_source_ref == "s#aA"


@pytest.mark.parametrize("version", [1, 2])
def test_migrated_legacy_summary_requires_a_unique_marker_and_original_tail(version: int) -> None:
    session, history = _turns()
    record = replace(_record(history, 2, "A"), checkpoint_version=version, scope="business")
    payload = compaction_payload(record)
    payload.pop("summary_message_uuid")
    session.append(
        Event(type="compaction", uuid=record.activity_id, ts=datetime.now(UTC), payload=payload)
    )
    assert _prior(session, history).materialized is False
    item = summary_message(record.summary, "migrated", record.activity_id)
    tail = history[2:]
    restored = _prior(session, [item, *tail])
    assert restored.materialized and restored.summary_message_uuid == "migrated"
    assert resolve_prior_summary(session.active_events, [item, *tail]).status == "invalid"
    for invalid in (
        [replace(item, meta={}), *tail],
        [replace(item, content="changed"), *tail],
        [replace(item, role="user"), *tail],
        [item, replace(item, uuid="duplicate"), *tail],
        [item, *history],
        [item, *tail[1:]],
    ):
        assert session.model_summary(invalid).status == "invalid"


def test_frozen_cutoff_projects_only_the_new_turn_on_warm_append(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, history = _turns()
    record = with_summary_coverage(
        _record(history, 4, "B"), history[:4], (("uA", "aA"),), None, history[2:4]
    )
    _save(session, record, history)
    session.use_committed_history()
    for i in range(1001):
        start = len(session.events)
        session.append(Event("user_message", f"u{i}", datetime.now(UTC), {"content": "hi"}))
        session.append(Event("assistant_message", f"a{i}", datetime.now(UTC), {"content": "ok"}))
    project_post_turn_observation(session, turn_start_idx=start, persona_id="p")
    start = len(session.events)
    session.append(Event("user_message", "target", datetime.now(UTC), {"content": "more"}))
    session.append(Event("assistant_message", "reply", datetime.now(UTC), {"content": "yes"}))
    original = memory_feed._project_utterance
    observed = []

    def count(event: Event, *, session_id: str) -> Utterance | None:
        observed.append(event.uuid)
        return original(event, session_id=session_id)

    monkeypatch.setattr(memory_feed, "_project_utterance", count)
    result = project_post_turn_observation(session, turn_start_idx=start, persona_id="p")
    assert observed == ["target", "reply", "u1000", "a1000"]
    context = result.semantic_update_context
    assert context is not None and context.covered_through_source_ref is None
    assert context.range_omitted_turn_count == 996
    assert context.range_omitted_through_source_ref == "s#a990"
    assert context.candidate_first_source_ref == "s#uA"
    assert context.candidate_last_source_ref == "s#a1000"
    assert len(context.turns) == 10


def test_incremental_memory_matches_cold_with_interjections_and_edits() -> None:
    session, _ = _turns()
    session.use_committed_history()
    now = datetime.now(UTC)

    def compare(index: int, limit: int = 2) -> None:
        actual = project_post_turn_observation(
            session, turn_start_idx=index, persona_id="p", max_context_turns=limit
        )
        reloaded = Session.from_events(list(session.events))
        assert actual == project_post_turn_observation(
            reloaded, turn_start_idx=index, persona_id="p", max_context_turns=limit
        )

    compare(9)
    offset = len(session.events)
    session.append(Event("user_input_received", "extra", now, {"content": "one more"}))
    session.append(Event("assistant_message", "partial", now, {"content": "no", "partial": True}))
    session.append(Event("assistant_message", "extra-answer", now, {"content": "new"}))
    compare(offset)
    session.append(Event("user_message", "next", now, {"content": "ok"}))
    compare(len(session.events) - 1)
    compare(5)
    compare(offset, 4)
    session.append(Event("turn_rewrite", "rw", now, {"inactive_event_uuids": ["uD", "aD"]}))
    compare(offset, 4)
    session.append(Event("user_message", "new", now, {"content": "after edit"}))
    compare(len(session.events) - 1, 4)
