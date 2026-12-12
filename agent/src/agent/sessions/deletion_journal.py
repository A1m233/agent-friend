"""Durable selection, recreation fence and per-owner receipts for session deletion."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import portalocker

from .errors import ArchiveSelectionChangedError, SessionWriterConflictError
from .store_types import SourceVersion


def file_identity(version: SourceVersion) -> str:
    return f"{version[0]}:{version[1]}"


def creation_identity(session_id: str, created_at: str, file_id: str) -> UUID:
    """Opaque equality token shared by creation receipts and frozen deletion targets."""
    return uuid5(
        NAMESPACE_URL, json.dumps(["agent-friend/session", session_id, created_at, file_id])
    )


@dataclass(frozen=True)
class DeleteTarget:
    session_id: str
    created_at: str
    file_id: str
    archived_at: str | None
    phase: str = "selected"
    completed: tuple[str, ...] = ()
    workspace: dict[str, object] | None = None


@dataclass(frozen=True)
class DeleteOperation:
    operation_id: str
    kind: str
    selection: str
    steps: tuple[str, ...]
    targets: tuple[DeleteTarget, ...]


class DeletionJournal:
    def __init__(self, base_dir: Path) -> None:
        self._directory = base_dir / ".deletions"
        self._path = self._directory / "operations.sqlite3"

    def _exists(self) -> bool:
        try:
            self._path.stat()
            return True
        except FileNotFoundError:
            return False

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            yield db

    def _initialize(self) -> None:
        if self._exists():
            return
        with portalocker.Lock(self._directory / "initialize.lock", "a+b", timeout=5):
            if self._exists():
                return
            # Publish a complete schema. A concurrent creator that can see the
            # database must also be able to check its per-session fence.
            with tempfile.TemporaryDirectory(dir=self._directory) as dirname:
                path = Path(dirname) / "operations.sqlite3"
                with closing(sqlite3.connect(path)) as db:
                    db.executescript("""
                        CREATE TABLE operations(
                            id TEXT PRIMARY KEY, kind TEXT NOT NULL, selection TEXT NOT NULL,
                            steps TEXT NOT NULL, legacy INTEGER NOT NULL);
                        CREATE TABLE targets(
                            operation TEXT NOT NULL, position INTEGER NOT NULL, sid TEXT NOT NULL,
                            created TEXT NOT NULL, file_id TEXT NOT NULL, archived TEXT,
                            phase TEXT NOT NULL, completed TEXT NOT NULL, workspace TEXT NOT NULL,
                            PRIMARY KEY(operation, sid));
                        CREATE UNIQUE INDEX active_delete ON targets(sid)
                            WHERE phase IN ('reserved','started','deleted');
                    """)
                path.replace(self._path)

    def blocks_creation(self, session_id: str) -> bool:
        if not self._exists():
            return False
        with self._read() as db:
            return (
                db.execute(
                    "SELECT 1 FROM targets WHERE sid=? AND phase IN ('reserved','started','deleted')",
                    (session_id,),
                ).fetchone()
                is not None
            )

    @contextmanager
    def owner(self, operation_id: str) -> Iterator[None]:
        # This inode stays stable even if two processes receive the same retry.
        path = self._directory / f"{UUID(operation_id)}.lock"
        self._directory.mkdir(exist_ok=True)
        self._initialize()
        lock = portalocker.Lock(path, "a+b", timeout=0)
        try:
            lock.acquire()
        except portalocker.LockException as exc:
            raise SessionWriterConflictError("删除操作正在执行，请稍后重试") from exc
        try:
            yield
        finally:
            lock.release()

    def lookup(self, operation_id: str) -> DeleteOperation | None:
        if not self._exists():
            return None
        with self._read() as db:
            db.execute("BEGIN")
            operation = db.execute(
                "SELECT kind, selection, steps FROM operations WHERE id=?", (operation_id,)
            ).fetchone()
            if operation is None:
                return None
            rows = db.execute(
                "SELECT sid, created, file_id, archived, phase, completed, workspace "
                "FROM targets WHERE operation=? ORDER BY position",
                (operation_id,),
            )
            targets = tuple(
                DeleteTarget(
                    sid,
                    created,
                    file_id,
                    archived,
                    phase,
                    tuple(json.loads(completed)),
                    json.loads(workspace),
                )
                for sid, created, file_id, archived, phase, completed, workspace in rows
            )
            return DeleteOperation(
                operation_id, operation[0], operation[1], tuple(json.loads(operation[2])), targets
            )

    def unfinished(self) -> list[str]:
        if not self._exists():
            return []
        with self._read() as db:
            return [
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT operation FROM targets WHERE phase IN ('reserved','started','deleted')"
                )
            ]

    def pending(self, kind: str, selection: str) -> list[DeleteOperation]:
        if not self._exists():
            return []
        with self._read() as db:
            ids = db.execute(
                "SELECT id FROM operations WHERE kind=? AND selection=? AND legacy=0 AND "
                "EXISTS(SELECT 1 FROM targets WHERE operation=id AND "
                "phase IN ('selected','reserved','started','deleted')) ORDER BY rowid",
                (kind, selection),
            ).fetchall()
        matches = [self.lookup(row[0]) for row in ids]
        return [
            op
            for op in matches
            if op is not None
            and any(t.phase in {"selected", "reserved", "started", "deleted"} for t in op.targets)
        ]

    def pending_legacy(self, kind: str, selection: str) -> str | None:
        if not self._exists():
            return None
        with self._read() as db:
            row = db.execute(
                "SELECT id FROM operations WHERE legacy=1 AND kind=? AND selection=? "
                "AND EXISTS(SELECT 1 FROM targets WHERE operation=id AND phase!='selected') "
                "AND EXISTS(SELECT 1 FROM targets WHERE operation=id AND phase IN "
                "('reserved','started','selected','deleted')) "
                "ORDER BY rowid LIMIT 1",
                (kind, selection),
            ).fetchone()
            return row[0] if row else None

    def save(self, operation: DeleteOperation, *, legacy: bool) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "INSERT INTO operations VALUES(?,?,?,?,?)",
                (
                    operation.operation_id,
                    operation.kind,
                    operation.selection,
                    json.dumps(operation.steps),
                    legacy,
                ),
            )
            db.executemany(
                "INSERT INTO targets VALUES(?,?,?,?,?,?,'selected','[]','null')",
                (
                    (
                        operation.operation_id,
                        index,
                        t.session_id,
                        t.created_at,
                        t.file_id,
                        t.archived_at,
                    )
                    for index, t in enumerate(operation.targets)
                ),
            )

    def set_phase(self, operation_id: str, sid: str, phase: str) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            try:
                db.execute(
                    "UPDATE targets SET phase=? WHERE operation=? AND sid=?",
                    (phase, operation_id, sid),
                )
            except sqlite3.IntegrityError as exc:
                raise ArchiveSelectionChangedError("会话有尚未完成的删除操作") from exc

    def record_steps(self, operation_id: str, sid: str, steps: list[str]) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "UPDATE targets SET completed=? WHERE operation=? AND sid=?",
                (json.dumps(steps), operation_id, sid),
            )

    def reject_selection(self, operation_id: str) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "UPDATE targets SET phase='rejected' WHERE operation=? AND phase IN ('selected','reserved')",
                (operation_id,),
            )

    def reserve_selection(self, operation_id: str) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            try:
                db.execute(
                    "UPDATE targets SET phase='reserved' WHERE operation=? AND phase='selected'",
                    (operation_id,),
                )
            except sqlite3.IntegrityError as exc:
                raise SessionWriterConflictError("会话有尚未完成的删除操作") from exc

    def release_reservations(self, operation_id: str) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "UPDATE targets SET phase='selected' WHERE operation=? AND phase='reserved'",
                (operation_id,),
            )

    def finish(self, operation_id: str, sid: str, workspace: dict[str, object]) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "UPDATE targets SET phase='done', workspace=? WHERE operation=? AND sid=?",
                (json.dumps(workspace), operation_id, sid),
            )
