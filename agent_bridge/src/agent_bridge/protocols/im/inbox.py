"""Durable QQ intake before gateway progress. Session receipts remain authoritative."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from qqbot_agent_sdk.event_parser import EventParser

from .coalescing import (
    QQ_ATTACHMENT_TEXT_WINDOW_SECONDS,
    is_attachment_only_candidate,
    is_pure_text,
)
from .event import InboundEvent, platform_timestamp
from .state import IMBindingKey, IMSessionBinding

RECOVERY_SECONDS = 600
_RETENTION = 7 * 86400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner TEXT NOT NULL, chat TEXT NOT NULL,
    binding_id TEXT, session_id TEXT, session_created TEXT,
    arrived REAL NOT NULL, ready REAL NOT NULL, tick REAL NOT NULL, clock_id TEXT NOT NULL,
    phase TEXT NOT NULL, reason TEXT, pending INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS due ON batches(owner,id) WHERE pending=1;
CREATE INDEX IF NOT EXISTS collecting ON batches(owner,chat) WHERE phase='collecting';
CREATE INDEX IF NOT EXISTS settled ON batches(arrived) WHERE pending=0;
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY, source_key TEXT NOT NULL UNIQUE,
    batch INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    payload TEXT
);
CREATE INDEX IF NOT EXISTS members ON sources(batch,id);
PRAGMA user_version=1;
"""


