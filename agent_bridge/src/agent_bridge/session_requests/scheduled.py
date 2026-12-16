"""Cross-check one scheduled submission without authorizing another execution."""

from __future__ import annotations

from typing import Any

from agent.runtime import RunSnapshot, RunStatus
from agent.scheduled_tasks import ScheduledOccurrence, ScheduledOccurrenceOutcome


def matching_snapshot(
    occurrence: ScheduledOccurrence,
    receipt: dict[str, Any] | None,
    retained: RunSnapshot | None,
    current: RunSnapshot | None,
) -> RunSnapshot | None:
    if receipt is not None:
        source = receipt["input"].get("source") or {}
        if (
            receipt["session_id"] != occurrence.session_id
            or receipt["user_event_id"] != f"scheduled:{occurrence.id}"
            or source.get("kind", "scheduled_task") != "scheduled_task"
            or source.get("occurrence_id", occurrence.id) != occurrence.id
            or source.get("task_id", occurrence.task_id) != occurrence.task_id
        ):
            raise ValueError("scheduled_request_identity_conflict")
    for snapshot in (retained, current):
        if snapshot is None:
            continue
        if (
            snapshot.run_id != occurrence.run_id
            or snapshot.session_id != occurrence.session_id
            or snapshot.origin != "session_request"
        ):
            raise ValueError("scheduled_run_identity_conflict")
    # A final handle may be visible just before the runtime publishes that
    # version. Never borrow a different execution after eviction or restart.
    if retained is None or current is None:
        return retained or current
    if (
        current.runtime_instance_id != retained.runtime_instance_id
        or current.created_at != retained.created_at
        or (current.status is RunStatus.TERMINAL and current != retained)
    ):
        raise ValueError("scheduled_snapshot_conflict")
    return retained


def confirmed_outcome(
    occurrence: ScheduledOccurrence,
    receipt: dict[str, Any] | None,
    snapshot: RunSnapshot | None,
    journal: tuple[str, str] | None,
) -> tuple[str, str] | None:
    results: set[tuple[str, str]] = set()
    if occurrence.state == "terminal":
        if occurrence.outcome is None:
            raise ValueError("missing_occurrence_outcome")
        results.add((occurrence.outcome.value, occurrence.reason_code))
    if receipt is not None and receipt["status"] == "terminal":
        outcome = ScheduledOccurrenceOutcome(receipt["outcome"])
        results.add((outcome.value, receipt["reason_code"]))
    if snapshot is not None:
        if snapshot.outcome is None:
            raise ValueError("missing_scheduled_outcome")
        status = (
            "interrupted" if snapshot.reason_code == "runtime_stopping" else snapshot.outcome.value
        )
        results.add((status, snapshot.reason_code))
    if len(results) > 1:
        raise ValueError("scheduled_request_outcome_conflict")
    if not results:
        return journal
    outcome_value, reason = results.pop()
    # The journal represents cancellation and other early endings as
    # interrupted. Keep the more specific outcome from the execution.
    status = outcome_value if outcome_value in ("failed", "completed") else "interrupted"
    if journal is not None and journal != (status, reason):
        raise ValueError("scheduled_journal_outcome_conflict")
    return outcome_value, reason
