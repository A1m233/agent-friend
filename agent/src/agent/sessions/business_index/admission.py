"""Receipt-only journal positions for sessions without a complete business view.

Keep the two certificates separate. A complete reader must never take these
rows as proof that display, search, attachment or tool projections exist.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict

from ..errors import SessionCorruptError, SessionHistoryChanged
from ..events import ROLLOUT_EVENT_TYPES, Event
from ..session import Session
from ..steering import platform_message_keys
from ..store_types import SessionLoadDiagnostics, SessionReadState, SourceVersion
from .build import CONFIG_KINDS, dump

_TABLES = ("positions", "inactive", "sources", "applications", "state")
_preparing: ContextVar[str | None] = ContextVar("preparing_receipts", default=None)
_submitting: ContextVar[str | None] = ContextVar("submitting_input", default=None)
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS receipt_state (id INTEGER PRIMARY KEY, sid TEXT, version TEXT, diagnostics TEXT)",
    "CREATE TABLE IF NOT EXISTS receipt_positions (pos INTEGER PRIMARY KEY, size INTEGER NOT NULL, uuid TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, run_id TEXT)",
    "CREATE INDEX IF NOT EXISTS receipt_run ON receipt_positions(run_id, pos) WHERE run_id IS NOT NULL",
    "CREATE TABLE IF NOT EXISTS receipt_inactive (uuid TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS receipt_sources (source TEXT PRIMARY KEY, uuid TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS receipt_applications (message TEXT, checkpoint TEXT, PRIMARY KEY(message,checkpoint))",
)


@contextmanager
def preparing(sid: str) -> Iterator[None]:
    """Only a requested speculative load may share its physical scan with admission."""
    token = _preparing.set(sid)
    try:
        yield
    finally:
        _preparing.reset(token)


def requested(sid: str) -> bool:
    return _preparing.get() == sid


@contextmanager
def submitting(sid: str) -> Iterator[None]:
    """Only a real input, never a receipt lookup, can initiate an execution handoff."""
    token = _submitting.set(sid)
    try:
        yield
    finally:
        _submitting.reset(token)


def is_submitting(sid: str) -> bool:
    return _submitting.get() == sid and not requested(sid)


def matches(db: sqlite3.Connection, version: SourceVersion) -> bool:
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name GLOB 'receipt_*'"
        )
    }
    return all(f"receipt_{name}" in tables for name in _TABLES) and bool(
        db.execute(
            "SELECT 1 FROM receipt_state WHERE id=1 AND version=?", (dump(version),)
        ).fetchone()
    )


def clear(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name GLOB 'receipt_*'").fetchone():
        for name in _TABLES:
            db.execute(f"DROP TABLE IF EXISTS receipt_{name}")


def _insert(db: sqlite3.Connection, offset: int, size: int, event: Event) -> None:
    # Keep all IDs unique, including inactive and internal records. Only
    # admission-related runs need a secondary index. Bodies stay in JSONL.
    run_id = None
    if event.type in ("user_input_received", "user_message", "run_started", "run_terminal"):
        # Match json_extract(...)=? on the complete index. SQLite's TEXT
        # affinity would otherwise turn a legacy number into a string ID.
        value = event.meta.get("run_id")
        if isinstance(value, str):
            run_id = value
    db.execute(
        "INSERT INTO receipt_positions VALUES (?,?,?,?,?)",
        (offset, size, event.uuid, event.type, run_id),
    )
    if event.type == "turn_rewrite":
        db.executemany(
            "INSERT OR IGNORE INTO receipt_inactive VALUES (?)",
            (
                (uid,)
                for uid in event.payload.get("inactive_event_uuids", ())
                if isinstance(uid, str)
            ),
        )
    elif event.type == "user_input_received":
        db.executemany(
            "INSERT INTO receipt_sources VALUES (?,?)",
            ((key, event.uuid) for key in platform_message_keys(event)),
        )
    elif event.type == "input_applied":
        db.executemany(
            "INSERT INTO receipt_applications VALUES (?,?)",
            ((uid, event.uuid) for uid in event.payload["message_ids"]),
        )


class ReceiptStage:
    """Build the same physical-row certificate for foreground and speculative reads."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.config: list[Event] = []
        for sql in _SCHEMA:
            db.execute(sql)

    def add(self, event: Event, state: SessionReadState) -> None:
        _insert(self.db, state.record_offset, state.record_size, event)
        if event.type in CONFIG_KINDS:
            self.config.append(event)

    def finish(self, sid: str, state: SessionReadState) -> None:
        if state.source_version is None:
            raise SessionHistoryChanged()
        inactive = {row[0] for row in self.db.execute("SELECT uuid FROM receipt_inactive")}
        if (
            Session.from_events([e for e in self.config if e.uuid not in inactive]).session_id
            != sid
        ):
            raise SessionCorruptError("receipt index identity mismatch")
        self.db.execute(
            "INSERT INTO receipt_state VALUES (1,?,?,?)",
            (sid, dump(state.source_version), dump(asdict(state.diagnostics))),
        )


