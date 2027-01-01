"""Active conversation lineage projection for automatic memory recall."""

from __future__ import annotations

from memory.search.execution import CancelCheck, check_cancel

from ..sessions import SessionError, SessionStore
from ..sessions.reading import SessionReader, session_reader


class SessionStoreSourceOrderProvider:
    """Expose only ordered active user/assistant event UUIDs to ``memory``."""

    def __init__(self, store: SessionStore, *, prepare_during_recovery: bool = True) -> None:
        self._store = store
        # An explicit history tool may also exist in runtimes without memory.
        # Only automatic recall needs to share the first execution/history pass.
        reader = getattr(store, "reader", None)
        if prepare_during_recovery and isinstance(reader, SessionReader):
            reader.prepare_automatic_recall = True

    def active_conversation_event_uuids(
        self,
        session_id: str,
    ) -> tuple[str, ...] | None:
        return self.active_conversation_event_uuids_cancellable(session_id)

    def active_conversation_event_uuids_cancellable(
        self, session_id: str, *, cancel_check: CancelCheck | None = None
    ) -> tuple[str, ...] | None:
        check_cancel(cancel_check)
        try:
            return session_reader(self._store).recall_ids(session_id, cancel_check=cancel_check)
        except SessionError:
            check_cancel(cancel_check)
            return None
