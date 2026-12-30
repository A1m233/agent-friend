"""Short-lived, already rendered ordinary replies and durable attempt receipts."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from ..content import OutboundTextFormat
from ..provider import OutboundSendResult
from ..reply_segments import ReplySegment
from ..state import IMBindingKey, IMSessionBinding

RESUME_SECONDS = 600


@dataclass(frozen=True)
class ReplyRoute:
    binding: IMSessionBinding
    run_id: str
    segment_id: str
    user_id: str
    reply_to: str

    @classmethod
    def from_segment(cls, segment: ReplySegment) -> ReplyRoute:
        target = segment.target
        return cls(
            target.binding,
            segment.run_id,
            segment.segment_id,
            target.message_id,
            target.event.message_id,
        )

    @property
    def key(self) -> str:
        # A repeated listener notification cannot create another plan.
        data = [
            asdict(self.binding.key),
            self.binding.session_id,
            self.binding.session_created_at.isoformat()
            if self.binding.session_created_at
            else None,
            self.binding.binding_id,
            self.run_id,
            self.segment_id,
            self.user_id,
            self.reply_to,
        ]
        return sha256(json.dumps(data).encode()).hexdigest()


@dataclass(frozen=True)
class ReplyPart:
    """A frozen wire body. Images stay references to retained session events."""

    text: str
    text_format: OutboundTextFormat
    source: str
    menu: bool = False
    span: tuple[int, int] | None = None
    sources: tuple[str, ...] = ()
    image: bool = False
    image_index: int | None = None

    @classmethod
    def parse(cls, raw: str) -> ReplyPart:
        fields = json.loads(raw)
        if fields.get("span") is not None:
            fields["span"] = tuple(fields["span"])
        fields["sources"] = tuple(fields["sources"])
        return cls(**fields)


@dataclass(frozen=True)
class PendingReply:
    route: ReplyRoute
    parts: tuple[tuple[int, ReplyPart], ...]


class ReplyStore:
    """The channel owns attempts. The session still owns execution and content."""

    def __init__(self, path: Path, *, now: Callable[[], float] = time.time):
        self.path = path
        self._now = now
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS replies(
                    id TEXT PRIMARY KEY, platform TEXT NOT NULL, account TEXT NOT NULL,
                    scope TEXT NOT NULL, chat TEXT NOT NULL, session TEXT NOT NULL,
                    created TEXT, binding TEXT NOT NULL, bound_at TEXT NOT NULL,
                    run_id TEXT NOT NULL, segment_id TEXT NOT NULL, user_id TEXT NOT NULL,
                    reply_to TEXT NOT NULL, expires REAL, ready INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS resume_replies ON replies(platform, account)
                    WHERE ready=1;
                CREATE INDEX IF NOT EXISTS expired_replies ON replies(expires)
                    WHERE ready=1;
                CREATE INDEX IF NOT EXISTS reply_origin ON replies(run_id, user_id);
                CREATE TABLE IF NOT EXISTS reply_parts(
                    reply_id TEXT NOT NULL REFERENCES replies(id), slot TEXT NOT NULL,
                    ordinal INTEGER, payload TEXT, state TEXT NOT NULL, error TEXT,
                    message_id TEXT, accepted_chars INTEGER,
                    PRIMARY KEY(reply_id, slot));
            """)
            self._expire(db)

    def _expire(self, db: sqlite3.Connection) -> None:
        # Retire stale payloads even if their account was subsequently unbound.
        rows = db.execute(
            "SELECT id FROM replies WHERE ready=1 AND expires<=? LIMIT 64", (self._now(),)
        ).fetchall()
        for row in rows:
            self._discard(db, row["id"], "expired")

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=1)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def begin(self, route: ReplyRoute) -> bool:
        binding = route.binding
        key = binding.key
        with self.connection() as db:
            self._expire(db)
            return (
                db.execute(
                    """INSERT INTO replies(
                    id,platform,account,scope,chat,session,created,binding,bound_at,
                    run_id,segment_id,user_id,reply_to)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
                    (
                        route.key,
                        key.im_type,
                        key.provider_bind_id,
                        key.chat_scope,
                        key.chat_id,
                        binding.session_id,
                        binding.session_created_at.isoformat()
                        if binding.session_created_at
                        else None,
                        binding.binding_id,
                        binding.updated_at.isoformat(),
                        route.run_id,
                        route.segment_id,
                        route.user_id,
                        route.reply_to,
                    ),
                ).rowcount
                == 1
            )

    def confirmed_reply(
        self, binding: IMSessionBinding, run_id: str, message_id: str, segment_id: str
    ) -> bool:
        """Require a completed text delivery to this exact bound input before restart."""
        with self.connection() as db:
            parts = db.execute(
                """SELECT ready, slot, state, accepted_chars FROM replies r
                   JOIN reply_parts p ON p.reply_id=r.id
                   WHERE run_id=? AND user_id=? AND segment_id=?
                     AND session=? AND binding=? AND bound_at=?
                     AND slot NOT LIKE 'progress:%'""",
                (
                    run_id,
                    message_id,
                    segment_id,
                    binding.session_id,
                    binding.binding_id,
                    binding.updated_at.isoformat(),
                ),
            ).fetchall()
        return all(
            not ready and state == "delivered" and not slot.endswith(":abort")
            for ready, slot, state, _ in parts
        ) and any(
            chars and (slot.startswith(("body:", "single:")) or slot.endswith(":finish"))
            for _, slot, _, chars in parts
        )

    def prepare(self, key: str, parts: list[ReplyPart]) -> None:
        """Freeze every body, including unsent bubbles, before attempting the first."""
        with self.connection() as db:
            db.executemany(
                """INSERT INTO reply_parts(reply_id,slot,ordinal,payload,state)
                    VALUES(?,?,?,?,'pending')""",
                [
                    (key, f"body:{n}", n, json.dumps(asdict(part), ensure_ascii=False))
                    for n, part in enumerate(parts)
                ],
            )
            db.execute(
                "UPDATE replies SET ready=1, expires=? WHERE id=?",
                (self._now() + RESUME_SECONDS, key),
            )

    def claim(self, key: str, slot: str, *, prepared: bool = False) -> bool:
        # Once claimed, even a crash before the HTTP response cannot grant another send.
        with self.connection() as db:
            if not prepared:
                return (
                    db.execute(
                        """INSERT INTO reply_parts(reply_id,slot,state,error)
                    VALUES(?,?,'unknown','attempt_unconfirmed')
                    ON CONFLICT(reply_id,slot) DO NOTHING""",
                        (key, slot),
                    ).rowcount
                    == 1
                )
            return (
                db.execute(
                    """UPDATE reply_parts SET state='unknown', error='attempt_unconfirmed',
                    payload=NULL WHERE reply_id=? AND slot=? AND state='pending'
                    AND EXISTS (SELECT 1 FROM replies WHERE id=? AND expires>?)""",
                    (key, slot, key, self._now()),
                ).rowcount
                == 1
            )

    def settle(self, key: str, slot: str, result: OutboundSendResult, chars: int = 0) -> None:
        with self.connection() as db:
            db.execute(
                """UPDATE reply_parts SET state=?,error=?,message_id=?,accepted_chars=?
                    WHERE reply_id=? AND slot=? AND state='unknown'
                    AND error='attempt_unconfirmed'""",
                (result.outcome, result.error_kind, result.provider_message_id, chars, key, slot),
            )
            if slot.startswith("body:"):
                db.execute(
                    """UPDATE replies SET ready=0 WHERE id=? AND NOT EXISTS(
                        SELECT 1 FROM reply_parts WHERE reply_id=? AND state='pending')""",
                    (key, key),
                )

    def discard(self, key: str, reason: str) -> None:
        with self.connection() as db:
            self._discard(db, key, reason)

    @staticmethod
    def _discard(db: sqlite3.Connection, key: str, reason: str) -> None:
        db.execute(
            """UPDATE reply_parts SET state='skipped',error=?,payload=NULL
                WHERE reply_id=? AND state='pending'""",
            (reason, key),
        )
        db.execute("UPDATE replies SET ready=0 WHERE id=?", (key,))

    def pending(self, platform: str, account: str) -> list[str]:
        with self.connection() as db:
            return [
                row[0]
                for row in db.execute(
                    """SELECT id FROM replies WHERE platform=? AND account=?
                   AND ready=1 ORDER BY rowid""",
                    (platform, account),
                )
            ]

    def resume(self, key: str) -> PendingReply | None:
        with self.connection() as db:
            row = db.execute("SELECT * FROM replies WHERE id=? AND ready=1", (key,)).fetchone()
            if row is None:
                return None
            items = db.execute(
                """SELECT * FROM reply_parts WHERE reply_id=? AND ordinal IS NOT NULL
                    ORDER BY ordinal""",
                (key,),
            ).fetchall()
        if row["expires"] <= self._now():
            self.discard(key, "expired")
            return None
        if not row["binding"] or not row["created"]:
            self.discard(key, "identity_unavailable")
            return None
        if not items or not any(item["state"] == "pending" for item in items):
            self.discard(key, "no_remaining_parts")
            return None
        if any(item["state"] not in ("delivered", "pending") for item in items):
            self.discard(key, "earlier_part_unconfirmed")
            return None
        binding = IMSessionBinding(
            IMBindingKey(row["platform"], row["account"], row["scope"], row["chat"]),
            row["session"],
            datetime.fromisoformat(row["bound_at"]),
            binding_id=row["binding"],
            session_created_at=datetime.fromisoformat(row["created"]),
        )
        route = ReplyRoute(
            binding, row["run_id"], row["segment_id"], row["user_id"], row["reply_to"]
        )
        if route.key != key:
            self.discard(key, "identity_conflict")
            return None
        return PendingReply(
            route,
            tuple(
                (item["ordinal"], ReplyPart.parse(item["payload"]))
                for item in items
                if item["state"] == "pending"
            ),
        )
