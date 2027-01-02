"""Read the frozen device-transfer tree without migrating or repairing it.

The desktop can still roll back prior to commit. Even after commit its restart
journal compares exact file digests until local work has been retired.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from ..changes import SessionRevisionStore
from ..errors import SessionPersistError
from ..metadata import _SELECT, SessionMetadataStore
from .database import _SOURCE, ManagementDatabase, _legacy


def _schema(db: sqlite3.Connection) -> list[tuple[str, str, str]]:
    return db.execute(
        "SELECT name,type,sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' ORDER BY name"
    ).fetchall()


def _check_database(owner: ManagementDatabase, db: sqlite3.Connection) -> None:
    # quick_check alone accepts an empty or unrelated SQLite database.
    # Derive the allowed tables from the same schema that creates them.
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.execute(_SOURCE)
        owner._initialize(reference, {})
        if _schema(db) != _schema(reference):
            raise SessionPersistError("会话管理库结构不符")
    if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise SessionPersistError("会话管理库完整性检查失败")


@contextmanager
def _frozen(owner: ManagementDatabase, *, verify: bool) -> Iterator[sqlite3.Connection | None]:
    try:
        path = owner.database_path
        if any(path.with_name(path.name + end).exists() for end in ("-journal", "-wal", "-shm")):
            raise SessionPersistError("会话管理库存在未结事务")
        if not path.exists():
            if owner._backup.exists():
                raise SessionPersistError("会话管理库缺失，不能从旧备份恢复")
            if not owner.path.exists():
                yield None
                return
            # Reuse the live migration checks, including the ownership of old
            # approval grants. Never publish files during a transfer.
            with closing(sqlite3.connect(":memory:")) as db:
                owner._initialize(db, _legacy(owner.path.read_bytes(), owner.kind))
                yield db
            return
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            if verify:
                _check_database(owner, db)
            if not owner._verified(db):
                raise SessionPersistError("会话管理库尚未完成切换")
            yield db
    except (sqlite3.Error, OSError, ValueError, OverflowError) as exc:
        raise SessionPersistError("无法核对迁移中的会话管理库") from exc


def validate_session_management(root: Path) -> None:
    """Validate an explicit import or its local rollback copy, never a normal session read."""
    metadata = SessionMetadataStore(root / "metadata.json")
    revision = SessionRevisionStore(root / "session-revisions.json")
    for owner in (metadata._db, revision._db):
        with _frozen(owner, verify=True) as db:
            if db is not None and owner is metadata._db:
                for row in db.execute(_SELECT):
                    metadata._decode(row)


def archived_for_transfer(root: Path, ids: Collection[str]) -> set[str]:
    """Look up retained queue targets together. A legacy JSON source is decoded once."""
    if not ids:
        return set()
    store = SessionMetadataStore(root / "metadata.json")
    with _frozen(store._db, verify=False) as db:
        if db is None:
            return set()
        return {sid for sid in ids if store._one(db, sid).archived_at is not None}
