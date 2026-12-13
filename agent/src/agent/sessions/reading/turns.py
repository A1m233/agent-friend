"""Task origins and applied inputs shared by indexed reads and recovery."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from ..events import USER_INPUT_EVENT_TYPES, Event, EventType
from ..query import CancelCheck, check_cancel
from ..steering import continuation_source, starts_execution
from .snapshot import SessionRead


class RecoveredEvents:
    """Adapt the validated active projection already owned by recovery."""

    def __init__(self) -> None:
        self._inputs: dict[str, Event] = {}
        self._events: dict[tuple[str, EventType], list[Event]] = {}

    @classmethod
    def for_runs(
        cls,
        active: list[Event],
        run_ids: set[str],
        *,
        include_replies: bool = True,
        cancel_check: CancelCheck = None,
    ) -> dict[str, RecoveredEvents]:
        """One reverse pass. Each attempt can see its source only before its own start."""
        views = {rid: cls() for rid in run_ids}
        interested = {rid: {view} for rid, view in views.items()}
        for event in reversed(active):
            check_cancel(cancel_check)
            if (
                event.type not in USER_INPUT_EVENT_TYPES
                and event.type not in ("run_started", "input_applied")
                and not (include_replies and event.type == "assistant_message")
            ):
                continue
            owner = event.meta.get("run_id")
            if event.type == "run_started":
                owner = event.payload.get("run_id")
            if not isinstance(owner, str) or owner not in interested:
                continue
            targets = interested[owner]
            if event.type == "run_started" and (source := continuation_source(event, owner)):
                interested.setdefault(source, set()).update(targets)
            for view in targets:
                if event.type in USER_INPUT_EVENT_TYPES:
                    view._inputs[event.uuid] = event
                view._events.setdefault((owner, event.type), []).append(event)
        return views

    @classmethod
    def for_run(cls, active: list[Event], run_id: str) -> RecoveredEvents:
        return cls.for_runs(active, {run_id})[run_id]

    def run_events(self, run_id: str, kind: EventType, *, reverse: bool = False) -> Iterator[Event]:
        rows = self._events.get((run_id, kind), [])
        return iter(rows) if reverse else reversed(rows)

    def event(self, uid: str) -> Event | None:
        return self._inputs.get(uid)


def _source(history: SessionRead | RecoveredEvents, run_id: str) -> str | None:
    return continuation_source(next(history.run_events(run_id, "run_started"), None), run_id)


def reply_run_id(read: SessionRead, receipt: Event) -> str:
    """A continuation can adopt a pending receipt from its explicit source."""
    owner = str(receipt.meta.get("run_id") or "")
    checkpoint_id = read.applied_checkpoint_id(receipt.uuid)
    checkpoint = read.event(checkpoint_id) if checkpoint_id else None
    if checkpoint and checkpoint.type == "input_applied":
        applied = checkpoint.meta.get("run_id")
        if isinstance(applied, str) and applied != owner and _source(read, applied) == owner:
            return applied
    return owner


@dataclass(frozen=True)
class TurnInputs:
    """Read within the caller's snapshot. Newest-first supplements allow bounded excerpts."""

    initial: Event | None
    supplements: Iterator[Event]


def turn_inputs(history: SessionRead | RecoveredEvents, run_id: str) -> TurnInputs:
    attempts: dict[str, str | None] = {}
    current: str | None = run_id
    initial = None
    while current and current not in attempts:
        source = _source(history, current)
        attempts[current] = source
        # A new task takes precedence over an unrelated source (e.g. a delivery).
        for kind in USER_INPUT_EVENT_TYPES:
            first = next(history.run_events(current, kind), None)
            if first and starts_execution(first):
                initial = first
                break
        if initial:
            break
        current = source

    def supplements() -> Iterator[Event]:
        seen = {initial.uuid} if initial else set()
        for attempt, parent in attempts.items():
            for checkpoint in history.run_events(attempt, "input_applied", reverse=True):
                for uid in reversed(checkpoint.payload["message_ids"]):
                    if uid in seen:
                        continue
                    receipt = history.event(uid)
                    if (
                        receipt is not None
                        and receipt.type == "user_input_received"
                        and receipt.meta.get("run_id")
                        and receipt.meta["run_id"] in (attempt, parent)
                    ):
                        seen.add(uid)
                        yield receipt

    return TurnInputs(initial, supplements())


def completed_reply(history: SessionRead | RecoveredEvents, run_id: str) -> str:
    """Only the last response to the current input can supply a completion notice."""
    messages = history.run_events(run_id, "assistant_message", reverse=True)
    last = next(messages, None)
    if last is None or last.payload.get("partial") or last.payload.get("phase") == "commentary":
        return ""
    latest = next(history.run_events(run_id, "input_applied", reverse=True), None)
    if latest:
        targets = latest.payload.get("message_ids")
        if not targets or last.meta.get("reply_to_user_message_id") != targets[-1]:
            return ""
    parts = [str(last.payload.get("content", ""))]
    if last.payload.get("phase") == "final_answer":
        for item in messages:
            if (
                item.payload.get("phase") != "final_answer"
                or item.payload.get("partial")
                or item.meta.get("assistant_segment_id") != last.meta.get("assistant_segment_id")
                or item.meta.get("reply_to_user_message_id")
                != last.meta.get("reply_to_user_message_id")
            ):
                break
            parts.append(str(item.payload.get("content", "")))
    return "\n".join(reversed(parts))
