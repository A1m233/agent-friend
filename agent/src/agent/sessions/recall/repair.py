"""Catch up a text projection without publishing unverified context candidates."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO

from .. import edit_journal
from ..business_index.cancellation import sticky_cancellation
from ..business_index.index import _READABLE_SCHEMAS, dump
from ..business_index.reads import read_database
from ..errors import SessionCorruptError
from ..events import ALLOWED_EVENT_TYPES, ROLLOUT_EVENT_TYPES, Event
from ..journal_edges import JournalEdges
from ..query import CancelCheck, check_cancel
from ..store_types import SessionLoadDiagnostics, SessionReadState, SourceVersion, version_of
from .snapshot import RecallBuilder, SessionRecallSnapshot

MESSAGES = frozenset({"user_message", "user_input_received", "assistant_message"})
_WITH_BODY = tuple(sorted(MESSAGES | {"turn_rewrite"}))


def _business_rows(
    path: Path,
    sid: str,
    version: SourceVersion,
    start: int,
    state: SessionReadState,
    cancel_check: CancelCheck,
) -> Iterator[tuple[int, Event]]:
    """Use logical positions in a committed WAL snapshot, never physical receipt offsets."""
    if not path.is_file():
        return
    with read_database(path, cancel_check) as source:
        if source.execute("PRAGMA user_version").fetchone()[0] not in _READABLE_SCHEMAS:
            return
        row = source.execute(
            "SELECT count,diagnostics FROM state WHERE id=1 AND version=?", (dump(version),)
        ).fetchone()
        if row is None or row["count"] < max(1, start):
            return
        diagnostics = SessionLoadDiagnostics(**json.loads(row["diagnostics"]))
        if diagnostics.parse_error_count:
            return
        header = source.execute("SELECT body FROM events WHERE position=0").fetchone()
        if header is None:
            return
        head = Event.from_jsonl(header[0])
        if head.uuid != sid or head.type != "session_meta":
            return
        if start == 0:
            yield 0, head
        # A business index includes inactive rows too. Reapply edits in order,
        # including exclusions for a later receipt not yet present at the edit.
        # Drive the scan from journal_positions so a missing rewrite cannot
        # silently reactivate old messages. Fetch only the few relevant bodies.
        expected = max(start, 1)
        for position, uid, kind, body in source.execute(
            "SELECT position,uuid,kind,CASE WHEN kind IN (?,?,?,?) "
            "THEN (SELECT body FROM events WHERE position=j.position) END "
            "FROM journal_positions j WHERE position>=? ORDER BY position",
            (*_WITH_BODY, expected),
        ):
            check_cancel(cancel_check)
            if (
                position != expected
                or position >= row["count"]
                or kind not in ALLOWED_EVENT_TYPES
                or kind == "session_meta"
            ):
                raise ValueError("invalid business row")
            expected += 1
            if kind in ROLLOUT_EVENT_TYPES:
                continue
            if kind not in _WITH_BODY:
                event = Event(kind, uid, head.ts, {})
            else:
                if body is None:
                    raise ValueError("missing business row")
                event = Event.from_jsonl(body)
                if event.type != kind or event.uuid != uid:
                    raise ValueError("business row identity mismatch")
            yield position, event
        if expected != row["count"]:
            raise ValueError("incomplete business positions")
        state.event_count = row["count"]
        state.diagnostics = diagnostics
        state.source_version = version


def read_business(
    path: Path, sid: str, version: SourceVersion, cancel_check: CancelCheck
) -> tuple[SessionRecallSnapshot, set[str]] | None:
    """Bootstrap without opening the journal a second time or building a business index."""
    state = SessionReadState()
    builder = RecallBuilder()
    cancel_check = sticky_cancellation(cancel_check)
    try:
        for position, event in _business_rows(path, sid, version, 0, state, cancel_check):
            builder.add(position, event)
    except (sqlite3.Error, OSError, ValueError, TypeError, SessionCorruptError):
        check_cancel(cancel_check)
        return None
    if state.source_version is None:
        return None
    return builder.snapshot(
        count=state.event_count, version=version, diagnostics=state.diagnostics
    ), builder.inactive


def current_edges(db: sqlite3.Connection) -> JournalEdges:
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='source_edge'").fetchone():
        return JournalEdges()
    row = db.execute(
        "SELECT e.anchor FROM state s JOIN source_edge e USING(id,version,count) WHERE s.id=1"
    ).fetchone()
    try:
        return JournalEdges(**json.loads(row[0])) if row else JournalEdges()
    except (TypeError, ValueError):
        return JournalEdges()


def save_edges(db: sqlite3.Connection, edges: JournalEdges) -> None:
    # Separate optional table keeps the old state layout readable. Older
    # writers do not update this proof, so bind it to the exact persisted row.
    db.execute(
        "CREATE TABLE IF NOT EXISTS source_edge (id INTEGER PRIMARY KEY, version TEXT, "
        "count INTEGER, anchor TEXT)"
    )
    db.execute(
        "INSERT OR REPLACE INTO source_edge SELECT id,version,count,? FROM state WHERE id=1",
        (dump(asdict(edges)),),
    )


def _plain_rows(
    stream: BinaryIO,
    start: int,
    length: int,
    state: SessionReadState,
    check: CancelCheck,
) -> Iterator[tuple[int, Event]]:
    """A recall-only client may have no business index at all. Only plain appends qualify."""
    if length > 32 * 1024 * 1024:
        return
    position = start
    while length:
        check_cancel(check)
        line = stream.readline(length)
        if not line.endswith(b"\n") or position - start >= 8192:
            raise ValueError("invalid or oversized recall tail")
        length -= len(line)
        event = Event.from_jsonl(line.decode("utf-8"))
        if event.type in ROLLOUT_EVENT_TYPES or event.type in {
            "session_meta",
            "compaction",
            "tool_context_edit",
        }:
            # Binding these rows can require the decoder state before the read.
            raise ValueError("need a verified business stream")
        yield position, event
        position += 1
    state.event_count = position


def catch_up(
    db: sqlite3.Connection,
    sid: str,
    path: Path,
    business: Path | None,
    version: SourceVersion,
    apply: Callable[[sqlite3.Connection, int, Event], None],
    check: CancelCheck,
) -> sqlite3.Row | None:
    """Only advance a proven prefix. A failed attempt leaves the old version intact."""
    edges = current_edges(db)
    if not edges.head_digest:
        return None
    old = db.execute(
        "SELECT * FROM state WHERE id=1 AND EXISTS(SELECT 1 FROM positions WHERE uuid=? AND position=0)",
        (sid,),
    ).fetchone()
    if old is None or edit_journal.pending_path(path).exists():
        return None
    check = sticky_cancellation(check)
    try:
        before = tuple(json.loads(old["version"]))
        if (
            len(before) != len(version)
            or before[:2] != version[:2]
            or not 0 < before[2] < version[2]
            or SessionLoadDiagnostics(**json.loads(old["diagnostics"])).parse_error_count
        ):
            return None
        start = old["count"]
        updated = old["updated"]
        state = SessionReadState()
        with path.open("rb") as stream:
            if version_of(os.fstat(stream.fileno())) != version or not edges.matches(
                stream, before[2]
            ):
                return None
            if business is not None:
                for position, event in _business_rows(business, sid, version, start, state, check):
                    apply(db, position, event)
                    if event.type in MESSAGES:
                        updated = event.ts.isoformat()
            if state.source_version is None:
                stream.seek(before[2])
                for position, event in _plain_rows(
                    stream, start, version[2] - before[2], state, check
                ):
                    apply(db, position, event)
                    if event.type in MESSAGES:
                        updated = event.ts.isoformat()
            check_cancel(check)
            if (
                state.event_count <= start
                or version_of(path.stat()) != version
                or edit_journal.pending_path(path).exists()
            ):
                db.rollback()
                return None
            edges.read_from(stream, version[2])
        db.execute(
            "UPDATE state SET version=?, count=?, updated=? WHERE id=1",
            (json.dumps(version), state.event_count, updated),
        )
        save_edges(db, edges)
        row: sqlite3.Row | None = db.execute("SELECT * FROM state WHERE id=1").fetchone()
        return row
    except (OSError, ValueError, TypeError, SessionCorruptError):
        db.rollback()
        check_cancel(check)
        return None
