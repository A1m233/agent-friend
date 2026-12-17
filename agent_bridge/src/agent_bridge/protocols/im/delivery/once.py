"""Shared at-most-once send sequence; callers retain their own durable ledgers."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ..provider import OutboundSendResult


@dataclass(frozen=True)
class DeliveryAttempt:
    claim: Callable[[], bool]
    settle: Callable[[OutboundSendResult], None]
    # Opt in only for idempotent writes against the same claimed attempt.
    retry_settlement: bool = False

    def record(self, result: OutboundSendResult) -> None:
        try:
            self.settle(result)
        except (OSError, sqlite3.Error):
            if not self.retry_settlement:
                raise
            # A failure can occur either side of COMMIT. Never re-enter send().
            self.settle(result)


def deliver_once(
    attempts: Sequence[DeliveryAttempt], send: Callable[[], OutboundSendResult | None]
) -> bool:
    """Claim every participating record before one (possibly batched) send.

    An indivisible body may never be sent for a subset of its participants.
    Callers sharing one database should claim and settle the group atomically
    as a single attempt. A failed settlement cannot replay an external effect.
    """
    started = [attempt for attempt in attempts if attempt.claim()]
    if not started:
        return False
    claimed = len(started) == len(attempts)
    if claimed:
        try:
            result = send() or OutboundSendResult("unknown", error_kind="missing_receipt")
        except Exception:
            result = OutboundSendResult("unknown", error_kind="send_exception")
    else:
        result = OutboundSendResult("failed", error_kind="batch_not_claimed")
    failure = None
    for attempt in started:
        try:
            attempt.record(result)
        except Exception as exc:
            if failure is None:
                failure = exc
    if failure is not None:
        raise failure
    return claimed