def _key(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _created(binding: IMSessionBinding | None) -> str | None:
    return (
        binding.session_created_at.isoformat() if binding and binding.session_created_at else None
    )


@dataclass(frozen=True)
class MergeWindow:
    key: IMBindingKey
    seconds: float


@dataclass(frozen=True)
class Intake:
    id: int
    arrived: float
    key: IMBindingKey
    binding_id: str | None
    session_id: str | None
    created_at: str | None
    phase: str
    events: tuple[InboundEvent, ...]

    def matches(self, binding: IMSessionBinding | None) -> bool:
        if binding is None:
            return self.binding_id is None
        return (
            binding.key == self.key
            and binding.binding_id == self.binding_id
            and binding.session_id == self.session_id
            and _created(binding) == self.created_at
        )


class Inbox:
    """One journal per data root. Only the provider lease owner drains its partition."""

    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        window: float = QQ_ATTACHMENT_TEXT_WINDOW_SECONDS,
    ) -> None:
        self.path = path
        self.clock = clock
        self._tick = monotonic
        self._clock_id = uuid4().hex
        self._window = window
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                raise ValueError("unsupported IM inbox version")
            db.executescript(_SCHEMA)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def arrival(self) -> tuple[float, float]:
        return self.clock(), self._tick()

    def append(
        self,
        key: IMBindingKey,
        binding: IMSessionBinding | None,
        event: InboundEvent,
        *,
        arrival: tuple[float, float] | None = None,
    ) -> bool:
        """Commit before releasing the gateway. Return False for a replay."""
        if event.raw is None:
            raise ValueError("raw QQ dispatch required")
        payload = json.dumps([event.event_type, event.raw], ensure_ascii=False)
        now, tick = arrival or self.arrival()
        owner = _key(key.im_type, key.provider_bind_id)
        chat = _key(key.chat_scope, key.chat_id)
        source = _key(owner, chat, event.message_id or _key(payload))
        bid = binding.binding_id if binding else None
        sid = binding.session_id if binding else None
        # An old or malformed dispatch cannot join a valid batch after a rebind.
        sent = platform_timestamp(event)
        attributed = bool(binding and event.message_id and sent and sent >= binding.updated_at)
        attachment = attributed and is_attachment_only_candidate(event)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM sources WHERE source_key=?", (source,)).fetchone():
                return False
            previous = db.execute(
                "SELECT * FROM batches WHERE owner=? AND chat=? AND phase='collecting'",
                (owner, chat),
            ).fetchone()
            ready = now + self._window if attachment else now
            phase = "collecting" if attachment else "pending"
            group = None
            if previous:
                # Reopen never extends the silence window beyond its original deadline.
                recent = (
                    0 <= tick - previous["tick"] < self._window
                    if previous["clock_id"] == self._clock_id
                    else previous["arrived"] <= now < previous["ready"]
                )
                if (
                    recent
                    and previous["binding_id"] == bid
                    and previous["session_id"] == sid
                    and previous["session_created"] == _created(binding)
                    and attributed
                    and 0 <= now - previous["arrived"] < RECOVERY_SECONDS
                    and (attachment or is_pure_text(event))
                ):
                    group = previous["id"]
                    db.execute(
                        "UPDATE batches SET ready=?,tick=?,clock_id=?,phase=? WHERE id=?",
                        (ready, tick, self._clock_id, phase, group),
                    )
                else:
                    db.execute("UPDATE batches SET phase='pending' WHERE id=?", (previous["id"],))
            if group is None:
                group = db.execute(
                    "INSERT INTO batches(owner,chat,binding_id,session_id,session_created,"
                    "arrived,ready,tick,clock_id,phase) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        owner,
                        chat,
                        bid,
                        sid,
                        _created(binding),
                        now,
                        ready,
                        tick,
                        self._clock_id,
                        phase,
                    ),
                ).lastrowid
            db.execute(
                "INSERT INTO sources(source_key,batch,payload) VALUES(?,?,?)",
                (source, group, payload),
            )
            db.execute(
                "DELETE FROM batches WHERE id IN (SELECT id FROM batches WHERE pending=0 "
                "AND arrived<? ORDER BY arrived LIMIT 32)",
                (now - _RETENTION,),
            )
        return True

    def pending_for_update(self) -> bool:
        """Include offline, collecting and unconfirmed work, even after a restart."""
        with self._db() as db:
            row = db.execute("SELECT 1 FROM batches WHERE pending=1 LIMIT 1").fetchone()
            return row is not None

    def take(self, platform: str, account: str) -> Intake | MergeWindow | None:
        """Return a closed batch or time to the next boundary. Never wait under a lock."""
        owner = _key(platform, account)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM batches WHERE owner=? AND pending=1 ORDER BY id LIMIT 1", (owner,)
            ).fetchone()
            if row is None:
                return None
            waiting = 0.0
            if row["phase"] == "collecting":
                wait = (
                    self._window - (self._tick() - row["tick"])
                    if row["clock_id"] == self._clock_id
                    else row["ready"] - self.clock()
                )
                if 0 < wait <= self._window:
                    waiting = float(wait)
                else:
                    db.execute("UPDATE batches SET phase='pending' WHERE id=?", (row["id"],))
            payloads = db.execute(
                "SELECT payload FROM sources WHERE batch=? ORDER BY id LIMIT ?",
                (row["id"], 1 if waiting else -1),
            ).fetchall()
        events: list[InboundEvent] = []
        try:
            for payload in payloads:
                kind, raw = json.loads(payload[0])
                event = EventParser.parse(kind, raw)
                if event is None or _key(event.chat_scope, event.chat_id) != row["chat"]:
                    raise ValueError("invalid origin")
                events.append(event)
            if not events:
                raise ValueError("missing source")
        except (TypeError, ValueError, AttributeError, OverflowError):
            # A bad row must not pin every later event behind it.
            self.finish(row["id"], "invalid", "unreadable_source")
            raise ValueError("unreadable IM input quarantined") from None
        anchor = events[-1]
        key = IMBindingKey(platform, account, anchor.chat_scope, anchor.chat_id)
        if waiting:
            return MergeWindow(key, waiting)
        return Intake(
            row["id"],
            row["arrived"],
            key,
            row["binding_id"],
            row["session_id"],
            row["session_created"],
            row["phase"],
            tuple(events),
        )

    def before_submit(self, batch: int) -> None:
        self._advance(batch, "checking")

    def before_feedback(self, batch: int) -> None:
        self._advance(batch, "feedback")

    def claim_notice(self, batch: int) -> bool:
        """A transient status notice cannot retire the underlying user input."""
        with self._db() as db:
            return (
                db.execute(
                    "UPDATE batches SET reason='waiting_notice' WHERE id=? AND pending=1 "
                    "AND phase IN ('pending','checking') AND reason IS NULL",
                    (batch,),
                ).rowcount
                == 1
            )

    def _advance(self, batch: int, phase: str) -> None:
        with self._db() as db:
            result = db.execute(
                "UPDATE batches SET phase=? WHERE id=? AND pending=1", (phase, batch)
            )
            if not result.rowcount:
                raise RuntimeError("retired IM input")

    def finish(self, batch: int, phase: str, reason: str = "") -> None:
        with self._db() as db:
            db.execute("UPDATE sources SET payload=NULL WHERE batch=?", (batch,))
            db.execute(
                "UPDATE batches SET phase=?,reason=?,pending=0 WHERE id=? AND pending=1",
                (phase, reason, batch),
            )

    def retire(self, platform: str, account: str) -> None:
        """Erase transient payloads on explicit unbind, retaining only replay protection."""
        owner = _key(platform, account)
        with self._db() as db:
            db.execute(
                "UPDATE sources SET payload=NULL WHERE batch IN "
                "(SELECT id FROM batches WHERE owner=? AND pending=1)",
                (owner,),
            )
            db.execute(
                "UPDATE batches SET phase='unbound',pending=0 WHERE owner=? AND pending=1",
                (owner,),
            )
