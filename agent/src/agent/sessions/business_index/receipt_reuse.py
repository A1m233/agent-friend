"""Use a complete physical receipt scan to locate committed business rows.

This is a business projection only. It never supplies a model event to the
execution verifier or establishes trust in a checkpoint.
"""

from __future__ import annotations

import errno
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO

from .. import edit_journal
from ..cold_history import needs_row_digest
from ..errors import SessionCorruptError, SessionPersistError
from ..events import Event
from ..query import CancelCheck, check_cancel
from ..store_types import SessionLoadDiagnostics, SessionReadState, SourceVersion, version_of
from . import admission
from .execution import IDENTITY_ONLY
from .index import BusinessIndex
from .reads import read_database

_SnapshotReader = Callable[[BinaryIO, int, CancelCheck], Iterator[bytes]]


def _events(
    db: sqlite3.Connection,
    source: BinaryIO,
    session_id: str,
    version: SourceVersion,
    state: SessionReadState,
    cancel_check: CancelCheck,
    read_snapshot: _SnapshotReader,
) -> Iterator[Event]:
    def read_at(offset: int, length: int) -> bytes:
        source.seek(offset)
        try:
            return source.read(length)
        except PermissionError as exc:
            if os.name != "nt" or exc.errno != errno.EACCES:
                raise
            # A receipt confirmation can briefly lock these bytes during fsync.
            # Retry just this range on the pinned handle. Holding a shared lock
            # for the entire projection would block unrelated foreground appends.
            source.seek(offset)
            return b"".join(read_snapshot(source, length, cancel_check))

    head = None
    end = 0
    records = db.execute("SELECT pos,size,uuid,kind FROM receipt_positions ORDER BY pos")
    for offset, size, uid, kind in records:
        check_cancel(cancel_check)
        if offset != end or size <= 0 or offset + size > version[2]:
            raise ValueError("incomplete receipt coverage")
        end += size
        state.record_offset, state.record_size, state.record_sha256 = offset, size, None
        if head is not None and kind in IDENTITY_ONLY:
            # Check the physical identity before skipping a large model body.
            # Noncanonical historical encodings take the ordinary parser below.
            prefix = (
                json.dumps({"type": kind, "uuid": uid}, ensure_ascii=False)[:-1] + ","
            ).encode()
            if size > len(prefix) and read_at(offset, len(prefix)) == prefix:
                yield replace(head, type=kind, uuid=uid, payload={}, meta={})
                state.event_count += 1
                continue
        line = read_at(offset, size)
        if len(line) != size or not line.endswith(b"\n") or b"\n" in line[:-1]:
            raise ValueError("invalid receipt boundary")
        event = Event.from_jsonl(line.decode("utf-8"))
        if event.uuid != uid or event.type != kind:
            raise ValueError("receipt identity mismatch")
        if head is None:
            if event.type != "session_meta" or uid != session_id:
                raise ValueError("receipt session mismatch")
            head = event
        if needs_row_digest(event.type, size):
            state.record_sha256 = sha256(line).hexdigest()
        yield event
        state.event_count += 1
    if head is None or end != version[2]:
        raise ValueError("missing receipt tail")
    state.physical_event_count = state.event_count
    state.source_version = version


def rebuild(
    index: BusinessIndex,
    session_id: str,
    path: Path,
    version: SourceVersion,
    cancel_check: CancelCheck,
    read_snapshot: _SnapshotReader,
) -> bool:
    """Pin the receipt WAL snapshot while replacing it in a separate transaction."""
    if not index.path(session_id).is_file() or edit_journal.pending_path(path).exists():
        return False

    def current() -> bool:
        return version_of(path.stat()) == version and not edit_journal.pending_path(path).exists()

    try:
        with read_database(index.path(session_id), cancel_check) as db:
            if not admission.matches(db, version):
                return False
            sid, diagnostic = db.execute(
                "SELECT sid,diagnostics FROM receipt_state WHERE id=1"
            ).fetchone()
            if (
                sid != session_id
                or SessionLoadDiagnostics(**json.loads(diagnostic)).parse_error_count
            ):
                return False
            # Receipt positions include abandoned physical context candidates.
            # Only the full decoder can validate the commit publishing them.
            if db.execute(
                "SELECT 1 FROM receipt_positions WHERE kind IN ('compaction','tool_context_edit')"
            ).fetchone():
                return False
            with path.open("rb") as source:
                if version_of(os.fstat(source.fileno())) != version:
                    return False
                state = SessionReadState()
                return index.rebuild_stream(
                    session_id,
                    version,
                    _events(db, source, session_id, version, state, cancel_check, read_snapshot),
                    state,
                    current,
                    cancel_check,
                )
    except (
        OSError,
        sqlite3.Error,
        SessionCorruptError,
        SessionPersistError,
        TypeError,
        ValueError,
    ):
        check_cancel(cancel_check)
        return False
