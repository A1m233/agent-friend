"""Session lifecycle operations for hosts with or without an extraction worker."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from .store import SqliteMemoryStore


class MemorySourceOperations:
    def __init__(
        self, store: SqliteMemoryStore, *, request_backfill: Callable[[], None] | None = None
    ) -> None:
        self._store = store
        self._request_source_backfill = request_backfill

    def close(self) -> None:
        self._store.close()

    def prepare_source_rewrite(
        self,
        session_id: str,
        operation_id: str,
        event_uuids: set[str],
        *,
        source_order: Sequence[str] = (),
        creation_identity: str | None = None,
    ) -> None:
        self._store.sources.prepare(
            session_id,
            operation_id,
            "rewrite",
            event_uuids=event_uuids,
            source_order=source_order,
            creation_identity=creation_identity,
        )

    def finish_source_rewrite(self, session_id: str, operation_id: str) -> None:
        self._store.sources.resolve(session_id, operation_id, "rewrite", commit=True)
        if self._request_source_backfill is not None:
            self._request_source_backfill()

    def abort_source_rewrite(self, session_id: str, operation_id: str) -> None:
        self._store.sources.resolve(session_id, operation_id, "rewrite", commit=False)
        if self._request_source_backfill is not None:
            self._request_source_backfill()

    def prepare_session_delete(
        self, session_id: str, operation_id: str, creation_identity: str
    ) -> None:
        if not creation_identity:
            raise ValueError("missing session creation identity")
        self._store.sources.prepare(
            session_id, operation_id, "delete", creation_identity=creation_identity
        )

    def finish_session_delete(self, session_id: str, operation_id: str) -> None:
        self._store.sources.resolve(session_id, operation_id, "delete", commit=True)

    def abort_session_delete(self, session_id: str, operation_id: str) -> None:
        self._store.sources.resolve(session_id, operation_id, "delete", commit=False)

    def pending_source_operations(self, session_id: str) -> list[tuple[str, str]]:
        return [(kind, op) for _, kind, op in self._store.sources.pending(session_id)]

    def all_pending_source_operations(self) -> list[tuple[str, str, str]]:
        return self._store.sources.pending()


def existing_memory_sources(db_path: Path) -> MemorySourceOperations | None:
    """Open the supplied database in SQLite read-write, existing-only mode."""
    try:
        db_path.stat()
    except FileNotFoundError:
        return None
    return MemorySourceOperations(SqliteMemoryStore(db_path, existing_only=True))
