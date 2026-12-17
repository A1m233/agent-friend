"""First-attempt notification records, owned by the scheduled-task database."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

Connection = Callable[[], AbstractContextManager[sqlite3.Connection]]


@dataclass(frozen=True)
class NotificationPlan:
    state: str
    session_created_at: datetime | None
    text: str


class ScheduledNotificationStore:
    def __init__(self, connect: Connection, transaction: Connection) -> None:
        self._connect = connect
        self._transaction = transaction

    @staticmethod
    def initialize(conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scheduled_notifications (
                occurrence_id TEXT PRIMARY KEY REFERENCES scheduled_occurrences(id),
                state TEXT NOT NULL CHECK(state IN ('pending','ready','settled','skipped','failed')),
                session_created_at TEXT,
                text TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_scheduled_notifications_state
                ON scheduled_notifications(state);
            CREATE TABLE IF NOT EXISTS scheduled_notification_deliveries (
                occurrence_id TEXT NOT NULL REFERENCES scheduled_notifications(occurrence_id),
                destination_id TEXT NOT NULL,
                binding_id TEXT,
                state TEXT NOT NULL CHECK(state IN ('pending','delivered','failed','unknown','skipped')),
                receipt TEXT,
                error_kind TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT,
                PRIMARY KEY(occurrence_id, destination_id)
            );
            """
        )
        # NULL is deliberate for old plans. A current binding is not evidence
        # that an old, prepared message may still be sent to that destination.
        for table, column in (
            ("scheduled_notifications", "session_created_at"),
            ("scheduled_notification_deliveries", "binding_id"),
        ):
            if column not in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")

    @staticmethod
    def register(conn: sqlite3.Connection, occurrence_id: str) -> None:
        conn.execute(
            "INSERT INTO scheduled_notifications(occurrence_id,state) VALUES (?,'pending')",
            (occurrence_id,),
        )

    def pending_ids(self, limit: int = 20) -> list[str]:
        with self._connect() as conn:
            # Drive this idle poll from the small set of unfinished plans.
            # A reorderable join may instead visit every terminal execution.
            rows = conn.execute(
                "SELECT n.occurrence_id FROM scheduled_notifications n "
                "INDEXED BY idx_scheduled_notifications_state "
                "CROSS JOIN scheduled_occurrences o ON o.id=n.occurrence_id "
                "WHERE n.state IN ('pending','ready') AND o.state='terminal' "
                "ORDER BY o.finished_at,o.created_at LIMIT ?",
                (limit,),
            ).fetchall()
        return [str(row[0]) for row in rows]

    @staticmethod
    def record_session(
        conn: sqlite3.Connection, occurrence_id: str, session_created_at: datetime
    ) -> None:
        """Freeze the execution session in the claim transition, before selecting any IM."""
        conn.execute(
            "UPDATE scheduled_notifications SET session_created_at=? "
            "WHERE occurrence_id=? AND state='pending' AND session_created_at IS NULL",
            (session_created_at.isoformat(), occurrence_id),
        )

    def plan(self, occurrence_id: str) -> NotificationPlan:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT state,session_created_at,text FROM scheduled_notifications "
                "WHERE occurrence_id=?",
                (occurrence_id,),
            ).fetchone()
        if row is None:
            return NotificationPlan("disabled", None, "")
        raw = row["session_created_at"]
        try:
            created = datetime.fromisoformat(raw) if isinstance(raw, str) else None
        except ValueError:
            created = None
        if created is not None and created.tzinfo is None:
            created = None
        return NotificationPlan(row["state"], created, row["text"])

    def prepare(
        self, occurrence_id: str, text: str, destinations: Mapping[str, str | None]
    ) -> None:
        with self._transaction() as conn:
            cursor = conn.execute(
                "UPDATE scheduled_notifications SET state='ready',text=? "
                "WHERE occurrence_id=? AND state='pending'",
                (text, occurrence_id),
            )
            if cursor.rowcount != 1:
                return
            conn.executemany(
                "INSERT INTO scheduled_notification_deliveries "
                "(occurrence_id,destination_id,binding_id,state) VALUES (?,?,?,'pending')",
                [(occurrence_id, dest, binding) for dest, binding in destinations.items()],
            )

    def close_unprepared(self, occurrence_id: str, reason: str, *, failed: bool = False) -> None:
        with self._transaction() as conn:
            conn.execute(
                "UPDATE scheduled_notifications SET state=?,reason=? "
                "WHERE occurrence_id=? AND state='pending'",
                ("failed" if failed else "skipped", reason, occurrence_id),
            )

    def pending_destinations(self, occurrence_id: str) -> list[tuple[str, str | None]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT destination_id,binding_id FROM scheduled_notification_deliveries "
                "WHERE occurrence_id=? AND state='pending' ORDER BY destination_id",
                (occurrence_id,),
            ).fetchall()
        return [(row["destination_id"], row["binding_id"]) for row in rows]

    def skip_unsent(
        self, occurrence_id: str, reason: str, *, destination_id: str | None = None
    ) -> None:
        """Cancel unclaimed targets only. Leave in-flight attempts available for settlement."""
        with self._transaction() as conn:
            conn.execute(
                "UPDATE scheduled_notification_deliveries SET state='skipped',"
                "error_kind=?,updated_at=? WHERE occurrence_id=? AND state='pending' "
                "AND (? IS NULL OR destination_id=?)",
                (reason, _now(), occurrence_id, destination_id, destination_id),
            )
            if destination_id is None:
                conn.execute(
                    "UPDATE scheduled_notifications SET reason=?,"
                    "state=CASE WHEN state='pending' THEN 'skipped' ELSE 'settled' END "
                    "WHERE occurrence_id=? AND state IN ('pending','ready')",
                    (reason, occurrence_id),
                )

    def claim(self, occurrence_id: str, destination_id: str) -> bool:
        # Persist uncertainty before any external effect; never reset it on restart.
        with self._transaction() as conn:
            cursor = conn.execute(
                "UPDATE scheduled_notification_deliveries SET state='unknown',"
                "error_kind='send_in_progress',attempt_count=attempt_count+1,updated_at=? "
                "WHERE occurrence_id=? AND destination_id=? AND state='pending'",
                (_now(), occurrence_id, destination_id),
            )
        return cursor.rowcount == 1

    def settle(
        self,
        occurrence_id: str,
        destination_id: str,
        *,
        outcome: str,
        receipt: str | None,
        error_kind: str | None,
    ) -> None:
        state = "skipped" if error_kind == "binding_changed" else outcome
        with self._transaction() as conn:
            conn.execute(
                "UPDATE scheduled_notification_deliveries SET state=?,receipt=?,"
                "error_kind=?,updated_at=? WHERE occurrence_id=? AND destination_id=? "
                "AND state='unknown' AND error_kind='send_in_progress'",
                (state, receipt, error_kind, _now(), occurrence_id, destination_id),
            )

    def finish(self, occurrence_id: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "UPDATE scheduled_notifications SET state='settled' WHERE occurrence_id=? "
                "AND state='ready' AND NOT EXISTS (SELECT 1 FROM scheduled_notification_deliveries "
                "WHERE occurrence_id=? AND state='pending')",
                (occurrence_id, occurrence_id),
            )

    def summary(self, occurrence_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            plan = conn.execute(
                "SELECT state,reason FROM scheduled_notifications WHERE occurrence_id=?",
                (occurrence_id,),
            ).fetchone()
            rows = conn.execute(
                "SELECT destination_id,state,receipt,error_kind,attempt_count,updated_at "
                "FROM scheduled_notification_deliveries WHERE occurrence_id=? ORDER BY destination_id",
                (occurrence_id,),
            ).fetchall()
        return {
            "state": str(plan["state"]) if plan else "disabled",
            "reason": str(plan["reason"]) if plan else "",
            "deliveries": [dict(row) for row in rows],
        }


def _now() -> str:
    return datetime.now(UTC).isoformat()
