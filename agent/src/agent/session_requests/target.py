"""Conditional desktop input. Keep the destination out of model-visible content."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .errors import InputTargetChanged

if TYPE_CHECKING:
    from ..sessions.events import Event
    from ..sessions.reading import InputRead


@dataclass(frozen=True)
class DesktopInputTarget:
    created_at: datetime | None
    request: dict[str, Any]
    apply_model_config: bool = False


def require_creation(read: InputRead, session_id: str, expected: datetime) -> Event:
    # session_meta's UUID is the session ID. Read it from the same pinned view as the receipt.
    head = read.event(session_id, active=False)
    if head is None or head.type != "session_meta" or head.ts != expected:
        raise InputTargetChanged()
    return head
