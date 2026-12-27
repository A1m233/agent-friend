"""Durable prepared-message outbox, independent of model execution."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from agent.attachments.reference_index import ReferenceSource

_DELIVERY_REFS = ReferenceSource(
    "deliveries",
    "delivery_id",
    "request_json",
    "$",
    "({p}conversation_state='queued' OR {p}im_state IN ('pending','sending'))",
    ("conversation_state", "im_state"),
)

logger = logging.getLogger(__name__)


class SessionDeliveryStore:
    attachment_sources = (_DELIVERY_REFS,)

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
                delivery_id TEXT PRIMARY KEY, operation_key TEXT UNIQUE NOT NULL,
                fingerprint TEXT UNIQUE NOT NULL, request_json TEXT NOT NULL,
                conversation_state TEXT NOT NULL DEFAULT 'queued',
                im_state TEXT NOT NULL, message_id TEXT, provider_receipt TEXT,
                error TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL)""")
            # Keep a receipt after a conversation is forgotten, without retaining
            # any message, destination or session identity for that event.
            db.execute("""CREATE TABLE IF NOT EXISTS app_update_notices (
                event_id TEXT PRIMARY KEY, delivery_id TEXT UNIQUE NOT NULL,
                committed INTEGER NOT NULL DEFAULT 0)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(deliveries)")}
            if "feedback_state" not in columns:
                db.execute(
                    "ALTER TABLE deliveries ADD COLUMN feedback_state TEXT NOT NULL DEFAULT 'none'"
                )
            if "updated_at" not in columns:
                db.execute("ALTER TABLE deliveries ADD COLUMN updated_at TEXT")
            if "receipt_order" not in columns:
                db.execute("ALTER TABLE deliveries ADD COLUMN receipt_order INTEGER")
                db.execute(
                    "UPDATE deliveries SET receipt_order=rowid WHERE conversation_state='committed'"
                )
                db.execute(
                    "CREATE UNIQUE INDEX delivery_receipt_order ON deliveries(receipt_order)"
                )
            # Keep the accepted route separate from the caller's request fingerprint.
            # Never backfill it from the account that happens to be online at upgrade.
            if "im_binding_id" not in columns:
                db.execute("ALTER TABLE deliveries ADD COLUMN im_binding_id TEXT")
            if "target_created_at" not in columns:
                db.execute("ALTER TABLE deliveries ADD COLUMN target_created_at TEXT")
            db.execute(
                "CREATE INDEX IF NOT EXISTS delivery_queued ON deliveries(conversation_state) "
                "WHERE conversation_state='queued'"
            )
            db.execute("CREATE INDEX IF NOT EXISTS delivery_im_state ON deliveries(im_state)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS delivery_feedback ON deliveries(created_at) "
                "WHERE feedback_state='pending'"
            )
            db.execute(
                "UPDATE deliveries SET im_state='unknown',error='interrupted_send', "
                "feedback_state=CASE WHEN conversation_state='queued' THEN 'none' ELSE 'pending' END, "
                "updated_at=? WHERE im_state='sending'",
                (datetime.now(UTC).isoformat(),),
            )

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def referenced_assets(
        self, candidates: set[str] | None = None, *, check: Callable[[], None] = lambda: None
    ) -> set[str]:
        with self.connection() as db:
            return _DELIVERY_REFS.references(db, candidates, check)

    @staticmethod
    def _notice_claimed(db: sqlite3.Connection, event_id: str) -> bool:
        # Only a journal receipt consumes the event. A cancelled, expired or
        # deleted pending delivery can be replaced on a later authorised wake.
        return (
            db.execute(
                """SELECT 1 FROM app_update_notices n
                   LEFT JOIN deliveries d ON d.delivery_id=n.delivery_id
                   WHERE n.event_id=? AND (n.committed=1 OR d.conversation_state='queued')""",
                (event_id,),
            ).fetchone()
            is not None
        )

    def pending_notice_ids(self, event_ids: list[str]) -> list[str]:
        with self.connection() as db:
            return [key for key in event_ids if not self._notice_claimed(db, key)]

    def active_notice_deliveries(self) -> list[dict[str, Any]]:
        with self.connection() as db:
            return [
                self._decode(row)
                for row in db.execute(
                    """SELECT d.* FROM app_update_notices n
                       JOIN deliveries d ON d.delivery_id=n.delivery_id
                       WHERE d.conversation_state='queued' OR d.im_state IN ('pending','sending')"""
                )
            ]

    def submit(
        self,
        operation_key: str,
        request: dict[str, Any],
        *,
        ttl_seconds: int = 1800,
        im_binding_id: str | None = None,
        target_created_at: datetime | None = None,
    ) -> dict[str, Any]:
        raw = json.dumps(request, ensure_ascii=False, sort_keys=True)
        fingerprint = hashlib.sha256(raw.encode()).hexdigest()
        now = datetime.now(UTC)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM deliveries WHERE operation_key=? OR fingerprint=?",
                (operation_key, fingerprint),
            ).fetchone()
            if existing:
                saved = json.loads(existing["request_json"])
                # A replay of an automatic delivery keeps the recipient pinned at acceptance.
                if request.get("auto_qq") and saved.get("auto_qq"):
                    saved["destination_id"] = request.get("destination_id")
                if saved.get("first_contact") and request.get("first_contact"):
                    saved["target_session_id"] = request["target_session_id"]
                if saved != request:
                    raise ValueError("delivery_operation_conflict")
                return self._decode(existing)
            delivery_id = str(uuid4())
            if "update_event_id" in request:
                event_id = request["update_event_id"]
                if self._notice_claimed(db, event_id):
                    raise ValueError("update_event_claimed")
                db.execute(
                    """INSERT INTO app_update_notices(event_id,delivery_id) VALUES(?,?)
                       ON CONFLICT(event_id) DO UPDATE SET delivery_id=excluded.delivery_id""",
                    (event_id, delivery_id),
                )
            db.execute(
                """INSERT INTO deliveries (delivery_id,operation_key,fingerprint,request_json,
                   im_state,created_at,expires_at,im_binding_id,target_created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    delivery_id,
                    operation_key,
                    fingerprint,
                    raw,
                    "pending" if request.get("destination_id") else "not_requested",
                    now.isoformat(),
                    (now + timedelta(seconds=ttl_seconds)).isoformat(),
                    im_binding_id,
                    target_created_at.isoformat() if target_created_at else None,
                ),
            )
        return self.get(delivery_id)

    @staticmethod
    def _decode(row: sqlite3.Row, *, include_identity: bool = False) -> dict[str, Any]:
        result = dict(row)
        result["request"] = json.loads(result.pop("request_json"))
        if not include_identity:
            # The public receipt and the model's recent delivery view use this projection.
            result.pop("im_binding_id")
            result.pop("target_created_at")
        return result

    def for_message(self, session_id: str, message_id: str) -> list[dict[str, Any]]:
        with self.connection() as db:
            rows = db.execute(
                """SELECT d.* FROM deliveries d WHERE
                (json_extract(d.request_json,'$.target_session_id')=? AND d.message_id=?)
                OR EXISTS (SELECT 1 FROM json_each(d.request_json,'$.source_messages') s
                    WHERE json_extract(s.value,'$.session_id')=? AND json_extract(s.value,'$.message_id')=?)
                ORDER BY d.created_at DESC LIMIT 10""",
                (session_id, message_id, session_id, message_id),
            ).fetchall()
        return [
            {
                "delivery_id": r["delivery_id"],
                "target_session_id": json.loads(r["request_json"])["target_session_id"],
                "message_id": r["message_id"],
                "conversation_state": r["conversation_state"],
                "im_state": r["im_state"],
                "created_at": r["created_at"],
                "im_read_status": "unknown",
            }
            for r in rows
        ]

    def get(self, delivery_id: str, *, include_identity: bool = False) -> dict[str, Any]:
        with self.connection() as db:
            row = db.execute(
                "SELECT * FROM deliveries WHERE delivery_id=?", (delivery_id,)
            ).fetchone()
            if row is None:
                raise ValueError("delivery_not_found")
            return self._decode(row, include_identity=include_identity)

    def has_pending_work(self) -> bool:
        """Check both delivery stages and deferred feedback without reading message bodies."""
        with self.connection() as db:
            pending = db.execute(
                """SELECT 1 FROM deliveries
                   WHERE conversation_state='queued'
                      OR (conversation_state='committed' AND im_state IN ('pending','sending'))
                      OR feedback_state='pending' LIMIT 1"""
            ).fetchone()
            return pending is not None

    def pending(self) -> list[dict[str, Any]]:
        with self.connection() as db:
            return [
                self._decode(r)
                for r in db.execute(
                    "SELECT * FROM deliveries WHERE conversation_state='queued' OR (conversation_state='committed' AND im_state='pending') ORDER BY created_at LIMIT 100"
                )
            ]

    def pending_stage(self, *, send: bool) -> Iterator[dict[str, Any]]:
        """Release each SQLite snapshot before session I/O or a provider call."""
        predicate = (
            "conversation_state='committed' AND im_state='pending'"
            if send
            else "conversation_state='queued'"
        )
        after = 0
        with self.connection() as db:
            end = db.execute("SELECT COALESCE(MAX(rowid), 0) FROM deliveries").fetchone()[0]
        while after < end:
            with self.connection() as db:
                rows = db.execute(
                    f"SELECT rowid AS sequence,* FROM deliveries WHERE rowid>? AND rowid<=? AND {predicate} ORDER BY rowid LIMIT 64",
                    (after, end),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                yield self._decode(row)
            after = rows[-1]["sequence"]

    def ready_heads(self, *, send: bool, after: int, limit: int) -> list[dict[str, Any]]:
        """Round robin over the oldest outstanding work for each distinct destination."""
        if send:
            order, key = "receipt_order", "destination_id"
            predicate = "conversation_state='committed' AND im_state IN ('pending','sending')"
        else:
            order, key = "rowid", "target_session_id"
            predicate = "conversation_state='queued'"
        with self.connection() as db:
            rows = db.execute(
                f"""WITH heads AS (SELECT MIN({order}) AS seq FROM deliveries WHERE {predicate}
                    GROUP BY json_extract(request_json,'$.{key}'))
                    SELECT heads.seq AS sequence,d.* FROM heads JOIN deliveries d ON d.{order}=heads.seq
                    WHERE (?=0 OR d.im_state!='sending')
                    ORDER BY heads.seq<=?, heads.seq LIMIT ?""",
                (int(send), after, limit),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def pending_feedback(self) -> list[dict[str, Any]]:
        with self.connection() as db:
            return [
                self._decode(row)
                for row in db.execute(
                    "SELECT * FROM deliveries WHERE feedback_state='pending' ORDER BY created_at LIMIT 100"
                )
            ]

    def for_source_run(self, session_id: str, run_id: str) -> list[dict[str, Any]]:
        with self.connection() as db:
            return [
                dict(row)
                for row in db.execute(
                    """SELECT delivery_id, conversation_state, im_state, message_id, created_at,
                    json_extract(request_json,'$.target_session_id') AS target_session_id
                    FROM deliveries WHERE json_extract(request_json,'$.source_session_id')=?
                    AND json_extract(request_json,'$.source_run_id')=? ORDER BY created_at LIMIT 100""",
                    (session_id, run_id),
                )
            ]

    def bind_first_target(
        self,
        delivery_id: str,
        target: str,
        destination: str | None,
        im_binding_id: str | None = None,
        target_created_at: datetime | None = None,
    ) -> None:
        with self.connection() as db:
            db.execute(
                """UPDATE deliveries SET request_json=json_set(request_json,
                   '$.target_session_id', ?, '$.destination_id', ?),
                   im_binding_id=?, target_created_at=?,
                   im_state=CASE WHEN im_state IN ('not_requested','pending') THEN ? ELSE im_state END
                   WHERE delivery_id=? AND conversation_state='queued'
                   AND json_extract(request_json,'$.target_session_id')=''""",
                (
                    target,
                    destination,
                    im_binding_id,
                    target_created_at.isoformat() if target_created_at else None,
                    "pending" if destination else "not_requested",
                    delivery_id,
                ),
            )

    def recent(self, source_session_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        with self.connection() as db:
            return [
                {
                    key: value
                    for key, value in self._decode(row).items()
                    if key not in {"request", "fingerprint", "operation_key", "receipt_order"}
                }
                for row in db.execute(
                    "SELECT * FROM deliveries WHERE json_extract(request_json,'$.source_session_id')=? ORDER BY created_at DESC LIMIT ?",
                    (source_session_id, limit),
                )
            ]

    def cancel_source(self, source_session_id: str) -> None:
        with self.connection() as db:
            db.execute(
                """UPDATE deliveries SET conversation_state=CASE
                        WHEN conversation_state='queued' AND im_state!='sending' THEN 'cancelled' ELSE conversation_state END,
                    im_state=CASE WHEN im_state='pending' THEN 'cancelled' ELSE im_state END,error='contact_paused'
                    WHERE json_extract(request_json,'$.source_session_id')=?
                    AND (conversation_state='queued' OR im_state IN ('pending','sending'))
                    AND im_state NOT IN ('unknown','delivered')""",
                (source_session_id,),
            )

    def update(
        self, delivery_id: str, *, expected_im_state: str | None = None, **values: Any
    ) -> None:
        allowed = {
            "conversation_state",
            "im_state",
            "message_id",
            "provider_receipt",
            "error",
            "feedback_state",
        }
        if not values or not set(values) <= allowed:
            raise ValueError("invalid delivery update")
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM deliveries WHERE delivery_id=?", (delivery_id,)
            ).fetchone()
            # A late preflight must not replace another worker's claim or actual receipt.
            if (
                row is None
                or (expected_im_state is not None and row["im_state"] != expected_im_state)
                or all(row[key] == value for key, value in values.items())
            ):
                return
            current = dict(row) | values
            if values.get("conversation_state") == "committed" and row["receipt_order"] is None:
                values["receipt_order"] = db.execute(
                    "SELECT COALESCE(MAX(receipt_order), 0) + 1 FROM deliveries"
                ).fetchone()[0]
                db.execute(
                    "UPDATE app_update_notices SET committed=1 WHERE delivery_id=?",
                    (delivery_id,),
                )
            if (
                current["feedback_state"] == "none"
                and current["conversation_state"] != "queued"
                and current["im_state"] not in {"pending", "sending"}
                and (
                    current["conversation_state"] != "committed"
                    or current["im_state"] in {"failed", "unknown", "cancelled"}
                )
            ):
                values["feedback_state"] = "pending"
            values["updated_at"] = datetime.now(UTC).isoformat()
            assignments = ",".join(f"{k}=?" for k in values)
            db.execute(
                f"UPDATE deliveries SET {assignments} WHERE delivery_id=?",
                (*values.values(), delivery_id),
            )
        logger.info(
            "delivery_state delivery_id=%s conversation_state=%s im_state=%s feedback_state=%s",
            delivery_id,
            current["conversation_state"],
            current["im_state"],
            values.get("feedback_state", current["feedback_state"]),
        )

    def forget_session(self, session_id: str) -> None:
        """Drop retained prepared content when either owning conversation is deleted."""
        with self.connection() as db:
            db.execute(
                "DELETE FROM deliveries WHERE json_extract(request_json,'$.source_session_id')=? "
                "OR json_extract(request_json,'$.target_session_id')=?",
                (session_id, session_id),
            )

    def claim_im(self, delivery_id: str) -> bool:
        with self.connection() as db:
            return (
                db.execute(
                    """UPDATE deliveries AS d SET im_state='sending',updated_at=?
                    WHERE delivery_id=? AND conversation_state='committed'
                      AND message_id=('delivery-' || delivery_id) AND im_state='pending'
                      AND receipt_order IS NOT NULL AND NOT EXISTS (
                        SELECT 1 FROM deliveries earlier
                        WHERE earlier.receipt_order < d.receipt_order
                        AND earlier.im_state IN ('pending','sending')
                        AND json_extract(earlier.request_json,'$.destination_id')
                            = json_extract(d.request_json,'$.destination_id')
                      )""",
                    (datetime.now(UTC).isoformat(), delivery_id),
                ).rowcount
                == 1
            )
