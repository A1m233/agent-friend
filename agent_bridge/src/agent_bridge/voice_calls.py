"""Identity of the call that currently owns a persistent session's voice channel."""

from __future__ import annotations

from datetime import datetime
from threading import Lock


class VoiceCallOwners:
    """Mutations run under the session turn guard, including conditional deletion.

    The map deliberately lives for only one Bridge instance. A restarted Bridge
    cannot infer the right to continue a call from a historical channel_change.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._owners: dict[str, tuple[datetime, str]] = {}

    def bind(self, session_id: str, created_at: datetime, call_id: str) -> None:
        with self._lock:
            self._owners[session_id] = created_at, call_id

    def matches(self, session_id: str, created_at: datetime, call_id: str) -> bool:
        with self._lock:
            return self._owners.get(session_id) == (created_at, call_id)

    def has_owner(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._owners

    def forget(self, session_id: str) -> None:
        with self._lock:
            self._owners.pop(session_id, None)

    def end(self, session_id: str, created_at: datetime, call_id: str) -> None:
        """Revoke this call even if a running turn prevents the channel write."""
        with self._lock:
            if self._owners.get(session_id) == (created_at, call_id):
                del self._owners[session_id]
