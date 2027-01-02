"""The disposable, per-session navigation projection and its bounded change feed.

Only display facts belong here. In particular an approval mode in a summary is
never consulted for authorization. All reads, including their resume position,
come from a single SQLite snapshot.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from ..catalog import normalize_session_title
from ..store import SessionSummary
from .paging import DirectoryCursorError, read_page
from .storage import DirectoryStorage, NavigationCorruptError, position, watermark

__all__ = [
    "DirectoryChanges",
    "DirectoryCursorError",
    "DirectoryEntry",
    "DirectoryPage",
    "NavigationCorruptError",
    "NavigationIndex",
]

_RETENTION = 2048
_CHANGE_LIMIT = 100
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True)
class DirectoryPage:
    items: list[SessionSummary]
    next_cursor: str | None
    prev_cursor: str | None
    watermark: str
    total: int | None


@dataclass(frozen=True)
class DirectoryChanges:
    watermark: str
    reset: bool
    items: list[SessionSummary]
    removed: list[str]


@dataclass(frozen=True)
class DirectoryEntry:
    summary: SessionSummary
    path: Path
    fingerprint: list[int] | None


def _micros(value: datetime) -> int:
    delta = (value if value.tzinfo else value.replace(tzinfo=UTC)) - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _visible(summary: SessionSummary) -> bool:
    return summary.origin_kind not in ("inner_world", "scheduled_task")


def _counts(summary: SessionSummary | None) -> tuple[int, int]:
    if summary is None or not _visible(summary):
        return 0, 0
    return (1, 0) if summary.archived_at is None else (0, 1)


def _summary(row: sqlite3.Row) -> SessionSummary:
    try:
        fields = json.loads(row["body"])
        for key in ("created_at", "updated_at", "archived_at"):
            if fields[key] is not None:
                fields[key] = datetime.fromisoformat(fields[key])
        item = SessionSummary(**fields)
        if (
            item.session_id != row["sid"]
            or item.approval_mode != "per_request"
            or item.approval_mode_version != 0
            or _visible(item) != row["visible"]
            or (item.origin_kind == "inner_world") != row["inner_world"]
            or (item.archived_at is not None) != row["archived"]
            or item.title.casefold() != row["folded"]
            or normalize_session_title(item.title) != row["normalized"]
            or -_micros(item.updated_at) != row["rank"]
            or _micros(item.created_at) != row["created"]
        ):
            raise ValueError("inconsistent directory record")
        return item
    except (TypeError, LookupError, AttributeError, ValueError, RecursionError) as exc:
        raise NavigationCorruptError("invalid session directory record") from exc


def _record_change(
    db: sqlite3.Connection,
    sid: str,
    previous: SessionSummary | None,
    current: SessionSummary | None,
) -> str | None:
    db.execute("DELETE FROM pending WHERE sid=?", (sid,))
    old_active, old_archived = _counts(previous)
    active, archived = _counts(current)
    if not (old_active or old_archived or active or archived):
        return None
    # Model configuration is fetched explicitly. File evidence and changes
    # to that configuration alone do not invalidate a list of display rows.
    if (
        previous
        and current
        and previous
        == replace(current, model=previous.model, reasoning_preset=previous.reasoning_preset)
    ):
        return None
    generation, serial, _ = position(db)
    serial += 1
    db.execute(
        "UPDATE state SET serial=?,active_total=active_total+?,archived_total=archived_total+? WHERE id=1",
        (serial, active - old_active, archived - old_archived),
    )
    db.execute("INSERT INTO changes VALUES(?,?,?)", (serial, sid, active + archived))
    if serial > _RETENTION:
        db.execute("DELETE FROM changes WHERE serial=?", (serial - _RETENTION,))
    return f"{generation}:{serial}"


class NavigationIndex(DirectoryStorage):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.root = root

    def ready(self) -> bool:
        with self.transaction() as db:
            return position(db)[2]

    def set_ready(self, value: bool = True) -> None:
        with self.transaction(write=True) as db:
            if not db.execute("UPDATE state SET ready=? WHERE id=1", (value,)).rowcount:
                raise NavigationCorruptError("missing session directory state")

    def watermark(self) -> str:
        with self.transaction() as db:
            return watermark(db)

    def mark_pending(self, sid: str) -> None:
        with self.transaction(write=True) as db:
            db.execute("INSERT OR IGNORE INTO pending VALUES(?)", (sid,))

    def pending(self, limit: int = 100) -> list[str]:
        with self.transaction() as db:
            return [
                row[0]
                for row in db.execute("SELECT sid FROM pending ORDER BY rowid LIMIT ?", (limit,))
            ]

    def _name(self, path: Path) -> str:
        if path.parent != self.root or path.suffix.lower() != ".jsonl":
            raise ValueError("invalid session journal path")
        return path.name

    def _entry(self, row: sqlite3.Row) -> DirectoryEntry:
        try:
            path = self.root / row["name"]
            if self._name(path) != row["name"]:
                raise ValueError("invalid directory path")
            token = json.loads(row["fingerprint"]) if row["fingerprint"] is not None else None
            if token is not None and (
                not isinstance(token, list) or any(type(v) is not int for v in token)
            ):
                raise ValueError("invalid directory fingerprint")
            return DirectoryEntry(_summary(row), path, token)
        except (TypeError, LookupError, ValueError, RecursionError) as exc:
            raise NavigationCorruptError("invalid directory locator") from exc

    def lookup(self, sid: str) -> DirectoryEntry | None:
        with self.transaction() as db:
            row = db.execute("SELECT * FROM entries WHERE sid=?", (sid,)).fetchone()
            return self._entry(row) if row else None

    def lookup_path(self, path: Path) -> DirectoryEntry | None:
        with self.transaction() as db:
            row = db.execute("SELECT * FROM entries WHERE name=?", (self._name(path),)).fetchone()
            return self._entry(row) if row else None

    def entries(self) -> list[DirectoryEntry]:
        """Explicit full reconciliation only."""
        with self.transaction() as db:
            return [self._entry(row) for row in db.execute("SELECT * FROM entries")]

    def iter_visible(self) -> Iterator[list[SessionSummary]]:
        """Snapshot for explicit cross-archive search. Do not await I/O between batches."""
        with self.transaction() as db:
            cursor = db.execute(
                "SELECT * FROM entries INDEXED BY by_activity WHERE visible=1 ORDER BY rank,sid"
            )
            while batch := cursor.fetchmany(_CHANGE_LIMIT):
                yield [_summary(row) for row in batch]

    def exact_title(self, query: str) -> list[SessionSummary]:
        """Resolve the catalog's strongest match in a single, bounded snapshot."""
        title = normalize_session_title(query)
        if not title:
            return []
        with self.transaction() as db:
            rows = db.execute(
                "SELECT * FROM entries INDEXED BY by_title WHERE visible=1 AND normalized=? "
                "ORDER BY rank,sid LIMIT 5",
                (title,),
            )
            return [_summary(row) for row in rows]

    def oldest_inner_id(self) -> str | None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT sid FROM entries WHERE inner_world=1 ORDER BY created,sid LIMIT 1"
            ).fetchone()
            return str(row[0]) if row else None

    def latest_non_scheduled_id(self) -> str | None:
        with self.transaction() as db:
            row = db.execute(
                "SELECT sid FROM entries INDEXED BY by_cli WHERE visible=1 OR inner_world=1 "
                "ORDER BY rank,sid LIMIT 1"
            ).fetchone()
            return str(row[0]) if row else None

    def upsert(
        self, summary: SessionSummary, path: Path, fingerprint: list[int] | None
    ) -> str | None:
        # The management store is the only owner of permissions. No permission
        # or approval version is copied to the disposable directory or its feed.
        if summary.approval_mode != "per_request" or summary.approval_mode_version:
            summary = replace(summary, approval_mode="per_request", approval_mode_version=0)
        sid, name = summary.session_id, self._name(path)
        token = json.dumps(fingerprint) if fingerprint is not None else None
        with self.transaction(write=True) as db:
            row = db.execute("SELECT * FROM entries WHERE sid=?", (sid,)).fetchone()
            previous = _summary(row) if row else None
            if row and previous == summary and row["name"] == name:
                if token != row["fingerprint"]:
                    db.execute("UPDATE entries SET fingerprint=? WHERE sid=?", (token, sid))
            else:
                fields = vars(summary).copy()
                del fields["approval_mode"], fields["approval_mode_version"]
                db.execute(
                    """INSERT INTO entries
                    (sid,name,fingerprint,visible,archived,inner_world,created,rank,folded,normalized,body)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(sid) DO UPDATE SET
                    name=excluded.name, fingerprint=excluded.fingerprint,
                    visible=excluded.visible, archived=excluded.archived,
                    inner_world=excluded.inner_world, created=excluded.created,
                    rank=excluded.rank, folded=excluded.folded,
                    normalized=excluded.normalized, body=excluded.body""",
                    (
                        sid,
                        name,
                        token,
                        _visible(summary),
                        summary.archived_at is not None,
                        summary.origin_kind == "inner_world",
                        _micros(summary.created_at),
                        -_micros(summary.updated_at),
                        summary.title.casefold(),
                        normalize_session_title(summary.title),
                        json.dumps(fields, default=datetime.isoformat, ensure_ascii=False),
                    ),
                )
            return _record_change(db, sid, previous, summary)

    def remove(self, sid: str) -> str | None:
        with self.transaction(write=True) as db:
            row = db.execute("SELECT * FROM entries WHERE sid=?", (sid,)).fetchone()
            db.execute("DELETE FROM entries WHERE sid=?", (sid,))
            return _record_change(db, sid, _summary(row) if row else None, None)

    def page(
        self,
        *,
        scope: str = "active",
        q: str = "",
        limit: int = 50,
        cursor: str | None = None,
        around_id: str | None = None,
        ids: list[str] | None = None,
    ) -> DirectoryPage:
        with self.transaction() as db:
            page = read_page(db, scope, q, limit, cursor, around_id, ids)
            return DirectoryPage(
                [_summary(row) for row in page.rows],
                page.next_cursor,
                page.prev_cursor,
                watermark(db),
                page.total,
            )

    def changes(self, after: str) -> DirectoryChanges:
        with self.transaction() as db:
            generation, serial, _ = position(db)
            current = f"{generation}:{serial}"
            reset = DirectoryChanges(current, True, [], [])
            epoch, _, raw = after.partition(":")
            if epoch != generation or len(raw) > 19 or not raw.isascii() or not raw.isdecimal():
                return reset
            since = int(raw)
            if since > serial or serial - since > _RETENTION:
                return reset
            touched: dict[str, bool] = {}
            seen = since
            for seq, sid, visible in db.execute(
                "SELECT serial,sid,visible FROM changes WHERE serial>? ORDER BY serial LIMIT ?",
                (since, _RETENTION),
            ):
                seen += 1
                touched[sid] = bool(visible)
                if seq != seen or len(touched) > _CHANGE_LIMIT:
                    return reset
            if seen != serial:
                return reset
            if not touched:
                return DirectoryChanges(current, False, [], [])
            page = read_page(db, "all", "", _CHANGE_LIMIT, None, None, list(touched))
            rows = [_summary(row) for row in page.rows]
            if {i.session_id for i in rows} != {sid for sid in touched if touched[sid]}:
                raise NavigationCorruptError("directory change references inconsistent rows")
            return DirectoryChanges(
                current, False, rows, [sid for sid in touched if not touched[sid]]
            )
