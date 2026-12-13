"""Certify raw-journal attachment coverage before using the business index for GC."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from portalocker.exceptions import AlreadyLocked

from agent.attachments.reference_index import lookup
from agent.file_fingerprint import file_fingerprint

from ..errors import SessionCorruptError
from ..events import Event
from ..store_types import SourceVersion
from .reads import is_index_busy, read_database, retry_index_read

if TYPE_CHECKING:
    from .index import BusinessIndex

_PROOF_TRIGGERS = (
    ("gc_assets_reset", "DELETE", "state"),
    ("gc_assets_delete", "DELETE", "asset_refs"),
    ("gc_assets_update", "UPDATE", "asset_refs"),
    ("gc_raw_assets_delete", "DELETE", "gc_raw_assets"),
    ("gc_raw_assets_update", "UPDATE", "gc_raw_assets"),
)
_TRIGGER_NAMES = tuple(name for name, _, _ in _PROOF_TRIGGERS)
_TRIGGER_COUNT = (
    "SELECT COUNT(*) FROM sqlite_schema WHERE type='trigger' AND name IN ("
    + ",".join("?" for _ in _TRIGGER_NAMES)
    + ")"
)


def file_proof(handle: BinaryIO) -> tuple[int, ...] | None:
    try:
        value = file_fingerprint(handle)
    except OSError:
        return None
    return tuple(value) if value is not None else None


def entries(event: Event) -> Iterator[str]:
    for key in ("attachments", "images"):
        value = event.payload.get(key)
        if value is None:
            continue
        if not isinstance(value, list):
            raise SessionCorruptError("invalid attachment list during collection")
        for ref in value:
            if not isinstance(ref, dict) or not isinstance(ref.get("asset_id"), str):
                raise SessionCorruptError("invalid attachment reference during collection")
            yield ref["asset_id"]


def read_if_current(
    path: Path,
    session_id: str,
    version: SourceVersion,
    proof: tuple[int, ...] | None,
    candidates: set[str] | None,
    check: Callable[[], None],
) -> set[str] | None:
    if proof is None or not path.exists():
        return None

    def read() -> set[str] | None:
        with read_database(path, check) as db:
            if db.execute(_TRIGGER_COUNT, _TRIGGER_NAMES).fetchone()[0] != len(_TRIGGER_NAMES):
                return None
            row = db.execute(
                "SELECT s.version,s.diagnostics,s.metadata,a.proof,a.raw_only FROM state s "
                "JOIN gc_assets_state a ON a.version=s.version WHERE s.id=1"
            ).fetchone()
            if (
                row is None
                or tuple(json.loads(row[0])) != version
                or tuple(json.loads(row[3])) != proof
            ):
                return None
            if (
                json.loads(row[2])["session_id"] != session_id
                or json.loads(row[1])["parse_error_count"]
            ):
                raise SessionCorruptError("incomplete session history during attachment mark")
            table = "gc_raw_assets" if row[4] else "asset_refs"
            return lookup(db, table, "asset_id", candidates, check)

    return retry_index_read(read, check)


def remember(
    index: BusinessIndex,
    session_id: str,
    version: SourceVersion,
    proof: tuple[int, ...] | None,
    marks: set[str],
    check: Callable[[], None],
) -> None:
    # Old journals may have no business index. Collection does not bootstrap one.
    path = index.path(session_id)
    if proof is None or not path.is_file():
        return
    try:
        with (
            index._locked(path.with_suffix(".lock"), check, timeout=0),
            closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)) as db,
        ):
            db.execute("BEGIN")
            with db:
                observed = db.execute("PRAGMA data_version").fetchone()[0]
                if (
                    db.execute(
                        "SELECT COUNT(*) FROM sqlite_schema WHERE type='table' AND name IN ('state','asset_refs')"
                    ).fetchone()[0]
                    != 2
                ):
                    return
                row = db.execute(
                    "SELECT version,metadata,diagnostics FROM state WHERE id=1"
                ).fetchone()
                if row is None or tuple(json.loads(row[0])) != version:
                    return
                if (
                    json.loads(row[1])["session_id"] != session_id
                    or json.loads(row[2])["parse_error_count"]
                ):
                    return
                raw_only = lookup(db, "asset_refs", "asset_id", None, check) != marks
            check()
            db.execute("BEGIN IMMEDIATE")
            with db:
                if db.execute("PRAGMA data_version").fetchone()[0] != observed:
                    return
                db.execute(
                    "CREATE TABLE IF NOT EXISTS gc_assets_state (version TEXT, proof TEXT, raw_only INTEGER)"
                )
                db.execute("CREATE TABLE IF NOT EXISTS gc_raw_assets (asset_id TEXT PRIMARY KEY)")
                for name, action, table in _PROOF_TRIGGERS:
                    db.execute(
                        f"CREATE TRIGGER IF NOT EXISTS {name} AFTER {action} ON {table} "
                        "BEGIN DELETE FROM gc_assets_state; END"
                    )
                db.execute("DELETE FROM gc_assets_state")
                db.execute("DELETE FROM gc_raw_assets")
                if raw_only:
                    # A legacy or projected index can omit fields of internal rollout records.
                    db.executemany(
                        "INSERT INTO gc_raw_assets VALUES(?)", ((asset,) for asset in marks)
                    )
                db.execute(
                    "INSERT INTO gc_assets_state VALUES(?,?,?)",
                    (row[0], json.dumps(proof), raw_only),
                )
    except AlreadyLocked:
        return
    except sqlite3.Error as exc:
        if not is_index_busy(exc):
            raise
