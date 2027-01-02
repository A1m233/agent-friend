"""One short SQLite snapshot per directory operation, never a journal write lock."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from threading import local
from uuid import uuid4

from ..business_index.reads import is_index_corrupt

_VERSION = 3
_SCHEMA = (
    """CREATE TABLE state (
        id INTEGER PRIMARY KEY CHECK(id=1),
        generation TEXT NOT NULL,
        serial INTEGER NOT NULL,
        ready INTEGER NOT NULL,
        active_total INTEGER NOT NULL CHECK(active_total>=0),
        archived_total INTEGER NOT NULL CHECK(archived_total>=0)
    )""",
    """CREATE TABLE entries (
        sid TEXT PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        fingerprint TEXT,
        visible INTEGER NOT NULL,
        archived INTEGER NOT NULL,
        inner_world INTEGER NOT NULL,
        created INTEGER NOT NULL,
        rank INTEGER NOT NULL,
        folded TEXT NOT NULL,
        normalized TEXT NOT NULL,
        body TEXT NOT NULL
    )""",
    # Filtering must happen *before* the seek. Keep hidden rows available for
    # source reconciliation but entirely outside both navigation indexes.
    "CREATE INDEX by_scope ON entries(archived,rank,sid) WHERE visible=1",
    "CREATE INDEX by_activity ON entries(rank,sid) WHERE visible=1",
    "CREATE INDEX by_title ON entries(normalized,rank,sid) WHERE visible=1",
    "CREATE INDEX by_inner ON entries(created,sid) WHERE inner_world=1",
    "CREATE INDEX by_cli ON entries(rank,sid) WHERE visible=1 OR inner_world=1",
    "CREATE TABLE changes (serial INTEGER PRIMARY KEY, sid TEXT NOT NULL, visible INTEGER NOT NULL)",
    "CREATE TABLE pending (sid TEXT PRIMARY KEY)",
)


class NavigationCorruptError(sqlite3.DatabaseError):
    """The disposable directory needs to be rebuilt from its original sources."""


def _install(db: sqlite3.Connection) -> None:
    for sql in _SCHEMA:
        db.execute(sql)
    db.execute("INSERT INTO state VALUES(1,?,0,0,0,0)", (uuid4().hex,))
    db.execute(f"PRAGMA user_version={_VERSION}")


def _initialize(db: sqlite3.Connection) -> None:
    # Select the page size before the first write transaction. Small point
    # updates then journal fewer bytes without rewriting an existing database.
    db.execute("PRAGMA page_size=2048")
    # A second opener may have installed the schema while we waited for it.
    db.execute("BEGIN IMMEDIATE")
    if db.execute("PRAGMA user_version").fetchone()[0] == 0:
        if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            raise NavigationCorruptError("unknown directory schema")
        _install(db)
    db.commit()


def position(db: sqlite3.Connection) -> tuple[str, int, bool]:
    row = db.execute("SELECT generation,serial,ready FROM state WHERE id=1").fetchone()
    if (
        not row
        or not isinstance(row[0], str)
        or len(row[0]) != 32
        or not isinstance(row[1], int)
        or row[1] < 0
        or row[2] not in (0, 1)
    ):
        raise NavigationCorruptError("missing or invalid directory state")
    return row[0], row[1], bool(row[2])


def watermark(db: sqlite3.Connection) -> str:
    generation, serial, _ = position(db)
    return f"{generation}:{serial}"


class DirectoryStorage:
    def __init__(self, root: Path) -> None:
        self.path = root / ".navigation" / "index.sqlite3"
        self._batch = local()

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        current = getattr(self._batch, "db", None)
        if current is not None:
            yield current
            return
        if (
            self.path.parent.is_symlink()
            or self.path.parent.is_junction()
            or self.path.is_symlink()
        ):
            raise OSError("redirected session directory index")
        if not self.path.parent.exists():
            self.path.parent.mkdir(exist_ok=True, parents=True)
        try:
            with closing(sqlite3.connect(self.path, timeout=1, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA trusted_schema=OFF")
                # A disposable index can be reconstructed after a crash. Use
                # SQLite's ordinary rollback journal, with no persistent handles.
                db.execute("PRAGMA synchronous=NORMAL")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if not version:
                    _initialize(db)
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                if version != _VERSION:
                    raise NavigationCorruptError("unsupported directory schema")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
                db.commit()
        except sqlite3.Error as exc:
            if is_index_corrupt(exc) or str(exc).startswith(
                ("no such table:", "no such index:", "no such column:")
            ):
                raise NavigationCorruptError("damaged session directory index") from exc
            raise

    @contextmanager
    def bulk(self) -> Iterator[None]:
        if getattr(self._batch, "db", None) is not None:
            raise RuntimeError("nested directory transaction")
        with self.transaction(write=True) as db:
            self._batch.db = db
            try:
                yield
            finally:
                del self._batch.db

    def reset(self) -> str:
        """Called with the external maintenance guard, only for this projection."""
        if getattr(self._batch, "db", None) is not None:
            raise RuntimeError("cannot replace directory in a batch")
        if self.path.parent.is_symlink() or self.path.parent.is_junction():
            raise OSError("redirected session directory index")
        try:
            with self.transaction(write=True) as db:
                for table in ("state", "entries", "changes", "pending"):
                    db.execute(f"DROP TABLE IF EXISTS {table}")
                _install(db)
                return watermark(db)
        except NavigationCorruptError:
            # SQLite was unable to open or rewrite even the known tables.
            # A transient lock or other I/O failure must never reach this path.
            pass
        for suffix in ("-journal", "-wal", "-shm", ""):
            self.path.with_name(self.path.name + suffix).unlink(missing_ok=True)
        with self.transaction() as db:
            return watermark(db)
