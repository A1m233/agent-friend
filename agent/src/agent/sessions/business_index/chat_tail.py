"""A contiguous suffix of display history for journals without a complete index."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from hashlib import sha256
from uuid import uuid4

from ..continuation import ContinuationTarget
from ..events import ROLLOUT_EVENT_TYPES, Event
from ..query import CancelCheck, check_cancel
from ..read_views.checkpoint import MAX_BYTES, PageCheckpoint, decode_fingerprint
from ..read_views.display import display_event
from ..read_views.journal import HistoryWindow, epoch
from ..store_types import SourceVersion
from .pages import recovery_body
from .recovery import EXECUTION_START, TAIL_INDEXES, RecoveryCache, recover

_TURN = "kind IN ('user_message','user_input_received','system_trigger')"
_INPUT_POSITIONS = (
    "CREATE TABLE IF NOT EXISTS chat_tail_input_positions "
    "(pos INTEGER PRIMARY KEY, generation TEXT NOT NULL, message_id TEXT NOT NULL, UNIQUE(generation,message_id))"
)
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS chat_tail_state (id INTEGER PRIMARY KEY, epoch TEXT, floor INTEGER, read_only INTEGER, generation TEXT)",
    "CREATE TABLE IF NOT EXISTS chat_tail_rows (pos INTEGER PRIMARY KEY, generation TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, recovery TEXT)",
    "CREATE TABLE IF NOT EXISTS chat_tail_recovery_state (id INTEGER PRIMARY KEY CHECK(id=1), epoch TEXT NOT NULL, source_run_id TEXT, root_run_id TEXT, user_event TEXT)",
    "CREATE TABLE IF NOT EXISTS chat_tail_frontier (id INTEGER PRIMARY KEY CHECK(id=1),epoch TEXT NOT NULL,generation TEXT NOT NULL,floor INTEGER NOT NULL,token TEXT,carry BLOB,digest BLOB)",
    *TAIL_INDEXES,
    "CREATE INDEX IF NOT EXISTS chat_tail_order ON chat_tail_rows(generation,pos)",
    _INPUT_POSITIONS,
    f"CREATE INDEX IF NOT EXISTS chat_tail_turns ON chat_tail_rows(generation,pos) WHERE {_TURN}",
)


def _insert(db: sqlite3.Connection, generation: str, pos: int, event: Event) -> None:
    if event.type == "input_applied":
        # Only patch cached receipts. Older pages will discover the marker on
        # the cold journal path if that input has not been paged in yet.
        db.execute(_INPUT_POSITIONS)
        db.executemany(
            "UPDATE chat_tail_rows SET body=json_set(body,'$.meta.input_status','applied') "
            "WHERE generation=? AND pos=(SELECT pos FROM chat_tail_input_positions "
            "WHERE generation=? AND message_id=?)",
            ((generation, generation, uid) for uid in event.payload.get("message_ids", ())),
        )
        return
    if event.type == "user_input_received" or (
        event.type == "user_message" and "input_status" in event.meta
    ):
        db.execute(_INPUT_POSITIONS)
        db.execute(
            "INSERT OR REPLACE INTO chat_tail_input_positions VALUES (?,?,?)",
            (pos, generation, event.uuid),
        )
    if event.type not in ROLLOUT_EVENT_TYPES:
        db.execute(
            "INSERT OR REPLACE INTO chat_tail_rows VALUES (?,?,?,?,?)",
            (pos, generation, event.type, display_event(event).to_jsonl(), recovery_body(event)),
        )


def cache(
    db: sqlite3.Connection, window: HistoryWindow, before: str | None, check: CancelCheck
) -> None:
    for sql in _SCHEMA:
        db.execute(sql)
    # The raw reader verified the whole latest execution, even when that
    # execution starts before the first display page. Keep that proof across
    # process restarts, bound to the exact journal version. Appends change epoch.
    target = window.recovery
    db.execute(
        "INSERT OR REPLACE INTO chat_tail_recovery_state VALUES (1,?,?,?,?)",
        (
            window.history_epoch,
            target.source_run_id if target else None,
            target.root_run_id if target else None,
            recovery_body(target.user_event) if target else None,
        ),
    )
    state = db.execute("SELECT * FROM chat_tail_state WHERE id=1").fetchone()
    same = state is not None and state["epoch"] == window.history_epoch
    token = json.dumps(window.source_fingerprint) if window.source_fingerprint else None
    if same:
        prior = db.execute(
            "SELECT token FROM chat_tail_frontier WHERE id=1 AND epoch=? AND generation=?",
            (state["epoch"], state["generation"]),
        ).fetchone()
        if (prior["token"] if prior is not None else None) != token:
            # A same-length in-place change can retain the weak cursor epoch.
            # A preexisting suffix without this proof cannot be certified by
            # reading just one new page either.
            db.execute("DELETE FROM chat_tail_state")
            db.execute("DELETE FROM chat_tail_frontier")
            same = False
    floor = int(window.history_cursor.split(":")[1]) if window.history_cursor else 0
    if before and (not same or before != f"{window.history_epoch}:{state['floor']}"):
        return  # Never publish a disconnected range as a complete suffix.
    if same and floor >= state["floor"]:
        return
    generation = state["generation"] if same else uuid4().hex
    # Replacing a stale suffix must not synchronously erase every previously
    # visited page. Range probes on the generation index reclaim bounded batches.
    for operator in ("<", ">"):
        db.execute(
            f"DELETE FROM chat_tail_rows WHERE pos IN (SELECT pos FROM chat_tail_rows "
            f"WHERE generation {operator} ? LIMIT 64)",
            (generation,),
        )
        db.execute(
            f"DELETE FROM chat_tail_input_positions WHERE pos IN (SELECT pos FROM chat_tail_input_positions "
            f"WHERE generation {operator} ? LIMIT 64)",
            (generation,),
        )
    for pos, event in zip(window.positions, window.active_events, strict=True):
        check_cancel(check)
        _insert(db, generation, pos, event)
    db.execute(
        "INSERT OR REPLACE INTO chat_tail_state VALUES (1,?,?,?,?)",
        (window.history_epoch, floor, int(window.read_only), generation),
    )
    carry = window.checkpoint.encode() if window.checkpoint else None
    db.execute(
        "INSERT OR REPLACE INTO chat_tail_frontier VALUES (1,?,?,?,?,?,?)",
        (
            window.history_epoch,
            generation,
            floor,
            token,
            carry,
            sha256(carry).digest() if carry else None,
        ),
    )


def advance(
    db: sqlite3.Connection,
    before: SourceVersion,
    after: SourceVersion,
    events: Iterable[tuple[int, Event]],
) -> None:
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='chat_tail_state'").fetchone():
        return
    state = db.execute(
        "SELECT generation FROM chat_tail_state WHERE epoch=?", (epoch(before),)
    ).fetchone()
    if state is None:
        return
    for pos, event in events:
        if event.type == "turn_rewrite":
            # A rewrite can reactivate a different boundary. Rediscover the suffix on demand.
            db.execute("DELETE FROM chat_tail_state")
            return
        _insert(db, state[0], pos, event)
    db.execute("UPDATE chat_tail_state SET epoch=?", (epoch(after),))


class _IncompleteExecution(Exception):
    pass


def read(
    db: sqlite3.Connection,
    session_id: str,
    version: SourceVersion,
    *,
    turn_limit: int,
    before: str | None,
    history_epoch: str | None,
    cancel_check: CancelCheck,
    recovery_cache: RecoveryCache | None = None,
) -> HistoryWindow | PageCheckpoint | None:
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='chat_tail_state'").fetchone():
        return None
    current = epoch(version)
    state = db.execute("SELECT * FROM chat_tail_state WHERE epoch=?", (current,)).fetchone()
    if state is None:
        return None
    generation = state["generation"]
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='chat_tail_frontier'").fetchone():
        return None  # Pre-checkpoint cache. Re-establish its origin from the journal.
    proof = db.execute(
        "SELECT token,epoch FROM chat_tail_frontier WHERE id=1 AND generation=? AND floor=?",
        (generation, state["floor"]),
    ).fetchone()
    saved_token = decode_fingerprint(proof["token"]) if proof is not None else None
    if saved_token is None:
        return None
    # The writer can advance already materialized display rows on append.
    # Skipping any raw bytes beyond them needs proof for this exact epoch.
    token = saved_token if proof["epoch"] == current else None
    if turn_limit < 1:
        raise ValueError("turn_limit must be positive")
    if history_epoch is not None and history_epoch != current:
        raise ValueError("History changed; reload the latest page")
    end = version[2]
    if before:
        prefix, _, pos = before.partition(":")
        if prefix != current or not pos.isdigit() or not 0 < int(pos) < end:
            raise ValueError("history cursor is no longer available")
        end = int(pos)
        if end <= state["floor"]:
            if end == state["floor"] and token is not None:
                record = db.execute(
                    "SELECT carry,digest FROM chat_tail_frontier WHERE id=1 AND typeof(carry)='blob' AND length(carry)<=?",
                    (MAX_BYTES,),
                ).fetchone()
                if record is not None and sha256(record["carry"]).digest() == record["digest"]:
                    return PageCheckpoint.decode(current, end, token, record["carry"])
            return None
        if not db.execute(
            f"SELECT 1 FROM chat_tail_rows WHERE pos=? AND generation=? AND {_TURN}",
            (end, generation),
        ).fetchone():
            raise ValueError("history cursor must point to a complete turn boundary")
    starts = db.execute(
        f"SELECT pos FROM chat_tail_rows WHERE generation=? AND {_TURN} AND pos<? ORDER BY pos DESC LIMIT ?",
        (generation, end, turn_limit + 1),
    ).fetchall()
    if state["floor"] and len(starts) < turn_limit:
        return None
    more = len(starts) > turn_limit or bool(state["floor"])
    start = starts[turn_limit - 1][0] if more else 0
    events = []
    for row in db.execute(
        "SELECT body FROM chat_tail_rows WHERE generation=? AND pos>=? AND pos<? ORDER BY pos",
        (generation, start, end),
    ):
        check_cancel(cancel_check)
        events.append(Event.from_jsonl(row[0]))

    def resolve() -> ContinuationTarget | None:
        if db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='chat_tail_recovery_state'"
        ).fetchone():
            known = db.execute(
                "SELECT source_run_id,root_run_id,user_event FROM chat_tail_recovery_state WHERE id=1 AND epoch=?",
                (current,),
            ).fetchone()
            if known is not None:
                if known["user_event"] is None:
                    return None
                return ContinuationTarget(
                    known["source_run_id"],
                    known["root_run_id"],
                    Event.from_jsonl(known["user_event"]),
                )
        latest = db.execute(
            f"SELECT pos,kind FROM chat_tail_rows WHERE generation=? AND {EXECUTION_START} ORDER BY pos DESC LIMIT 1",
            (generation,),
        ).fetchone()
        if latest is None:
            if state["floor"]:
                raise _IncompleteExecution
            return None
        if latest["kind"] == "system_trigger":
            return None
        return recover(db, tail_generation=generation, start=latest["pos"], check=cancel_check)

    try:
        recovery = (
            recovery_cache.read((f"tail-{generation}", session_id), version, resolve)
            if recovery_cache is not None
            else resolve()
        )
    except _IncompleteExecution:
        # The index has not covered the start of this task. The journal reader
        # can extend the suffix, after which the same version may be sufficient.
        return None
    check_cancel(cancel_check)
    return HistoryWindow(
        session_id,
        tuple(events),
        f"{current}:{start}" if more else None,
        current,
        recovery,
        bool(state["read_only"]),
        source_fingerprint=token,
    )
