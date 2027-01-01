"""Optional locations in the authoritative journal, alongside the business index.

An index written by a prior program remains usable without these tables. Neither
the offsets nor an independent-window marker is evidence of a valid commit.
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .. import edit_journal
from ..cold_history import ColdHistory, _Fields, encode_event, is_projected, needs_row_digest
from ..errors import HistoryRecoveryError
from ..events import ROLLOUT_EVENT_TYPES, Event
from ..journal_edges import JournalEdges
from ..query import CancelCheck, check_cancel
from ..rollout_encoding import RolloutDecoder
from ..rollout_integrity import commit_binding, valid_context_binding
from ..session import Session
from ..store_types import SessionLoadDiagnostics, SourceVersion, version_of
from . import run_records

_MAX_GAP = 8 * 1024 * 1024
_MAX_REPLAY = 32 * 1024 * 1024
_MAX_RECORDS = 8192
IDENTITY_ONLY = frozenset({"rollout_value", "rollout_request_prepared", "model_transcript_item"})
_DDL = (
    run_records.DDL,
    "CREATE TABLE IF NOT EXISTS journal_bounds (id INTEGER PRIMARY KEY CHECK(id=1), "
    "version TEXT NOT NULL, progress TEXT NOT NULL)",
    # Store only compact structural fields for rows with cold text. Never store
    # a second copy of that text or any of the model transcript here.
    "CREATE TABLE IF NOT EXISTS cold_fields (position INTEGER PRIMARY KEY, "
    "uuid TEXT NOT NULL, fields TEXT NOT NULL)",
)


def ensure_tables(db: sqlite3.Connection) -> None:
    for ddl in _DDL:
        db.execute(ddl)


def reset(db: sqlite3.Connection) -> None:
    ensure_tables(db)
    db.execute("DELETE FROM journal_bounds")
    db.execute("DELETE FROM cold_fields")
    db.execute("DELETE FROM run_records")


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def business_event(event: Event) -> Event:
    """Retain only locator inputs on model rows in transient business stages."""
    if event.type not in ROLLOUT_EVENT_TYPES:
        return event
    keys: tuple[str, ...] = ()
    if event.type == "rollout_segment":
        keys = ("parent_commit_id", "starts_after_corruption")
    elif event.type == "rollout_commit":
        keys = ("segment_id", "base_commit_id", "commit_id")
    return replace(
        event,
        payload={key: event.payload.get(key) for key in keys},
        meta={"independent_window": event.meta.get("independent_window")} if keys else {},
    )


@dataclass(frozen=True)
class SegmentLocation:
    offset: int
    parent_offset: int | None
    parent_id: str | None
    commit_id: str
    latest_commit_id: str


@dataclass
class _Progress(JournalEdges):
    complete: bool = True
    business_rows: int | None = None
    last_commit: str | None = None
    last_offset: int | None = None
    candidate: str | None = None
    candidate_offset: int | None = None
    offset: int | None = None
    parent_offset: int | None = None
    parent_id: str | None = None
    commit_id: str | None = None

    def location(self, size: int) -> SegmentLocation | None:
        if (
            type(self.offset) is not int
            or not 0 < self.offset < size
            or not isinstance(self.commit_id, str)
            or not self.commit_id
            or not isinstance(self.last_commit, str)
            or not self.last_commit
            or (self.parent_id is None) != (self.parent_offset is None)
            or (self.parent_id is not None and not isinstance(self.parent_id, str))
            or (
                self.parent_offset is not None
                and (
                    type(self.parent_offset) is not int or not 0 < self.parent_offset < self.offset
                )
            )
        ):
            return None
        return SegmentLocation(
            self.offset, self.parent_offset, self.parent_id, self.commit_id, self.last_commit
        )


def progress(db: sqlite3.Connection, version: SourceVersion) -> _Progress | None:
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='journal_bounds'"
    ).fetchone():
        return None
    found = db.execute(
        "SELECT progress FROM journal_bounds WHERE id=1 AND version=?", (_dump(version),)
    ).fetchone()
    if not found:
        return None
    try:
        return _Progress(**json.loads(found[0]))
    except (TypeError, ValueError):
        return None


def expected_rows(db: sqlite3.Connection, info: _Progress | None) -> int:
    if info is not None and type(info.business_rows) is int:
        return info.business_rows
    # Only a legacy index lacks the business-row count. Its positions include
    # model rows, so subtract those before checking the visible and inactive rows.
    placeholders = ",".join("?" for _ in ROLLOUT_EVENT_TYPES)
    return int(
        db.execute(
            f"SELECT count(*) FROM journal_positions WHERE kind NOT IN ({placeholders})",
            tuple(ROLLOUT_EVENT_TYPES),
        ).fetchone()[0]
    )


def intact(db: sqlite3.Connection, info: _Progress | None) -> bool:
    actual = int(db.execute("SELECT count(*) FROM events").fetchone()[0])
    return actual == expected_rows(db, info)


class Projection:
    """Track only the most recent committed boundary and an uncommitted candidate."""

    def __init__(
        self,
        path: Path | None = None,
        version: SourceVersion | None = None,
        previous: _Progress | None = None,
    ) -> None:
        self.state = previous or _Progress(business_rows=0)
        self.history = ColdHistory(path, version) if path and version else None

    def add(
        self,
        db: sqlite3.Connection,
        position: int,
        event: Event,
        offset: int,
        size: int,
        digest: str | None,
    ) -> None:
        state = self.state
        if event.type not in ROLLOUT_EVENT_TYPES and state.business_rows is not None:
            state.business_rows += 1
        if event.type == "rollout_segment":
            state.candidate = (
                event.uuid
                if event.meta.get("independent_window") is True
                and event.payload.get("parent_commit_id") == state.last_commit
                and not event.payload.get("starts_after_corruption")
                else None
            )
            state.candidate_offset = offset if state.candidate else None
        elif event.type == "rollout_commit":
            if (
                event.meta.get("independent_window") is True
                and state.candidate is not None
                and event.payload.get("segment_id") == state.candidate
                and event.payload.get("base_commit_id") == state.last_commit
                and event.payload.get("commit_id") == event.uuid
            ):
                state.offset = state.candidate_offset
                state.parent_offset, state.parent_id = state.last_offset, state.last_commit
                state.commit_id = event.uuid
            state.last_offset, state.last_commit = offset, event.uuid
            state.candidate = state.candidate_offset = None
        elif (
            self.history is not None
            and digest
            and offset + size <= self.history.version[2]
            and needs_row_digest(event.type, size)
        ):
            if event.type in ("run_started", "run_terminal"):
                run_records.record(db, position, event, offset, size, digest)
                return
            projected = self.history.project(event, offset, size, digest)
            if is_projected(projected):
                fields = _dump(encode_event(projected))
                # For small reductions the existing body is cheaper to parse.
                if len(fields.encode("utf-8")) < size:
                    db.execute(
                        "INSERT INTO cold_fields VALUES (?,?,?)", (position, event.uuid, fields)
                    )

    def publish(
        self,
        db: sqlite3.Connection,
        path: Path | None,
        version: SourceVersion,
        last: bytes | None = None,
        *,
        edges: JournalEdges | None = None,
    ) -> None:
        if edges is not None:
            self.state.head_size, self.state.head_digest = edges.head_size, edges.head_digest
            self.state.tail_size, self.state.tail_digest = edges.tail_size, edges.tail_digest
        else:
            self.state.record(path, version, last)
        db.execute(
            "INSERT OR REPLACE INTO journal_bounds VALUES (1,?,?)",
            (_dump(version), _dump(asdict(self.state))),
        )


def verify_legacy(
    session: Session, version: SourceVersion, path: Path, cancel_check: CancelCheck
) -> tuple[dict[int, str], JournalEdges]:
    """Legacy snapshots supply candidate ranges only, never execution fields.

    Verify each cold business record once on the same pinned file. In particular
    the retirement check must not compare the legacy snapshot with a copy of
    itself. Do not visit model records or retain the decoded cold bodies.
    """
    fields: dict[int, str] = {}
    history = ColdHistory(path, version)
    edges = JournalEdges()
    previous_end = 0
    with path.open("rb") as stream:
        if version_of(os.fstat(stream.fileno())) != version:
            raise HistoryRecoveryError("source_conflict")
        edges.read_from(stream, version[2])
        for ordinal, event in enumerate(session.events):
            check_cancel(cancel_check)
            if not is_projected(event) or event.type in ("run_started", "run_terminal"):
                continue
            refs = [
                mapping.row
                for mapping in (event.payload, event.meta)
                if isinstance(mapping, _Fields) and mapping.row is not None
            ]
            source = refs[0]
            if (
                not all(row == source for row in refs)
                or source.owner.path != path
                or source.owner.version[:2] != version[:2]
                or source.owner.version[2] > version[2]
                or source.uuid != event.uuid
                or source.kind != event.type
                or source.offset < max(1, previous_end)
            ):
                raise HistoryRecoveryError("source_conflict")
            stream.seek(source.offset - 1)
            if stream.read(1) != b"\n":
                raise HistoryRecoveryError("source_conflict")
            verified = source.decode(source._read_line(stream))
            previous_end = source.offset + source.size
            current = history.project(verified, source.offset, source.size, source.digest)
            if not is_projected(current):
                raise HistoryRecoveryError("source_conflict")
            value = encode_event(current)
            if json.dumps(value, sort_keys=True) != json.dumps(encode_event(event), sort_keys=True):
                raise HistoryRecoveryError("source_conflict")
            fields[ordinal] = _dump(value)
        if version_of(os.fstat(stream.fileno())) != version or version_of(path.stat()) != version:
            raise HistoryRecoveryError("source_conflict")
    return fields, edges


def attach(
    db: sqlite3.Connection,
    session: Session,
    version: SourceVersion,
    path: Path,
    info: _Progress | None,
    cancel_check: CancelCheck,
    verified: tuple[dict[int, str], JournalEdges],
) -> None:
    """Match every logical event before publishing physical field locations.

    Legacy executions omit internal rows. Their array indices are not journal
    positions. The two readers must agree on the complete business sequence.
    """
    tracker = Projection(path, version, info)
    fields, edges = verified
    rows = iter(db.execute("SELECT position,uuid,kind FROM events ORDER BY position"))
    install = not (info and info.complete)
    if install:
        db.execute("DELETE FROM cold_fields")
    if info is None:
        # A downgrade may have advanced the base tables without updating the
        # old optional controls. Never retag those locators with a new version.
        db.execute("DELETE FROM run_records")
    for ordinal, event in enumerate(session.events):
        check_cancel(cancel_check)
        row = next(rows, None)
        if not row or event.uuid != row[1] or event.type != row[2]:
            raise HistoryRecoveryError("source_conflict")
        if install and ordinal in fields:
            db.execute("INSERT INTO cold_fields VALUES (?,?,?)", (row[0], row[1], fields[ordinal]))
    if next(rows, None) is not None:
        raise HistoryRecoveryError("source_conflict")
    if install:
        tracker.state.complete = True
        tracker.state.business_rows = len(session.events)
        tracker.publish(db, path, version, edges=edges)


def read(
    db: sqlite3.Connection,
    session_id: str,
    version: SourceVersion,
    path: Path | None,
    cancel_check: CancelCheck,
) -> Session | None:
    row = db.execute("SELECT diagnostics FROM state WHERE version=?", (_dump(version),)).fetchone()
    if row is None:
        return None
    diagnostics = SessionLoadDiagnostics(**json.loads(row[0]))
    if diagnostics.parse_error_count:
        return None
    info = progress(db, version)
    history = None
    if path and version_of(path.stat()) != version:
        return None
    if path and info is not None:
        with path.open("rb") as f:
            if not info.matches(f, version[2]):
                return None
        history = ColdHistory(path, version)
    controls = run_records.Reader(history) if history else None
    query = (
        "SELECT e.uuid,e.kind,c.fields,CASE WHEN c.fields IS NULL AND r.position IS NULL THEN e.body END,"
        "r.offset,r.size,r.digest,r.ts,r.run_id,r.status,r.owner,r.shape "
        "FROM events e LEFT JOIN cold_fields c ON e.position=c.position AND e.uuid=c.uuid "
        "LEFT JOIN run_records r ON e.position=r.position AND e.uuid=r.uuid "
        "ORDER BY e.position"
        if history is not None
        else "SELECT uuid,kind,NULL,body FROM events ORDER BY position"
    )
    events = []
    for result in db.execute(query):
        check_cancel(cancel_check)
        uid, kind, fields, body = result[:4]
        if body is not None:
            event = Event.from_jsonl(body)
        elif fields is not None and history is not None:
            event = history.decode_event(json.loads(fields))
        elif controls is not None:
            event = controls.event(uid, kind, *result[4:])
        else:
            return None
        if event.uuid != uid or event.type != kind:
            return None
        events.append(event)
    # Losing a terminal can make a completed operation appear unresolved. This
    # must force replay, not a successful read of the remaining well-formed rows.
    if len(events) != expected_rows(db, info):
        raise HistoryRecoveryError("source_conflict")
    if not events or events[0].uuid != session_id:
        return None
    session = Session.from_events(events)
    session.loaded_source_version = version
    session.load_diagnostics = diagnostics
    return session


def read_gap(
    path: Path,
    before: SourceVersion,
    version: SourceVersion,
    info: _Progress,
    cancel_check: CancelCheck,
) -> tuple[list[Event], list[bytes]] | None:
    """Repair a missed nonblocking advance only for a complete, contiguous suffix."""
    start = before[2]
    size = version[2] - start
    if (
        before[:2] != version[:2]
        or not 0 < size <= _MAX_GAP
        or edit_journal.pending_path(path).exists()
    ):
        return None
    with path.open("rb") as f:
        if version_of(os.fstat(f.fileno())) != version or not info.matches(f, start):
            return None
        f.seek(start)
        data = f.read(size)
        if len(data) != size or not data.endswith(b"\n") or data.count(b"\n") > _MAX_RECORDS:
            return None
        lines = data.splitlines(keepends=True)
        events: list[Event] = []
        for line in lines:
            check_cancel(cancel_check)
            item = Event.from_jsonl(line.decode("utf-8"))
            if item.type == "session_meta":
                return None
            events.append(item)
        if not any(e.type in ROLLOUT_EVENT_TYPES for e in events):
            if any(e.type in ("compaction", "tool_context_edit") for e in events):
                return None
            return events, lines

        # A model append may use earlier dictionaries and identities. Re-use
        # the journal decoder, never project an unconfirmed context candidate.
        reader = RolloutDecoder()
        location = info.location(start)
        if location is not None:
            if start - location.offset > _MAX_REPLAY:
                return None
            f.seek(location.offset)
            while f.tell() < start:
                check_cancel(cancel_check)
                line = f.readline(start - f.tell())
                if not line or not line.endswith(b"\n"):
                    return None
                reader.decode(Event.from_jsonl(line.decode("utf-8")), materialize=False)
        elif info.last_commit is not None:
            return None
        parent = info.last_commit
        pending: list[Event] = []
        for event in events:
            check_cancel(cancel_check)
            decoded = reader.decode(event, materialize=False)
            if event.type in ("compaction", "tool_context_edit"):
                pending.append(decoded)
            elif event.type == "rollout_commit":
                if (
                    decoded.payload.get("base_commit_id") != parent
                    or decoded.payload.get("commit_sha256") != commit_binding(decoded.payload)
                    or not valid_context_binding(decoded, pending)
                ):
                    return None
                pending.clear()
                parent = decoded.uuid
            elif pending and event.type != "rollout_value":
                return None
        return None if pending else (events, lines)
