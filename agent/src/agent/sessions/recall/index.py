"""Disposable per-session SQLite projection; the JSONL remains authoritative.

All connections are short-lived and covered by a sidecar lock. This also makes
replacing a corrupt derived database safe without unlinking another reader's DB.
No database/file lock is held during a full source scan.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import monotonic
from types import MappingProxyType

import portalocker
from portalocker.exceptions import AlreadyLocked, LockException

from ..errors import SessionCorruptError, SessionError
from ..events import ROLLOUT_EVENT_TYPES, Event
from ..journal_edges import JournalEdges
from ..query import CancelCheck, check_cancel
from ..query_observation import (
    observe_query_maintenance_deferred,
    observe_query_maintenance_failure,
)
from ..store_types import SessionLoadDiagnostics, SessionReadState, SourceVersion
from . import repair
from .repair import MESSAGES as _MESSAGES
from .snapshot import SessionRecallSnapshot, conversation_event, inactive_uuids

_SCHEMA = 1
_TABLES = ("state", "positions", "inactive", "utterances")
_FLUSH = _MESSAGES | {"turn_rewrite", "run_terminal"}


@dataclass(frozen=True)
class _Positions:
    before: SourceVersion
    after: SourceVersion
    ids: tuple[str | None, ...]


def _is_corrupt(exc: sqlite3.DatabaseError) -> bool:
    return (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in {
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
        sqlite3.SQLITE_SCHEMA,
    }


class InvalidProjection(ValueError):
    """Derived rows cannot be decoded; rebuild without touching the source."""


_DDL = (
    "CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), version TEXT NOT NULL, "
    "count INTEGER NOT NULL, diagnostics TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL)",
    "CREATE TABLE positions (uuid TEXT PRIMARY KEY, position INTEGER NOT NULL)",
    "CREATE TABLE inactive (uuid TEXT PRIMARY KEY)",
    "CREATE TABLE utterances (position INTEGER PRIMARY KEY, uuid TEXT NOT NULL, "
    "kind TEXT NOT NULL, ts TEXT NOT NULL, content TEXT NOT NULL, persona TEXT)",
    "CREATE INDEX utterance_uuid ON utterances(uuid)",
)


class RecallIndex:
    def __init__(
        self,
        base_dir: Path,
        *,
        resolve_source: Callable[[str], Path | None] | None = None,
        business_path: Callable[[str], Path] | None = None,
    ) -> None:
        self.root = base_dir / ".recall"
        self._pending: dict[str, _Positions] = {}
        self._pending_lock = Lock()
        self._resolve_source = resolve_source
        self._business_path = business_path

    def path(self, session_id: str) -> Path:
        return self.root / (sha256(session_id.encode("utf-8")).hexdigest() + ".sqlite3")

    def read_business(
        self, session_id: str, version: SourceVersion, cancel_check: CancelCheck = None
    ) -> tuple[SessionRecallSnapshot, set[str]] | None:
        if self._business_path is None:
            return None
        return repair.read_business(
            self._business_path(session_id), session_id, version, cancel_check
        )

    def _remember(
        self,
        db: sqlite3.Connection,
        sid: str,
        version: SourceVersion,
        edges: JournalEdges | None = None,
        last: bytes | None = None,
    ) -> None:
        if self._resolve_source is not None:
            edges = edges or JournalEdges()
            source = None if last and edges.head_digest else self._resolve_source(sid)
            edges.record(source, version, last)
            repair.save_edges(db, edges)

    def _read_state(
        self, db: sqlite3.Connection, sid: str, version: SourceVersion, cancel_check: CancelCheck
    ) -> sqlite3.Row | None:
        row = self._sync_state(db, sid, version)
        if row is not None or self._resolve_source is None:
            return row
        source = self._resolve_source(sid)
        if source is None:
            return None
        business = self._business_path(sid) if self._business_path else None
        row = repair.catch_up(db, sid, source, business, version, self._apply, cancel_check)
        if row is not None:
            self._ack_positions(sid, version)
        return row

    @contextmanager
    def _locked(
        self,
        path: Path,
        cancel_check: CancelCheck,
        *,
        wait: bool = True,
    ) -> Iterator[None]:
        check_cancel(cancel_check)
        self.root.mkdir(parents=True, exist_ok=True)
        lock = portalocker.Lock(
            path.with_suffix(".lock"),
            "a+b",
            timeout=0,
            flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
        )
        deadline = monotonic() + (10 if wait else 0)
        while True:
            check_cancel(cancel_check)
            try:
                lock.acquire()
                break
            except LockException:
                if monotonic() >= deadline:
                    raise
                # Lock's bounded polling avoids busy spinning and checks cancellation.
                lock.timeout = min(0.05, max(0, deadline - monotonic()))
                lock.check_interval = 0.01
        try:
            check_cancel(cancel_check)
            yield
        finally:
            lock.release()

    @contextmanager
    def _database(self, path: Path, cancel_check: CancelCheck) -> Iterator[sqlite3.Connection]:
        cancelled: list[BaseException] = []

        def progress() -> int:
            try:
                check_cancel(cancel_check)
            except BaseException as exc:
                cancelled.append(exc)
                return 1
            return 0

        with closing(sqlite3.connect(path, timeout=0)) as db:
            db.row_factory = sqlite3.Row
            db.set_progress_handler(progress, 1000)
            try:
                # Explicit transaction also makes the multi-table read one snapshot.
                db.execute("BEGIN")
                with db:
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    tables = {
                        row[0]
                        for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                    }
                    if version != _SCHEMA or not set(_TABLES) <= tables:
                        for name in _TABLES:
                            db.execute(f"DROP TABLE IF EXISTS {name}")
                        for statement in _DDL:
                            db.execute(statement)
                        db.execute(f"PRAGMA user_version={_SCHEMA}")
                    yield db
                    check_cancel(cancel_check)
            except sqlite3.Error:
                if cancelled:
                    raise cancelled[0] from None
                raise

    def _remove_locked(self, path: Path) -> None:
        # Only our derived files, with every connection closed under the sidecar lock.
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)

    def _defer_positions(
        self, session_id: str, before: SourceVersion, after: SourceVersion, events: list[Event]
    ) -> bool:
        """Batch only raw offsets. Do not retain events, messages, tools or rollout bodies."""
        if len(events) > 128 or any(e.type in _FLUSH or len(e.uuid) > 128 for e in events):
            return False
        with self._pending_lock:
            tail = self._pending.get(session_id)
            if tail is None or tail.after != before:
                if tail is None and len(self._pending) >= 8:
                    return False
                tail = _Positions(before, before, ())
            if len(tail.ids) + len(events) > 128:
                return False
            ids = tuple(None if e.type in ROLLOUT_EVENT_TYPES else e.uuid for e in events)
            self._pending[session_id] = _Positions(tail.before, after, tail.ids + ids)
            return True

    def _ack_positions(self, session_id: str, version: SourceVersion) -> None:
        # Another store can have repaired this batch already. Never consume
        # positions of a later local append against that earlier durable row.
        with self._pending_lock:
            tail = self._pending.get(session_id)
            if tail and tail.after == version:
                del self._pending[session_id]

    def _sync_state(
        self,
        db: sqlite3.Connection,
        session_id: str,
        version: SourceVersion,
        *,
        remember: bool = True,
    ) -> sqlite3.Row | None:
        """Return this version only, first applying any contiguous position-only tail."""
        row: sqlite3.Row | None = db.execute(
            "SELECT * FROM state WHERE id=1 "
            "AND EXISTS (SELECT 1 FROM positions WHERE uuid=? AND position=0)",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        if row["version"] == json.dumps(version):
            self._ack_positions(session_id, version)
            return row
        # Complete a contiguous local append batch in this same transaction.
        # Cancellation, eviction, another process or a crash leaves the older
        # version distinguishable and eligible for the normal checked rebuild.
        with self._pending_lock:
            tail = self._pending.get(session_id)
            if not tail or tail.after != version or row["version"] != json.dumps(tail.before):
                return None
            del self._pending[session_id]
        try:
            diagnostics = SessionLoadDiagnostics(**json.loads(row["diagnostics"]))
        except (TypeError, ValueError):
            return None
        if diagnostics.parse_error_count or not isinstance(row["count"], int):
            return None
        db.executemany(
            "INSERT OR REPLACE INTO positions VALUES (?, ?)",
            ((uid, pos) for pos, uid in enumerate(tail.ids, row["count"]) if uid is not None),
        )
        db.execute(
            "UPDATE state SET version=?, count=count+? WHERE id=1",
            (json.dumps(version), len(tail.ids)),
        )
        if remember:
            self._remember(db, session_id, version)
        row = db.execute("SELECT * FROM state WHERE id=1").fetchone()
        return row

    def read_ids(
        self, session_id: str, version: SourceVersion, cancel_check: CancelCheck = None
    ) -> tuple[str, ...] | None:
        path = self.path(session_id)
        if not path.exists():
            return None
        try:
            with self._locked(path, cancel_check), self._database(path, cancel_check) as db:
                if self._read_state(db, session_id, version, cancel_check) is None:
                    return None
                ids = []
                for (uid,) in db.execute("SELECT uuid FROM utterances ORDER BY position"):
                    check_cancel(cancel_check)
                    ids.append(uid)
                return tuple(ids)
        except (sqlite3.Error, LockException, OSError):
            # The ordinary text reader repairs a corrupt disposable database, or
            # serves the checked source if the projection cannot be published.
            check_cancel(cancel_check)
            return None

    def _current(self, session_id: str, version: SourceVersion, cancel_check: CancelCheck) -> bool:
        path = self.path(session_id)
        if not path.exists():
            return False
        with self._locked(path, cancel_check, wait=False):
            try:
                with self._database(path, cancel_check) as db:
                    return self._sync_state(db, session_id, version) is not None
            except sqlite3.DatabaseError as exc:
                if not _is_corrupt(exc):
                    raise
                self._remove_locked(path)
                return False

    def _publish_stage(
        self,
        staged: sqlite3.Connection,
        session_id: str,
        version: SourceVersion,
        is_current: Callable[[], bool],
        cancel_check: CancelCheck,
    ) -> None:
        path = self.path(session_id)
        with self._locked(path, cancel_check, wait=False):
            if not is_current():
                return
            with self._database(path, cancel_check) as db:
                if self._sync_state(db, session_id, version) is not None:
                    return
                for table in _TABLES:
                    check_cancel(cancel_check)
                    db.execute(f"DELETE FROM {table}")
                    rows = staged.execute(f"SELECT * FROM {table}")
                    params = ",".join("?" for _ in rows.description)
                    db.executemany(f"INSERT INTO {table} VALUES ({params})", rows)
                self._remember(db, session_id, version)
                if not is_current():
                    db.rollback()

    def prime(
        self,
        session_id: str,
        events: Iterator[Event],
        state: SessionReadState,
        *,
        is_current: Callable[[], bool],
        cancel_check: CancelCheck,
    ) -> Iterator[Event]:
        """Prepare a missing text projection in the same pass as execution recovery.

        Like the receipt builder, stage in a private SQLite temporary database.
        No shared lock spans journal parsing, and early close cannot publish a
        partial projection. Errors from the original iterator always propagate.
        """
        head = next(events, None)
        if head is None:
            return
        if head.uuid != session_id:
            raise SessionCorruptError("session recall identity mismatch")
        yield head
        version = state.source_version
        if version is None:
            yield from events
            return
        with ExitStack() as resources:
            staged = None
            try:
                if not self._current(session_id, version, cancel_check):
                    staged = resources.enter_context(closing(sqlite3.connect("")))
                    for sql in _DDL:
                        staged.execute(sql)
                    self._apply(staged, 0, head)
            except AlreadyLocked:
                check_cancel(cancel_check)
                observe_query_maintenance_deferred(session_id, projection_kind="recall")
            except (sqlite3.Error, OSError, LockException, UnicodeError) as exc:
                check_cancel(cancel_check)
                observe_query_maintenance_failure(session_id, exc)
                staged = None
            if staged is None:
                resources.close()
                yield from events
                return
            updated = head.ts
            position = 0
            for position, event in enumerate(events, start=1):
                try:
                    self._apply(staged, position, event)
                    if event.type in _MESSAGES:
                        updated = event.ts
                except (sqlite3.Error, OSError, UnicodeError) as exc:
                    check_cancel(cancel_check)
                    observe_query_maintenance_failure(session_id, exc)
                    resources.close()
                    yield event
                    yield from events
                    return
                yield event
            check_cancel(cancel_check)
            try:
                # The business builder may have supplied a contiguous catch-up
                # suffix. Only its final count and version describe this stream.
                version = state.source_version
                if version is None or state.event_count != position + 1 or not is_current():
                    return
                staged.execute(
                    "INSERT INTO state VALUES (1, ?, ?, ?, ?, ?)",
                    (
                        json.dumps(version),
                        state.event_count,
                        json.dumps(asdict(state.diagnostics)),
                        head.ts.isoformat(),
                        updated.isoformat(),
                    ),
                )
                self._publish_stage(staged, session_id, version, is_current, cancel_check)
            except AlreadyLocked:
                check_cancel(cancel_check)
                observe_query_maintenance_deferred(session_id, projection_kind="recall")
            except (sqlite3.Error, OSError, LockException, SessionError) as exc:
                check_cancel(cancel_check)
                observe_query_maintenance_failure(session_id, exc)

    def read(
        self,
        session_id: str,
        version: SourceVersion,
        cancel_check: CancelCheck = None,
        *,
        position_ids: set[str] | None = None,
    ) -> SessionRecallSnapshot | None:
        path = self.path(session_id)
        if not path.exists():
            return None
        with self._locked(path, cancel_check):
            try:
                with self._database(path, cancel_check) as db:
                    row = self._read_state(db, session_id, version, cancel_check)
                    if row is None:
                        return None
                    positions = {}
                    query = "SELECT * FROM positions"
                    params: tuple[str, ...] = ()
                    if position_ids is not None:
                        query += " WHERE uuid IN (" + ",".join("?" for _ in position_ids) + ")"
                        params = tuple(position_ids)
                    for item in db.execute(query, params):
                        check_cancel(cancel_check)
                        positions[item["uuid"]] = item["position"]
                    events = []
                    for item in db.execute("SELECT * FROM utterances ORDER BY position"):
                        check_cancel(cancel_check)
                        if position_ids is not None:
                            positions[item["uuid"]] = item["position"]
                        try:
                            if item["kind"] not in {"user_message", "assistant_message"}:
                                raise ValueError("invalid recall event kind")
                            events.append(
                                Event(
                                    type=item["kind"],
                                    uuid=item["uuid"],
                                    ts=datetime.fromisoformat(item["ts"]),
                                    payload={"content": item["content"]},
                                    meta={"persona_id": item["persona"]} if item["persona"] else {},
                                )
                            )
                        except (ValueError, TypeError) as exc:
                            raise InvalidProjection from exc
                    try:
                        diagnostics = SessionLoadDiagnostics(**json.loads(row["diagnostics"]))
                        created = datetime.fromisoformat(row["created"])
                        updated = datetime.fromisoformat(row["updated"])
                    except (ValueError, TypeError) as exc:
                        raise InvalidProjection from exc
                    return SessionRecallSnapshot(
                        session_id=session_id,
                        events=tuple(events),
                        raw_event_indices=MappingProxyType(positions),
                        raw_event_count=row["count"],
                        source_version=version,
                        diagnostics=diagnostics,
                        created_at=created,
                        updated_at=updated,
                    )
            except sqlite3.DatabaseError as exc:
                if not _is_corrupt(exc):
                    raise
                self._remove_locked(path)
                return None
            except InvalidProjection:
                self._remove_locked(path)
                return None

    def publish(
        self,
        snapshot: SessionRecallSnapshot,
        inactive: set[str],
        is_current: Callable[[], bool],
        cancel_check: CancelCheck = None,
    ) -> bool:
        path = self.path(snapshot.session_id)
        with self._locked(path, cancel_check), self._database(path, cancel_check) as db:
            if not is_current():
                return False
            for table in _TABLES:
                db.execute(f"DELETE FROM {table}")
            for uuid, position in snapshot.raw_event_indices.items():
                check_cancel(cancel_check)
                db.execute("INSERT INTO positions VALUES (?, ?)", (uuid, position))
            for uuid in inactive:
                check_cancel(cancel_check)
                db.execute("INSERT INTO inactive VALUES (?)", (uuid,))
            for event in snapshot.events:
                check_cancel(cancel_check)
                self._insert_event(db, snapshot.raw_event_indices[event.uuid], event)
            db.execute(
                "INSERT INTO state VALUES (1, ?, ?, ?, ?, ?)",
                (
                    json.dumps(snapshot.source_version),
                    snapshot.raw_event_count,
                    json.dumps(asdict(snapshot.diagnostics)),
                    snapshot.created_at.isoformat(),
                    snapshot.updated_at.isoformat(),
                ),
            )
            if snapshot.source_version is not None:
                self._remember(db, snapshot.session_id, snapshot.source_version)
            return True

    @staticmethod
    def _insert_event(db: sqlite3.Connection, position: int, event: Event) -> None:
        db.execute(
            "INSERT INTO utterances VALUES (?, ?, ?, ?, ?, ?)",
            (
                position,
                event.uuid,
                event.type,
                event.ts.isoformat(),
                event.payload["content"],
                event.meta.get("persona_id"),
            ),
        )

    def _apply(self, db: sqlite3.Connection, position: int, event: Event) -> None:
        if event.type in ROLLOUT_EVENT_TYPES:
            return
        db.execute("INSERT OR REPLACE INTO positions VALUES (?, ?)", (event.uuid, position))
        for uuid in inactive_uuids(event):
            db.execute("INSERT OR IGNORE INTO inactive VALUES (?)", (uuid,))
            db.execute("DELETE FROM utterances WHERE uuid=?", (uuid,))
        lean = conversation_event(event)
        if (
            lean is not None
            and db.execute("SELECT 1 FROM inactive WHERE uuid=?", (event.uuid,)).fetchone() is None
        ):
            self._insert_event(db, position, lean)

    def advance(
        self,
        session_id: str,
        before: SourceVersion,
        after: SourceVersion,
        events: list[Event],
        is_current: Callable[[], bool],
        last: bytes | None = None,
    ) -> None:
        path = self.path(session_id)
        if not path.exists():
            return
        if self._defer_positions(session_id, before, after, events):
            return
        with self._locked(path, None, wait=False), self._database(path, None) as db:
            if not is_current():
                return
            # A contiguous in-memory tail and this append share one publication.
            # Keep its original header proof and hash only the last encoded row.
            edges = repair.current_edges(db)
            row = self._sync_state(db, session_id, before, remember=False)
            if row is None or json.loads(row["diagnostics"])["parse_error_count"]:
                return
            updated = row["updated"]
            for position, event in enumerate(events, start=row["count"]):
                self._apply(db, position, event)
                if event.type in _MESSAGES:
                    updated = event.ts.isoformat()
            db.execute(
                "UPDATE state SET version=?, count=?, updated=? WHERE id=1",
                (
                    json.dumps(after),
                    row["count"] + len(events),
                    updated,
                ),
            )
            self._remember(db, session_id, after, edges, last)

    def delete(self, session_id: str) -> None:
        with self._pending_lock:
            self._pending.pop(session_id, None)
        path = self.path(session_id)
        if path.exists():
            with self._locked(path, None):
                self._remove_locked(path)
