"""Scheduled Task driver for the shared schedule coordinator."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import ClassVar

from .models import (
    ScheduledOccurrenceClaim,
    ScheduledOccurrenceOutcome,
    ScheduledOccurrenceState,
    ScheduledTaskError,
)
from .store import ScheduledTaskStore

OccurrenceHandler = Callable[[tuple[ScheduledOccurrenceClaim, ...]], None]
logger = logging.getLogger(__name__)


class ScheduledTaskDriver:
    name: ClassVar[str] = "scheduled_task"

    def __init__(
        self,
        store: ScheduledTaskStore,
        handler: OccurrenceHandler,
        *,
        max_lateness: timedelta = timedelta(days=7),
        capacity: Callable[[], int] = lambda: 20,
        accepting: Callable[[], bool] = lambda: True,
    ) -> None:
        self._store = store
        self._handler = handler
        self._max_lateness = max_lateness
        self._capacity = capacity
        self._accepting = accepting
        self._retry_at: datetime | None = None

    def next_wakeup_at(self) -> datetime | None:
        if not self._accepting():
            return None
        wake = self._store.next_wakeup_at()
        if wake is not None and self._retry_at is not None:
            return max(wake, self._retry_at)
        return wake

    def run_due(self, now: datetime) -> int:
        current = _as_utc(now)
        if not self._accepting():
            return 0
        try:
            self._store.create_due_occurrences(current, max_lateness=self._max_lateness)
            limit = min(self._capacity(), 20)
            if limit <= 0 or not self._accepting():
                self._retry_at = current + timedelta(seconds=1)
                return 0
            claimed = self._store.claim_pending(current, limit=limit)
            self._retry_at = None
        except Exception:
            self._retry_at = current + timedelta(seconds=1)
            raise
        dispatched = 0
        for index, item in enumerate(claimed):
            if not self._accepting():
                # If release itself fails the original short lease still expires.
                self._store.release_claims(claimed[index:], current)
                break
            try:
                self._handler((item,))
                dispatched += 1
            except Exception:
                logger.exception("Scheduled dispatch failed occurrence=%s", item.occurrence.id)
                try:
                    self._store.mark_terminal(
                        item.occurrence.id,
                        outcome=ScheduledOccurrenceOutcome.FAILED,
                        reason_code="occurrence_handler_failed",
                        now=current,
                        expected=(ScheduledOccurrenceState.CLAIMED,),
                        claim=item.occurrence,
                    )
                except Exception:
                    logger.exception("Scheduled dispatch already advanced or unconfirmed")
        return dispatched


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ScheduledTaskError("invalid_datetime", "ScheduledTaskDriver now 必须带时区")
    return value.astimezone(UTC)
