"""Confirm one terminal without replaying the execution that produced it."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from .models import RunOutcome, RunRequest, RunTerminal, TurnStatus

if TYPE_CHECKING:
    from ..conversation import Conversation

logger = logging.getLogger(__name__)


def persist_run_terminal(
    conv: Conversation,
    request: RunRequest,
    terminal: RunTerminal,
    started_at: datetime | None,
) -> RunTerminal:
    status: Literal["completed", "failed", "interrupted"] = (
        "completed"
        if terminal.outcome is RunOutcome.COMPLETED
        else "failed"
        if terminal.outcome is RunOutcome.FAILED
        else "interrupted"
    )
    try:
        written = conv.append_run_terminal_event(
            run_id=request.run_id,
            status=status,
            reason_code=terminal.reason_code,
            owner_runtime_instance_id=request.runtime_instance_id,
            started_at=started_at,
            finished_at=terminal.finished_at,
        )
        if written is False:
            raise RuntimeError("terminal already present, verifying the original record")
        return terminal
    except Exception as error:
        # Reading the last visible bytes alone is insufficient after a failed fsync.
        try:
            record = conv.confirmed_terminal(request.run_id, request.runtime_instance_id)
        except Exception as lookup_error:
            error.add_note(f"Terminal lookup failed ({type(lookup_error).__name__}).")
            record = None
        if record is None:
            raise
        payload = record.payload
        previous = {
            "completed": (RunOutcome.COMPLETED, TurnStatus.COMPLETED),
            "interrupted": (RunOutcome.CANCELLED, TurnStatus.INTERRUPTED),
            "failed": (RunOutcome.FAILED, TurnStatus.FAILED),
        }.get(str(payload.get("status")))
        if previous is None:
            raise
        outcome, turn_status = previous
        logger.info("verified original run terminal after lost confirmation: %s", request.run_id)
        return replace(
            terminal,
            outcome=outcome,
            turn_status=turn_status,
            reason_code=payload.get("reason_code", ""),
            finished_at=(
                datetime.fromisoformat(payload["finished_at"])
                if payload.get("finished_at")
                else record.ts
            ),
            error=terminal.error if outcome is terminal.outcome else None,
        )
