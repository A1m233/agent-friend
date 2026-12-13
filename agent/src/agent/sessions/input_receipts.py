"""Verify the source journal behind a positive input lookup."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from .errors import SessionError, SessionPersistError
from .events import Event
from .reading import InputRead, session_reader
from .store_types import SourceVersion

if TYPE_CHECKING:
    from .store import SessionStore


class InputAlreadyReceivedError(SessionError):
    """Another admission already wrote this input; the new run must not adopt it."""

    reason_code = "input_already_received"


def confirm_journal_version(store: SessionStore, session_id: str, version: SourceVersion) -> None:
    confirm = getattr(store, "confirm_journal_version", None)
    if not callable(confirm):
        raise SessionPersistError("无法确认会话写入已同步")
    confirm(session_id, version)


def confirmed_input_event(
    store: SessionStore, session_id: str, lookup: Callable[[InputRead], Event | None]
) -> Event | None:
    with session_reader(store).input_snapshot(session_id) as read:
        event = lookup(read)
        version = read.source_version
    if event is not None and event.type == "user_input_received":
        confirm_journal_version(store, session_id, version)
    return event
