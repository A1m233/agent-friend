"""Session persistence invalidation revisions and publication."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .errors import SessionPersistError
from .management.database import ManagementDatabase

logger = logging.getLogger(__name__)

SessionChangeKind = Literal["created", "content", "metadata", "archived", "unarchived", "deleted"]
SessionChannel = Literal["text", "voice"]


@dataclass(frozen=True)
class SessionMutationContext:
    origin: str | None = None
    channel: SessionChannel | None = None


@dataclass(frozen=True)
class SessionChange:
    session_id: str
    revision: int
    change_kind: SessionChangeKind
    origin: str | None = None
    channel: SessionChannel | None = None


_mutation_context: ContextVar[SessionMutationContext | None] = ContextVar(
    "session_mutation_context", default=None
)


def current_session_mutation_context() -> SessionMutationContext:
    return _mutation_context.get() or SessionMutationContext()


def set_session_mutation_context(
    *, origin: str | None = None, channel: SessionChannel | None = None
) -> Token[SessionMutationContext | None]:
    return _mutation_context.set(SessionMutationContext(origin=origin, channel=channel))


def reset_session_mutation_context(token: Token[SessionMutationContext | None]) -> None:
    _mutation_context.reset(token)


@contextmanager
def session_mutation_context(
    *, origin: str | None = None, channel: SessionChannel | None = None
) -> Iterator[None]:
    token = set_session_mutation_context(origin=origin, channel=channel)
    try:
        yield
    finally:
        reset_session_mutation_context(token)


class SessionRevisionStore:
    """Monotonic per-session revisions including the final deleted generation."""

    def __init__(self, path: Path | str) -> None:
        self._db = ManagementDatabase(Path(path), "revision", self._initialize)

    @property
    def path(self) -> Path:
        return self._db.path

    @property
    def database_path(self) -> Path:
        return self._db.database_path

    @staticmethod
    def _initialize(db: sqlite3.Connection, old: dict[str, object]) -> None:
        db.execute(
            "CREATE TABLE revisions (sid TEXT PRIMARY KEY NOT NULL, "
            "revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>=0), "
            "deleted INTEGER NOT NULL CHECK(deleted IN (0,1))) WITHOUT ROWID"
        )
        for sid, value in old.items():
            if not sid or not isinstance(value, dict):
                raise SessionPersistError("会话 revision 旧记录无效")
            revision, deleted = value.get("revision"), value.get("deleted", False)
            if type(revision) is not int or revision < 0 or type(deleted) is not bool:
                raise SessionPersistError("会话 revision 旧记录无效")
            db.execute("INSERT INTO revisions VALUES(?,?,?)", (sid, revision, int(deleted)))
        if db.execute("SELECT COUNT(*) FROM revisions").fetchone() != (len(old),):
            raise SessionPersistError("迁移会话修订记录数量不符")

    def next_revision(self, session_id: str, *, deleted: bool = False) -> int:
        with self._db.write() as db:
            # BEGIN IMMEDIATE serializes writers. Validate the old value before
            # arithmetic so SQLite cannot coerce a damaged row back to zero.
            revision = self._current(db, session_id) + 1
            db.execute(
                "INSERT OR REPLACE INTO revisions VALUES(?,?,?)",
                (session_id, revision, int(deleted)),
            )
            return revision

    @staticmethod
    def _current(db: sqlite3.Connection, sid: str) -> int:
        row = db.execute("SELECT revision,deleted FROM revisions WHERE sid=?", (sid,)).fetchone()
        if row is None:
            return 0
        revision, deleted = row
        if type(revision) is not int or revision < 0 or deleted not in (0, 1):
            raise SessionPersistError("会话修订记录无效")
        return revision

    def current_revision(self, session_id: str) -> int:
        with self._db.read() as db:
            return self._current(db, session_id) if db is not None else 0

    def current_revisions(self, session_ids: Iterable[str]) -> dict[str, int]:
        """Read exactly the requested keys under one database snapshot."""
        requested = tuple(dict.fromkeys(session_ids))
        if not requested:
            return {}
        with self._db.read() as db:
            if db is None:
                return dict.fromkeys(requested, 0)
            return {sid: self._current(db, sid) for sid in requested}


class SessionChangeBroker:
    """Records a durable revision and best-effort publishes invalidation."""

    def __init__(
        self,
        revision_store: SessionRevisionStore,
        publisher: Callable[[SessionChange], None] | None = None,
    ) -> None:
        self._revision_store = revision_store
        self._publisher = publisher

    def set_publisher(self, publisher: Callable[[SessionChange], None] | None) -> None:
        self._publisher = publisher

    def current_revision(self, session_id: str) -> int:
        return self._revision_store.current_revision(session_id)

    def current_revisions(self, session_ids: Iterable[str]) -> dict[str, int]:
        return self._revision_store.current_revisions(session_ids)

    def record_change(
        self,
        session_id: str,
        *,
        change_kind: SessionChangeKind,
        origin: str | None = None,
        channel: SessionChannel | None = None,
    ) -> SessionChange | None:
        context = current_session_mutation_context()
        try:
            revision = self._revision_store.next_revision(
                session_id, deleted=change_kind == "deleted"
            )
            change = SessionChange(
                session_id=session_id,
                revision=revision,
                change_kind=change_kind,
                origin=origin if origin is not None else context.origin,
                channel=channel if channel is not None else context.channel,
            )
            if self._publisher is not None:
                self._publisher(change)
            return change
        except Exception:
            logger.exception(
                "session change publish failed: session_id=%s kind=%s",
                session_id,
                change_kind,
            )
            return None
