"""Checkpoint identity domains, integrity, and conservative legacy recovery."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Any

import pytest
from agent.context.checkpoints import (
    bind_business_boundary,
    checkpoint_prefix_digest,
    resolve_prior_summary,
    summary_message,
)
from agent.context.protocol import CompactionRecord
from agent.messages import Message
from agent.sessions import Event


def _event(kind: str, uuid: str, payload: dict[str, Any] | None = None) -> Event:
    return Event(type=kind, uuid=uuid, ts=datetime.now(UTC), payload=payload or {})  # type: ignore[arg-type]


def _fixture() -> tuple[list[Event], list[Message], CompactionRecord]:
    events = [_event("user_message", "u1"), _event("assistant_message", "a1")]
    history = [
        Message(role="user", content="first", uuid="u1"),
        Message(role="assistant", content="answer", uuid="a1"),
        Message(role="system", content="interrupted", uuid="model-aborted"),
        Message(role="user", content="expired", uuid="model-scope-expired"),
        Message(role="user", content="next", uuid="model-user"),
    ]
    record = CompactionRecord(
        summary="facts",
        checkpoint_version=3,
        scope="model",
        covered_through_uuid="model-aborted",
        summary_source_from_uuid="u1",
        retained_from_uuid="model-scope-expired",
        summary_message_uuid="summary-item",
        model_prefix_sha256=checkpoint_prefix_digest(message.uuid for message in history[:3]),
        activity_id="checkpoint",
    )
    return events, history, record


def test_model_checkpoint_does_not_use_business_projection_or_leak_its_ids() -> None:
    events, history, record = _fixture()
    events.append(_event("compaction", record.activity_id, asdict(record)))
    resolution = resolve_prior_summary(events, history, scope="model")
    assert resolution.status == "valid"
    assert resolution.prior_summary is not None
    assert resolution.prior_summary.materialized is False
    assert resolve_prior_summary(events, history[:2], scope="model").prior_summary is None
    assert resolve_prior_summary(events, history, scope="business").prior_summary is None


def test_business_anchor_is_separate_and_invalidated_by_prefix_edit() -> None:
    events, history, record = _fixture()
    record = bind_business_boundary(record, history, events)
    assert record.business_covered_through_uuid == "a1"
    checkpoint = _event("compaction", record.activity_id, asdict(record))
    resolution = resolve_prior_summary([*events, checkpoint], history[:2], scope="business")
    assert resolution.prior_summary is not None
    assert resolution.prior_summary.covered_through_uuid == "a1"
    rewritten = [_event("user_message", "replacement"), events[1], checkpoint]
    assert resolve_prior_summary(rewritten, history, scope="business").prior_summary is None


@pytest.mark.parametrize("prepared", [False, True])
def test_compaction_business_prefix_stops_before_an_interleaved_receipt(prepared: bool) -> None:
    events, history, record = _fixture()
    receipt = _event("user_input_received", "steer", {"content": "later"})
    events.insert(1, receipt)  # a1 completed while the message was already on screen
    applied = _event("input_applied", "apply", {"message_ids": ["steer"]})
    if prepared:
        source = replace(_event("system_trigger", "source"), meta={"deferred_delivery": True})
        receipt = replace(receipt, type="assistant_message", meta={"deferred_delivery": True})
        events[1:2] = [source, receipt]
        applied = _event(
            "delivery_applied", "apply", {"delivery_event_ids": [source.uuid, receipt.uuid]}
        )
        history.append(Message(role="system", content="prepared delivery", uuid=source.uuid))
    history.append(
        Message(role="assistant" if prepared else "user", content="later", uuid=receipt.uuid)
    )
    assert bind_business_boundary(record, history, events).business_covered_through_uuid == "u1"
    assert (
        bind_business_boundary(record, history, [*events, applied]).business_covered_through_uuid
        == "u1"
    )

    events.append(applied)
    covered = bind_business_boundary(replace(record, covered_through_uuid="steer"), history, events)
    assert covered.business_covered_through_uuid == "a1"
    checkpoint = _event("compaction", covered.activity_id, asdict(covered))
    assert resolve_prior_summary([*events, checkpoint], history).status == "valid"
    assert (
        resolve_prior_summary([*events[:-1], checkpoint, applied], history).invalid_reason
        == "business_prefix_mismatch"
    )


def test_materialized_checkpoint_requires_durable_identity_and_tail() -> None:
    events, history, record = _fixture()
    events.append(_event("compaction", record.activity_id, asdict(record)))
    item = summary_message(record.summary, record.summary_message_uuid, record.activity_id)
    folded = [item, *history[3:]]
    resolution = resolve_prior_summary(events, folded, scope="model")
    assert resolution.status == "materialized"
    assert resolution.prior_summary is not None
    assert resolution.prior_summary.materialized is True
    for invalid in (
        [replace(item, uuid="unmarked"), *history[3:]],
        [replace(item, meta={}), *history[3:]],
        [replace(item, content="changed"), *history[3:]],
        [item, history[-1]],
        [item, *history],
    ):
        assert resolve_prior_summary(events, invalid, scope="model").prior_summary is None


def test_next_compaction_can_cross_steered_receipts_in_a_verified_earlier_summary() -> None:
    events, history, record = _fixture()
    events[0] = replace(events[0], type="user_input_received")
    events.insert(1, _event("input_applied", "apply", {"message_ids": ["u1"]}))
    record = bind_business_boundary(record, history, events)
    assert record.business_covered_through_uuid == "a1"
    events.append(_event("compaction", record.activity_id, asdict(record)))
    events.append(_event("user_message", "more"))
    folded = [
        summary_message(record.summary, record.summary_message_uuid, record.activity_id),
        *history[3:],
        Message(role="user", content="more", uuid="more"),
    ]
    next_record = replace(record, covered_through_uuid="more", business_covered_through_uuid="")
    assert (
        bind_business_boundary(next_record, folded, events).business_covered_through_uuid == "more"
    )


def test_model_prefix_edit_is_rejected_even_if_all_three_boundaries_remain() -> None:
    events, history, record = _fixture()
    events.append(_event("compaction", record.activity_id, asdict(record)))
    history[1] = replace(history[1], uuid="replacement")
    result = resolve_prior_summary(events, history, scope="model")
    assert result.invalid_reason == "model_prefix_mismatch"


def test_materialized_summary_allows_catalog_retained_by_context_policy() -> None:
    events, history, record = _fixture()
    history[2].meta["synthetic"] = "skill_catalog_state"
    events.append(_event("compaction", record.activity_id, asdict(record)))
    item = summary_message(record.summary, record.summary_message_uuid, record.activity_id)
    assert (
        resolve_prior_summary(events, [item, *history[2:]], scope="model").status == "materialized"
    )


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_model_boundaries_require_actual_history(version: int) -> None:
    events, history, record = _fixture()
    payload = asdict(record)
    payload["checkpoint_version"] = version
    payload.pop("summary_message_uuid")
    events.append(_event("compaction", record.activity_id, payload))
    assert resolve_prior_summary(events, history, scope="model").prior_summary is not None
    assert resolve_prior_summary(events, history[:2]).prior_summary is None
    same_text = summary_message(record.summary, "unmarked", "")
    assert (
        resolve_prior_summary(events, [same_text, *history[3:]], scope="model").prior_summary
        is None
    )


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_business_checkpoints_remain_compatible(version: int) -> None:
    events, history, record = _fixture()
    payload = asdict(replace(record, covered_through_uuid="a1", retained_from_uuid="model-aborted"))
    payload["checkpoint_version"] = version
    events.append(_event("compaction", record.activity_id, payload))
    result = resolve_prior_summary(events, history)
    assert result.prior_summary is not None
    assert result.prior_summary.covered_through_uuid == "a1"


def test_empty_retained_tail_allows_later_accepted_messages_without_losing_identity() -> None:
    events, history, record = _fixture()
    source = history[:3]
    record = replace(record, retained_from_uuid="")
    events.append(_event("compaction", record.activity_id, asdict(record)))
    appended = [*source, Message(role="user", content="later", uuid="later-user")]
    resolution = resolve_prior_summary(events, appended, scope="model")
    assert resolution.status == "valid"
    assert resolution.prior_summary is not None
    assert resolution.prior_summary.covered_through_uuid == source[-1].uuid
    # An empty original tail never permits an altered covered source.
    rewritten = [source[0], replace(source[1], uuid="changed"), *appended[2:]]
    assert (
        resolve_prior_summary(events, rewritten, scope="model").invalid_reason
        == "model_prefix_mismatch"
    )
