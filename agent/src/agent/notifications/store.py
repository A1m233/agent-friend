"""SQLite ledger: first presentation and its memory projection are separate facts."""

from __future__ import annotations

import builtins
import json
import logging
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from memory.host_episodes.presentation import format_notification_time

from .models import NotificationFact, NotificationRecord, fallback_text

logger = logging.getLogger(__name__)

# These are also the predicates of the corresponding partial SQLite indexes.
_PENDING_MEMORY = (
    "channel='pet' AND json_extract(state_json,'$.presentedAt') IS NOT NULL "
    "AND json_extract(state_json,'$.memoryStatus')='pending'"
)
_MAY_DISCARD = "json_extract(state_json,'$.memoryNeedsStore') IS NULL"
_MEMORY_DUE = "COALESCE(json_extract(state_json,'$.memoryRetryAt'), 0)"
_OPEN_DELIVERY = "channel='pet' AND json_extract(state_json,'$.status') IN ('pending','prepared')"
_RECORDS = "SELECT n.*, d.state_json FROM notifications n JOIN notification_deliveries d USING(notification_id)"
_NEXT = "SELECT notification_id FROM notifications WHERE generation_status='pending' ORDER BY created_at, notification_id LIMIT 1"


class NotificationConflict(ValueError):
    pass


class NotificationNotFound(LookupError):
    pass


class NotificationStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        # Readers retain a consistent snapshot without delaying a writer's commit.
        with closing(sqlite3.connect(self.path, timeout=5.0)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
        with self._transaction() as conn:
            conn.executescript(f"""
                CREATE TABLE IF NOT EXISTS notifications (
                    notification_id TEXT PRIMARY KEY, event_key TEXT UNIQUE NOT NULL,
                    facts_json TEXT NOT NULL, generation_status TEXT NOT NULL,
                    text TEXT NOT NULL DEFAULT '', text_source TEXT, version INTEGER NOT NULL,
                    created_at TEXT NOT NULL, expires_at TEXT NOT NULL, diagnostic TEXT
                );
                CREATE TABLE IF NOT EXISTS notification_deliveries (
                    notification_id TEXT NOT NULL REFERENCES notifications(notification_id),
                    channel TEXT NOT NULL, state_json TEXT NOT NULL,
                    PRIMARY KEY(notification_id, channel)
                );
                CREATE INDEX IF NOT EXISTS notification_generation_pending
                    ON notifications(created_at, notification_id) WHERE generation_status='pending';
                CREATE INDEX IF NOT EXISTS notification_generation_interrupted
                    ON notifications(notification_id) WHERE generation_status='generating';
                CREATE INDEX IF NOT EXISTS notification_memory_pending
                    ON notification_deliveries({_MEMORY_DUE}, notification_id) WHERE {_PENDING_MEMORY};
                CREATE INDEX IF NOT EXISTS notification_memory_without_store
                    ON notification_deliveries({_MEMORY_DUE}, notification_id)
                    WHERE {_PENDING_MEMORY} AND {_MAY_DISCARD};
                CREATE INDEX IF NOT EXISTS notification_open_delivery
                    ON notification_deliveries(notification_id) WHERE {_OPEN_DELIVERY};
                CREATE INDEX IF NOT EXISTS notification_approval
                    ON notifications(json_extract(facts_json,'$.approval_id'))
                    WHERE json_extract(facts_json,'$.approval_id') IS NOT NULL;
                CREATE INDEX IF NOT EXISTS notification_event_key
                    ON notifications(json_extract(facts_json,'$.event_key'));
                CREATE INDEX IF NOT EXISTS notification_session
                    ON notifications(json_extract(facts_json,'$.session_id'));

                CREATE TABLE IF NOT EXISTS notification_ledger_identity (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), epoch TEXT NOT NULL
                );
                INSERT OR IGNORE INTO notification_ledger_identity VALUES (1,lower(hex(randomblob(16))));
                -- One revision per changed record, also maintained by writes from older Bridges.
                CREATE TABLE IF NOT EXISTS notification_changes (
                    revision INTEGER PRIMARY KEY AUTOINCREMENT, notification_id TEXT UNIQUE NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS notification_created AFTER INSERT ON notifications BEGIN
                    INSERT INTO notification_changes(notification_id) VALUES (new.notification_id);
                END;
                CREATE TRIGGER IF NOT EXISTS notification_changed AFTER UPDATE OF version ON notifications
                WHEN new.version != old.version BEGIN
                    DELETE FROM notification_changes WHERE notification_id=new.notification_id;
                    INSERT INTO notification_changes(notification_id) VALUES (new.notification_id);
                END;
            """)

    @contextmanager
    def _transaction(
        self, *, write: bool = True, operation: str = "write"
    ) -> Iterator[sqlite3.Connection]:
        started = time.perf_counter()
        if operation == "write":
            with suppress(Exception):
                operation = sys._getframe(2).f_code.co_name
        acquired: float | None = None
        outcome = "success"
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            if not write:
                conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            acquired = time.perf_counter()
            yield conn
            conn.commit()
        except BaseException as exc:
            outcome = type(exc).__name__
            conn.rollback()
            raise
        finally:
            conn.close()
            finished = time.perf_counter()
            with suppress(Exception):
                logger.log(
                    logging.INFO
                    if outcome != "success" or finished - started >= 0.1
                    else logging.DEBUG,
                    "notification_transaction operation=%s write=%s thread=%s "
                    "started=%.6f acquired=%s finished=%.6f wait_ms=%.3f hold_ms=%.3f outcome=%s",
                    operation,
                    write,
                    threading.get_native_id(),
                    started,
                    acquired,
                    finished,
                    ((acquired or finished) - started) * 1000,
                    (finished - acquired) * 1000 if acquired is not None else 0.0,
                    outcome,
                )

    @staticmethod
    def _record(conn: sqlite3.Connection, notification_id: str) -> NotificationRecord:
        row = conn.execute(
            "SELECT * FROM notifications WHERE notification_id=?", (notification_id,)
        ).fetchone()
        if row is None:
            raise NotificationNotFound(notification_id)
        delivery = conn.execute(
            "SELECT state_json FROM notification_deliveries WHERE notification_id=? AND channel='pet'",
            (notification_id,),
        ).fetchone()
        return NotificationStore._decode(row, delivery[0])

    @staticmethod
    def _decode(row: sqlite3.Row, state: str) -> NotificationRecord:
        return NotificationRecord(
            NotificationFact.from_dict(json.loads(row["facts_json"])),
            row["generation_status"],
            row["text"],
            row["text_source"],
            row["version"],
            json.loads(state),
        )

    def get(self, notification_id: str) -> NotificationRecord:
        with self._transaction(write=False, operation="get") as conn:
            return self._record(conn, notification_id)

    def pending_for_session(self, session_id: str) -> list[str]:
        with self._transaction(write=False, operation="pending_for_session") as conn:
            return [
                row[0]
                for row in conn.execute(
                    "SELECT notification_id FROM notifications JOIN notification_deliveries "
                    "USING(notification_id) WHERE channel='pet' AND json_extract(facts_json, "
                    "'$.session_id')=? AND json_extract(state_json, '$.status') "
                    "NOT IN ('presented','dismissed','invalidated')",
                    (session_id,),
                )
            ]

    def list(self, *, limit: int | None = None) -> list[NotificationRecord]:
        with self._transaction(write=False, operation="list") as conn:
            query = _RECORDS + " WHERE channel='pet' ORDER BY n.created_at DESC, n.rowid"
            rows = (
                conn.execute(query) if limit is None else conn.execute(query + " LIMIT ?", (limit,))
            )
            return [self._decode(row, row["state_json"]) for row in rows]

    def snapshot_since(self, token: str | None) -> tuple[str, builtins.list[NotificationRecord]]:
        """Capture the cursor and the rows at the same read snapshot, including tombstones."""
        with self._transaction(write=False, operation="snapshot_since") as conn:
            epoch, latest = conn.execute(
                "SELECT epoch, (SELECT COALESCE(MAX(revision),0) FROM notification_changes) "
                "FROM notification_ledger_identity WHERE singleton=1"
            ).fetchone()
            client_epoch, _, raw = (token or "").partition(".")
            revision = (
                int(raw)
                if client_epoch == epoch and len(raw) <= 19 and raw.isascii() and raw.isdecimal()
                else None
            )
            if revision is None or revision > latest:
                rows = conn.execute(
                    _RECORDS + " WHERE channel='pet' ORDER BY n.created_at DESC, n.rowid"
                )
            else:
                rows = conn.execute(
                    "SELECT n.*, d.state_json FROM notification_changes c "
                    "CROSS JOIN notifications n ON n.notification_id=c.notification_id "
                    "JOIN notification_deliveries d ON d.notification_id=n.notification_id "
                    "WHERE c.revision>? AND d.channel='pet' ORDER BY c.revision",
                    (revision,),
                )
            return f"{epoch}.{latest}", [self._decode(row, row["state_json"]) for row in rows]

    def open_deliveries(self) -> builtins.list[NotificationRecord]:
        with self._transaction(write=False, operation="open_deliveries") as conn:
            rows = conn.execute(
                "SELECT n.*, d.state_json FROM notification_deliveries d "
                "CROSS JOIN notifications n ON n.notification_id=d.notification_id WHERE "
                + _OPEN_DELIVERY
            )
            return [self._decode(row, row["state_json"]) for row in rows]

    def for_approval(self, approval_id: str) -> builtins.list[NotificationRecord]:
        with self._transaction(write=False, operation="for_approval") as conn:
            rows = conn.execute(
                _RECORDS + " WHERE channel='pet' AND json_extract(facts_json,'$.approval_id')=?",
                (approval_id,),
            )
            return [self._decode(row, row["state_json"]) for row in rows]

    def for_event_prefix(self, prefix: str) -> builtins.list[NotificationRecord]:
        # Both the comparison and SQLite's range index use binary text ordering.
        if not prefix or not prefix.isascii():
            raise ValueError("expected an ASCII event prefix")
        end = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        with self._transaction(write=False, operation="for_event_prefix") as conn:
            rows = conn.execute(
                _RECORDS + " WHERE channel='pet' AND json_extract(facts_json,'$.event_key') >= ? "
                "AND json_extract(facts_json,'$.event_key') < ?",
                (prefix, end),
            )
            return [self._decode(row, row["state_json"]) for row in rows]

    def memory_candidates(
        self, *, limit: int, without_memory: bool = False
    ) -> builtins.list[NotificationRecord]:
        # The first future item also tells the worker when to check again.
        query = (
            "SELECT n.*, d.state_json FROM notification_deliveries d "
            "CROSS JOIN notifications n ON n.notification_id=d.notification_id WHERE "
            + _PENDING_MEMORY
        )
        if without_memory:
            query += " AND " + _MAY_DISCARD
        with self._transaction(write=False, operation="memory_candidates") as conn:
            rows = conn.execute(
                query + f" ORDER BY {_MEMORY_DUE},d.notification_id LIMIT ?", (limit,)
            )
            return [self._decode(row, row["state_json"]) for row in rows]

    def require_memory_store(self, ids: builtins.list[str]) -> None:
        """Classify old display receipts in bounded batches without changing public revisions."""
        with self._transaction() as conn:
            conn.execute(
                "UPDATE notification_deliveries SET state_json=json_set(state_json,'$.memoryNeedsStore',1) "
                "WHERE notification_id IN (SELECT value FROM json_each(?)) AND "
                + _PENDING_MEMORY
                + " AND "
                + _MAY_DISCARD,
                (json.dumps(ids),),
            )

    def has_pending_generation(self) -> bool:
        with self._transaction(write=False, operation="has_pending_generation") as conn:
            return conn.execute(_NEXT).fetchone() is not None

    def accept(
        self, fact: NotificationFact, *, provided_text: str | None = None
    ) -> NotificationRecord:
        payload = fact.to_dict()
        with self._transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO notifications VALUES(?,?,?,?,?,?,1,?,?,NULL)",
                (
                    fact.notification_id,
                    f"{fact.owner_user_id}:{fact.event_key}",
                    json.dumps(payload, ensure_ascii=False),
                    "ready" if provided_text else "pending",
                    provided_text or "",
                    "provided" if provided_text else None,
                    payload["created_at"],
                    payload["expires_at"],
                ),
            )
            state = {
                "channel": "pet",
                "status": "pending",
                "attempt": 0,
                "windowId": None,
                "presentedAt": None,
                "presentedText": None,
                "truncated": False,
                "dismissedAt": None,
                "soundHandled": False,
                "memoryStatus": "pending",
                "memorySummary": None,
            }
            conn.execute(
                "INSERT OR IGNORE INTO notification_deliveries VALUES(?, 'pet', ?)",
                (fact.notification_id, json.dumps(state)),
            )
            return self._record(conn, fact.notification_id)

    def recover_generation(self) -> builtins.list[NotificationRecord]:
        with self._transaction(write=False, operation="interrupted_generation") as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM notifications WHERE generation_status='generating' LIMIT 1"
                ).fetchone()
                is None
            ):
                return []
        with self._transaction() as conn:
            ids = conn.execute(
                "SELECT notification_id FROM notifications WHERE generation_status='generating'"
            ).fetchall()
            for row in ids:
                item = self._record(conn, row[0])
                conn.execute(
                    "UPDATE notifications SET generation_status='ready', text=?, text_source='fallback', "
                    "version=version+1, diagnostic='generation_interrupted' WHERE notification_id=?",
                    (fallback_text(item.fact), row[0]),
                )
            return [self._record(conn, row[0]) for row in ids]

    def claim_next(self) -> NotificationRecord | None:
        if not self.has_pending_generation():
            return None
        with self._transaction() as conn:
            row = conn.execute(_NEXT).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE notifications SET generation_status='generating', version=version+1 WHERE notification_id=? AND generation_status='pending'",
                (row[0],),
            )
            return self._record(conn, row[0])

    def ready(
        self, notification_id: str, text: str, *, source: str, diagnostic: str = ""
    ) -> NotificationRecord:
        with self._transaction() as conn:
            conn.execute(
                "UPDATE notifications SET generation_status='ready', text=?, text_source=?, "
                "diagnostic=?, version=version+1 WHERE notification_id=? AND generation_status='generating'",
                (text, source, diagnostic, notification_id),
            )
            return self._record(conn, notification_id)

    @staticmethod
    def _save_delivery(
        conn: sqlite3.Connection, notification_id: str, state: dict[str, Any]
    ) -> None:
        conn.execute(
            "UPDATE notification_deliveries SET state_json=? WHERE notification_id=? AND channel='pet'",
            (json.dumps(state, ensure_ascii=False), notification_id),
        )
        conn.execute(
            "UPDATE notifications SET version=version+1 WHERE notification_id=?", (notification_id,)
        )

    def suppress(self, notification_id: str, *, expired: bool = False) -> NotificationRecord:
        with self._transaction() as conn:
            item = self._record(conn, notification_id)
            if item.delivery["status"] in {"presented", "dismissed", "invalidated"}:
                return item
            state = dict(item.delivery, status="invalidated")
            conn.execute(
                "UPDATE notifications SET generation_status=? WHERE notification_id=?",
                ("expired" if expired else "suppressed", notification_id),
            )
            self._save_delivery(conn, notification_id, state)
            return self._record(conn, notification_id)

    def prepare(self, notification_id: str, *, version: int, window_id: str) -> NotificationRecord:
        with self._transaction() as conn:
            item = self._record(conn, notification_id)
            state = item.delivery
            if item.generation_status != "ready" or state["status"] in {"dismissed", "invalidated"}:
                raise NotificationConflict("notification is no longer available")
            if state["status"] == "presented":
                return item
            if state["status"] == "prepared" and state["windowId"] == window_id:
                return item
            if item.version != version:
                raise NotificationConflict("notification version changed")
            state.update(status="prepared", attempt=state["attempt"] + 1, windowId=window_id)
            self._save_delivery(conn, notification_id, state)
            return self._record(conn, notification_id)

    def consume_sound(self, notification_id: str) -> bool:
        """Claim the live arrival signal once, independently of visual delivery.

        This internal bit does not advance the public revision or invalidate a
        presentation claim. Callers consume even muted arrivals; there is no replay.
        """
        with self._transaction() as conn:
            item = self._record(conn, notification_id)
            state = item.delivery
            if (
                item.generation_status != "ready"
                or state["status"] in {"dismissed", "invalidated"}
                # Legacy receipts predate the bit; never replay those arrivals.
                or state.get("soundHandled", state["presentedAt"] is not None) is True
            ):
                return False
            conn.execute(
                "UPDATE notification_deliveries SET state_json=? "
                "WHERE notification_id=? AND channel='pet'",
                (json.dumps(dict(state, soundHandled=True)), notification_id),
            )
            return True

    def presented(
        self,
        notification_id: str,
        *,
        attempt: int,
        text: str,
        truncated: bool,
        now: datetime,
        needs_memory_store: bool = False,
    ) -> NotificationRecord:
        with self._transaction() as conn:
            item = self._record(conn, notification_id)
            state = item.delivery
            if state["attempt"] != attempt or state["status"] not in {
                "prepared",
                "presented",
                "dismissed",
            }:
                raise NotificationConflict("stale presentation attempt")
            if state["presentedAt"] is not None:
                if state["presentedText"] != text or state["truncated"] != truncated:
                    raise NotificationConflict("presentation receipt is immutable")
                return item
            prefix = text.removesuffix("…").removesuffix("...") if truncated else text
            if (
                not text
                or len(text) > 160
                or (truncated and (not prefix or not item.text.startswith(prefix)))
                or (not truncated and text != item.text)
            ):
                raise NotificationConflict("receipt must describe the provided text")
            timestamp = now.astimezone(UTC).isoformat()
            subject = item.fact.title or "对话"
            summary = (
                f"{format_notification_time(now)}，我通过桌宠气泡就「{subject}」发出提醒，实际显示："
                f"{json.dumps(text, ensure_ascii=False)}。"
                + ("内容在显示时被截断。" if truncated else "")
            )
            already_dismissed = state["status"] == "dismissed"
            if needs_memory_store:
                state["memoryNeedsStore"] = 1
            state.update(
                status="dismissed" if already_dismissed else "presented",
                presentedAt=timestamp,
                presentedText=text,
                truncated=truncated,
                memorySummary=summary,
            )
            self._save_delivery(conn, notification_id, state)
            return self._record(conn, notification_id)

    def dismiss(
        self,
        notification_id: str,
        *,
        version: int,
        now: datetime,
    ) -> NotificationRecord:
        with self._transaction() as conn:
            item = self._record(conn, notification_id)
            if item.delivery["status"] == "invalidated":
                return item
            if item.delivery["status"] != "dismissed":
                if item.version != version:
                    raise NotificationConflict("notification version changed")
                state = dict(
                    item.delivery, status="dismissed", dismissedAt=now.astimezone(UTC).isoformat()
                )
                self._save_delivery(conn, notification_id, state)
            return self._record(conn, notification_id)

    def mark_memory(self, notification_id: str, status: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "UPDATE notification_deliveries SET state_json=json_remove("
                "json_set(state_json,'$.memoryStatus',?), '$.memoryRetryAt','$.memoryFailures') "
                "WHERE notification_id=? AND " + _PENDING_MEMORY,
                (status, notification_id),
            )

    def defer_memory(self, notification_id: str, *, failures: int, retry_at: float) -> None:
        # Never replace a terminal decision committed by another worker.
        with self._transaction() as conn:
            conn.execute(
                "UPDATE notification_deliveries SET state_json=json_set(state_json,"
                "'$.memoryRetryAt',?, '$.memoryFailures',?) WHERE notification_id=? AND "
                + _PENDING_MEMORY
                + " AND COALESCE(json_extract(state_json,'$.memoryFailures'),0) < ?",
                (retry_at, failures, notification_id, failures),
            )
