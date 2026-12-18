"""Keep attachment ownership with the SQLite rows that publish it."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

_BATCH = 64


@dataclass(frozen=True)
class ReferenceSource:
    # Identifiers and eligibility expressions are constant declarations in the owning store.
    table: str
    key: str
    body: str
    options: str
    condition: str = "1"
    condition_columns: tuple[str, ...] = ()

    @property
    def index(self) -> str:
        return self.table + "_asset_owners"

    def live(self, prefix: str) -> str:
        return self.condition.format(p=prefix)

    def attachments(self, body: str) -> str:
        """Missing options are empty. An invalid shape emits a NULL uncertainty marker."""
        loc = self.options + ".attachments"
        return f"""CASE
            WHEN NOT json_valid({body}) THEN '[null]'
            WHEN json_type({body}) != 'object' THEN '[null]'
            WHEN json_type({body},'{self.options}') != 'object' THEN '[null]'
            WHEN json_type({body},'{loc}') IS NULL THEN '[]'
            WHEN json_type({body},'{loc}') != 'array' THEN '[null]'
            ELSE json_extract({body},'{loc}') END"""

    def _installed(self, conn: sqlite3.Connection) -> bool:
        names = [
            self.index + suffix
            for suffix in ("", "_asset", "_backfill", "_insert", "_delete", "_change")
        ]
        if self.condition_columns:
            names.append(self.index + "_status")
        existing = conn.execute(
            f"SELECT COUNT(*) FROM sqlite_schema WHERE name IN ({','.join('?' for _ in names)})",
            names,
        ).fetchone()[0]
        if existing not in (0, len(names)):
            raise sqlite3.DatabaseError("incomplete attachment reference index for " + self.table)
        return int(existing) == len(names)

    def install(self, conn: sqlite3.Connection) -> None:
        if self._installed(conn):
            return
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            if self._installed(conn):
                return
            conn.execute(
                f"CREATE TABLE {self.index} (owner TEXT NOT NULL, asset TEXT, PRIMARY KEY(owner,asset))"
            )
            conn.execute(f"CREATE INDEX {self.index}_asset ON {self.index}(asset)")
            conn.execute(
                f"CREATE TABLE {self.index}_backfill (id INTEGER PRIMARY KEY CHECK(id=1), cursor TEXT)"
            )
            conn.execute(f"INSERT INTO {self.index}_backfill VALUES(1,NULL)")
            insert = (
                f"INSERT OR IGNORE INTO {self.index} SELECT NEW.{self.key}, {_ASSET} "
                f"FROM json_each({self.attachments('NEW.' + self.body)}) j "
                f"WHERE {self.live('NEW.')};"
            )
            delete = f"DELETE FROM {self.index} WHERE owner=OLD.{self.key};"
            changed = (
                f"OLD.{self.key} IS NOT NEW.{self.key} OR OLD.{self.body} IS NOT NEW.{self.body}"
            )
            for name, transition, when, statements in (
                ("insert", "INSERT", "", insert),
                ("delete", "DELETE", "", delete),
                ("change", f"UPDATE OF {self.key},{self.body}", "WHEN " + changed, delete + insert),
            ):
                conn.execute(
                    f"CREATE TRIGGER {self.index}_{name} AFTER {transition} ON {self.table} "
                    f"{when} BEGIN {statements} END"
                )
            if self.condition_columns:
                conn.execute(
                    f"CREATE TRIGGER {self.index}_status AFTER UPDATE OF {','.join(self.condition_columns)} ON {self.table} "
                    f"WHEN ({self.live('OLD.')}) != ({self.live('NEW.')}) AND NOT ({changed}) "
                    f"BEGIN {delete}{insert} END"
                )

    def backfill(self, conn: sqlite3.Connection, check: Callable[[], None]) -> None:
        """Read and decode a stable batch before taking the write lock to publish it."""
        conflicts = 0
        while True:
            check()
            conn.execute("BEGIN")
            with conn:
                progress = conn.execute(f"SELECT cursor FROM {self.index}_backfill").fetchone()
                if progress is None:
                    return
                observed = conn.execute("PRAGMA data_version").fetchone()[0]
                cursor = progress[0]
                start = f"WHERE {self.key}>?" if cursor is not None else ""
                # The outer join also yields the ID of a source with zero attachments.
                rows = conn.execute(
                    f"SELECT s.owner,j.key,{_ASSET} FROM "
                    f"(SELECT {self.key} AS owner,{self.body} AS body,{self.live('')} AS live "
                    f" FROM {self.table} {start} ORDER BY {self.key} LIMIT ?) s "
                    f"LEFT JOIN json_each(CASE WHEN s.live THEN {self.attachments('s.body')} "
                    "ELSE '[]' END) j",
                    (cursor, _BATCH) if cursor is not None else (_BATCH,),
                ).fetchall()
            if any(not isinstance(owner, str) for owner, _, _ in rows):
                raise ValueError("invalid attachment owner")
            check()
            conn.execute("BEGIN IMMEDIATE")
            with conn:
                if conn.execute("PRAGMA data_version").fetchone()[0] != observed:
                    conflicts += 1
                    if conflicts >= 3:
                        raise RuntimeError(
                            "attachment reference backfill changed during collection"
                        )
                    continue
                conflicts = 0
                if not rows:
                    conn.execute(f"DELETE FROM {self.index}_backfill")
                    return
                conn.executemany(
                    f"INSERT OR IGNORE INTO {self.index} VALUES(?,?)",
                    ((owner, asset) for owner, ordinal, asset in rows if ordinal is not None),
                )
                conn.execute(
                    f"UPDATE {self.index}_backfill SET cursor=?",
                    (max(owner for owner, _, _ in rows),),
                )

    def references(
        self,
        conn: sqlite3.Connection,
        candidates: set[str] | None,
        check: Callable[[], None],
    ) -> set[str]:
        # This connection belongs solely to the collector. A contended sweep can
        # retry on the next pass without blocking foreground attachment admission.
        conn.execute("PRAGMA busy_timeout=50")
        self.install(conn)
        self.backfill(conn, check)
        conn.execute("BEGIN")
        with conn:
            if conn.execute(f"SELECT 1 FROM {self.index} WHERE asset IS NULL LIMIT 1").fetchone():
                raise ValueError("invalid attachment ownership in " + self.table)
            return lookup(conn, self.index, "asset", candidates, check)


_ASSET = """CASE WHEN j.type='object' THEN
    CASE WHEN json_type(j.value,'$.asset_id')='text' THEN json_extract(j.value,'$.asset_id') END
