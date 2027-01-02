"""Seek in either direction using one ascending (negative UTC time, id) key."""

from __future__ import annotations

import base64
import json
import sqlite3
from dataclasses import dataclass
from hashlib import sha256

from .storage import NavigationCorruptError, position

_Key = tuple[int, str]
_MAX_PAGE = 100


class DirectoryCursorError(LookupError):
    """The generation or requested anchor no longer belongs to this view."""


@dataclass(frozen=True)
class Slice:
    rows: list[sqlite3.Row]
    next_cursor: str | None
    prev_cursor: str | None
    total: int | None


def _encode(row: sqlite3.Row, generation: str, query: str, reverse: bool) -> str:
    payload = [generation, query, reverse, row["rank"], row["sid"]]
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode("ascii")


def _decode(token: str, generation: str, query: str) -> tuple[bool, _Key]:
    if not isinstance(token, str) or len(token) > 8192:
        raise ValueError("invalid session directory cursor")
    try:
        data = json.loads(base64.b64decode(token, altchars=b"-_", validate=True))
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid session directory cursor") from exc
    if not isinstance(data, list) or len(data) != 5:
        raise ValueError("invalid session directory cursor")
    epoch, binding, reverse, rank, sid = data
    if (
        not isinstance(epoch, str)
        or binding != query
        or type(reverse) is not bool
        or type(rank) is not int
        or not -(2**63) <= rank < 2**63
        or not isinstance(sid, str)
        or not sid
    ):
        raise ValueError("invalid session directory cursor")
    if epoch != generation:
        raise DirectoryCursorError("session directory generation changed")
    return reverse, (rank, sid)


def _total(db: sqlite3.Connection, scope: str) -> int:
    row = db.execute("SELECT active_total, archived_total FROM state WHERE id=1").fetchone()
    if row is None or not all(type(v) is int and v >= 0 for v in row):
        raise NavigationCorruptError("invalid session directory counts")
    active, archived = int(row[0]), int(row[1])
    if scope == "all":
        return active + archived
    return active if scope == "active" else archived


def read_page(
    db: sqlite3.Connection,
    scope: str,
    q: str,
    limit: int,
    cursor: str | None,
    around_id: str | None,
    ids: list[str] | None,
) -> Slice:
    if (
        scope not in ("active", "archived", "all")
        or type(limit) is not int
        or not 1 <= limit <= _MAX_PAGE
    ):
        raise ValueError("invalid session directory scope or page size")
    if cursor is not None and around_id is not None:
        raise ValueError("cannot seek both by cursor and by session id")
    if ids is not None:
        if len(ids) > _MAX_PAGE or any(not isinstance(sid, str) or not sid for sid in ids):
            raise ValueError("invalid session id filter")
        ids = sorted(set(ids))
    folded = q.strip().casefold()
    generation, _, _ = position(db)
    query = sha256(json.dumps([scope, folded, ids]).encode()).hexdigest()
    reverse, key = _decode(cursor, generation, query) if cursor is not None else (False, None)
    if ids == []:
        if around_id is not None:
            raise DirectoryCursorError("session outside query")
        return Slice([], None, None, 0)
    args: list[str | int] = []
    if ids is not None:
        # Outer VALUES pins the small side of this join. Even 100 missing
        # ids should cost 100 point probes, not an ordered scan to exhaustion.
        values = ",".join("(?)" for _ in ids)
        table = f"(VALUES {values}) CROSS JOIN entries ON sid=column1"
        args.extend(ids)
    else:
        table = "entries INDEXED BY " + ("by_activity" if scope == "all" else "by_scope")
    condition = "visible=1"
    if scope != "all":
        condition += " AND archived=?"
        args.append(int(scope == "archived"))
    if folded:
        condition += " AND instr(folded,?)>0"
        args.append(folded)
    total = _total(db, scope) if not folded and ids is None else None

    def seek(anchor: _Key | None, *, backwards: bool, size: int) -> list[sqlite3.Row]:
        order, compare = ("DESC", "<") if backwards else ("ASC", ">")
        where = condition
        params = args.copy()
        if anchor is not None:
            where += f" AND (rank,sid){compare}(?,?)"
            params.extend(anchor)
        return db.execute(
            f"SELECT entries.* FROM {table} WHERE {where} ORDER BY rank {order},sid {order} LIMIT ?",
            (*params, size),
        ).fetchall()

    if around_id is not None:
        # Resolve the anchor by primary key, never by traversing earlier pages.
        if ids is not None and around_id not in ids:
            raise DirectoryCursorError("session outside query")
        center = db.execute(
            f"SELECT * FROM entries WHERE sid=? AND {condition}",
            (around_id, *args[len(ids or ()) :]),
        ).fetchone()
        if center is None:
            raise DirectoryCursorError("session outside query")
        key = (center["rank"], center["sid"])
        before = seek(key, backwards=True, size=limit)
        after = seek(key, backwards=False, size=limit)
        # Fill from the opposite side near either end. One extra row on
        # each side is enough to determine both continuation flags.
        left = min(len(before), max(limit // 2, limit - 1 - len(after)))
        right = limit - left - 1
        rows = [*reversed(before[:left]), center, *after[:right]]
        has_prev, has_next = len(before) > left, len(after) > right
    else:
        page = seek(key, backwards=reverse, size=limit + 1)
        rows = page[:limit]
        has_prev, has_next = False, len(page) > limit
        if key and rows:
            # The opposite page, including the old anchor, may have gone
            # away during a concurrent move. Do not emit a phantom cursor.
            edge = (rows[0]["rank"], rows[0]["sid"])
            has_prev = bool(seek(edge, backwards=not reverse, size=1))
        if key is None and total is not None and len(page) != min(total, limit + 1):
            raise NavigationCorruptError("inconsistent directory page size")
        if reverse:
            rows.reverse()
            has_prev, has_next = has_next, has_prev
    return Slice(
        rows,
        _encode(rows[-1], generation, query, False) if has_next else None,
        _encode(rows[0], generation, query, True) if has_prev else None,
        total,
    )