def stage(
    db: sqlite3.Connection,
    sid: str,
    events: Iterable[Event],
    state: SessionReadState,
) -> None:
    builder = ReceiptStage(db)
    for event in events:
        builder.add(event, state)
    builder.finish(sid, state)


def publish(db: sqlite3.Connection, staged: sqlite3.Connection) -> None:
    """Stream checked rows into the writer transaction, installing the proof last."""
    clear(db)
    for sql in _SCHEMA:
        db.execute(sql)
    for name in _TABLES:
        rows = staged.execute(f"SELECT * FROM receipt_{name}")
        placeholders = ",".join("?" for _ in rows.description)
        db.executemany(f"INSERT INTO receipt_{name} VALUES ({placeholders})", rows)


def advance(
    db: sqlite3.Connection,
    before: SourceVersion,
    after: SourceVersion,
    events: list[Event],
    encoded: list[bytes],
) -> None:
    if not matches(db, before):
        return
    row = db.execute("SELECT diagnostics FROM receipt_state WHERE id=1").fetchone()
    if json.loads(row[0])["parse_error_count"]:
        return
    offset = before[2]
    for event, data in zip(events, encoded, strict=True):
        if event.type == "turn_rewrite":
            # Revalidate configuration and historical membership on next use.
            db.execute("DELETE FROM receipt_state")
            return
        _insert(db, offset, len(data), event)
        offset += len(data)
    if offset != after[2]:
        raise SessionHistoryChanged()
    db.execute("UPDATE receipt_state SET version=? WHERE id=1", (dump(after),))


class ReceiptRead:
    """Only the subset of SessionRead used to admit, confirm and apply input."""

    def __init__(
        self,
        db: sqlite3.Connection,
        sid: str,
        version: SourceVersion,
        read_at: Callable[[int, int], Event],
    ) -> None:
        if not matches(db, version):
            raise SessionHistoryChanged()
        row = db.execute("SELECT sid,diagnostics FROM receipt_state WHERE id=1").fetchone()
        if row[0] != sid:
            raise SessionCorruptError("receipt index identity mismatch")
        self.source_version = version
        self.diagnostics = SessionLoadDiagnostics(**json.loads(row[1]))
        self._db = db
        self._read_at = read_at

    def last_journal_id(self) -> str | None:
        row = self._db.execute(
            "SELECT uuid FROM receipt_positions ORDER BY pos DESC LIMIT 1"
        ).fetchone()
        return str(row[0]) if row else None

    def event(self, event_id: str, *, active: bool = True) -> Event | None:
        row = self._db.execute(
            "SELECT pos,kind,size FROM receipt_positions WHERE uuid=?", (event_id,)
        ).fetchone()
        if not row or row[1] in ROLLOUT_EVENT_TYPES:
            return None
        if active and (
            row[1] == "turn_rewrite"
            or self._db.execute(
                "SELECT 1 FROM receipt_inactive WHERE uuid=?", (event_id,)
            ).fetchone()
        ):
            return None
        event = self._read_at(row[0], row[2])
        if event.uuid != event_id or event.type != row[1]:
            raise SessionCorruptError("receipt journal position mismatch")
        return event

    def latest(self, *kinds: str, run_id: str, active: bool = True) -> Event | None:
        if not kinds or not set(kinds) <= {
            "user_input_received",
            "user_message",
            "run_started",
            "run_terminal",
        }:
            raise ValueError("unscoped receipt lookup")
        visible = (
            "AND NOT EXISTS (SELECT 1 FROM receipt_inactive i WHERE i.uuid=p.uuid)"
            if active
            else ""
        )
        row = self._db.execute(
            f"SELECT p.uuid FROM receipt_positions p WHERE run_id=? AND kind IN ({','.join('?' for _ in kinds)}) "
            f"{visible} ORDER BY pos DESC LIMIT 1",
            (run_id, *kinds),
        ).fetchone()
        return self.event(row[0], active=active) if row else None

    def received_input_by_source(self, source_key: str) -> Event | None:
        row = self._db.execute(
            "SELECT uuid FROM receipt_sources WHERE source=?", (source_key,)
        ).fetchone()
        return self.event(row[0], active=False) if row else None

    def applied_checkpoint_id(self, message_id: str) -> str | None:
        row = self._db.execute(
            "SELECT checkpoint FROM receipt_applications a WHERE message=? "
            "AND NOT EXISTS (SELECT 1 FROM receipt_inactive WHERE uuid=a.checkpoint) LIMIT 1",
            (message_id,),
        ).fetchone()
        return str(row[0]) if row else None