END"""


def retained_assets(path: Path, sources: tuple[ReferenceSource, ...]) -> set[str]:
    """Inspect local ledgers while maintenance owns the data root.

    Do not open a normal business store or install/backfill an index during
    maintenance. Read the authoritative rows, with exactly the GC eligibility
    and JSON rules. Missing files are normal on a fresh installation.
    """
    try:
        path.lstat()
    except FileNotFoundError:
        return set()
    if not path.is_file() or path.is_symlink():
        raise ValueError("invalid attachment ledger")
    ids: set[str] = set()
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("BEGIN")
        for source in sources:
            rows = conn.execute(
                f"SELECT {_ASSET} FROM {source.table} s, "
                f"json_each({source.attachments('s.' + source.body)}) j "
                f"WHERE {source.live('s.')}"
            )
            for (asset,) in rows:
                if not isinstance(asset, str):
                    raise ValueError("invalid attachment ownership in " + source.table)
                ids.add(asset)
    return ids


def lookup(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    candidates: set[str] | None,
    check: Callable[[], None],
) -> set[str]:
    select = f"SELECT DISTINCT {column} FROM {table}"
    if candidates is None:
        result = set()
        for (asset,) in conn.execute(select):
            check()
            result.add(asset)
        return result
    ids = tuple(candidates)
    found: set[str] = set()
    for start in range(0, len(ids), 400):
        check()
        batch = ids[start : start + 400]
        rows = conn.execute(
            "WITH candidates(id) AS (VALUES " + ",".join("(?)" for _ in batch) + ") "
            f"SELECT id FROM candidates WHERE EXISTS (SELECT 1 FROM {table} AS source WHERE source.{column}=candidates.id)",
            batch,
        )
        found.update(row[0] for row in rows)
    return found
