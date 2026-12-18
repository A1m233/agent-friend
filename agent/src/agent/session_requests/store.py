"""Durable input receipts; execution is exclusively owned by RunScheduler."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent.attachments.reference_index import ReferenceSource

from ..paths import session_requests_db_path
from ..runtime.models import RunSnapshot

logger = logging.getLogger(__name__)

_REQUEST_REFS = ReferenceSource(
    "session_requests", "run_id", "input_json", "$.options", "{p}status!='terminal'", ("status",)
)
_PENDING_SCHEDULED = (
    "status='queued' AND input_accepted=0 "
    "AND json_extract(input_json,'$.source.kind')='scheduled_task'"
)


class SessionRequestStore:
    attachment_sources = (_REQUEST_REFS,)

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or session_requests_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._pending_scheduled_index_ready = False
        with self._connect() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS session_requests (
                run_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, user_event_id TEXT NOT NULL,
                input_json TEXT NOT NULL, status TEXT NOT NULL, outcome TEXT,
                reason_code TEXT NOT NULL DEFAULT '', input_accepted INTEGER NOT NULL DEFAULT 0,
                version INTEGER NOT NULL DEFAULT -1, created_at TEXT NOT NULL,
                started_at TEXT, finished_at TEXT)""")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS request_session ON session_requests(session_id, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS request_unfinished ON session_requests(run_id) "
                "WHERE status!='terminal'"
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(session_requests)")}
            if "effective_options_json" not in columns:
                conn.execute("ALTER TABLE session_requests ADD COLUMN effective_options_json TEXT")
            conn.execute("""CREATE TABLE IF NOT EXISTS desktop_input_creations (
                session_id TEXT PRIMARY KEY, message_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                created_at TEXT NOT NULL
            )""")

    def claim_input_creation(
        self, session_id: str, message_id: str, fingerprint: str
    ) -> datetime | None:
        """Never create the same desktop draft twice, including after hard deletion."""
        with self._connect(timeout=0.05) as conn:
            created = datetime.now(UTC)
            inserted = conn.execute(
                "INSERT OR IGNORE INTO desktop_input_creations VALUES (?,?,?,?)",
                (session_id, message_id, fingerprint, created.isoformat()),
            )
            if inserted.rowcount:
                return created
            row = conn.execute(
                "SELECT message_id,fingerprint FROM desktop_input_creations WHERE session_id=?",
                (session_id,),
            ).fetchone()
            if tuple(row) != (message_id, fingerprint):
                from .errors import InputTargetChanged

                raise InputTargetChanged()
            return None

    def input_creation(self, session_id: str, message_id: str, fingerprint: str) -> datetime | None:
        with self._connect(timeout=0.05) as conn:
            row = conn.execute(
                "SELECT message_id,fingerprint,created_at FROM desktop_input_creations WHERE session_id=?",
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        if (row["message_id"], row["fingerprint"]) != (message_id, fingerprint):
            from .errors import InputTargetChanged

            raise InputTargetChanged()
        return datetime.fromisoformat(row["created_at"])

    @contextmanager
    def _connect(self, *, timeout: float = 10) -> Iterator[sqlite3.Connection]:
        # No connection is shared. Let SQLite arbitrate the guarded updates:
        # a busy writer must not keep every observer and reader behind it.
        conn = sqlite3.connect(self.path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def admit(
        self, run_id: str, session_id: str, user_event_id: str, payload: dict[str, Any]
    ) -> bool:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self._connect(timeout=0.05) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM session_requests WHERE run_id=?", (run_id,)
            ).fetchone()
            if row is not None:
                if (row["session_id"], row["user_event_id"], row["input_json"]) != (
                    session_id,
                    user_event_id,
                    encoded,
                ):
                    raise ValueError("request_id_conflict")
                return False
            conn.execute(
                "INSERT INTO session_requests(run_id,session_id,user_event_id,input_json,status,created_at) VALUES (?,?,?,?,?,?)",
                (
                    run_id,
                    session_id,
                    user_event_id,
                    encoded,
                    "queued",
                    datetime.now(UTC).isoformat(),
                ),
            )
            return True

    def observe(self, snapshot: RunSnapshot) -> None:
        with self._connect(timeout=0.05) as conn:
            conn.execute(
                """UPDATE session_requests SET status=?,outcome=?,reason_code=?,version=?,
                input_accepted=MAX(input_accepted,?),started_at=COALESCE(started_at,?),finished_at=?
                WHERE run_id=? AND session_id=? AND status!='terminal' AND version<?""",
                (
                    snapshot.status.value,
                    "interrupted"
                    if snapshot.outcome and snapshot.reason_code == "runtime_stopping"
                    else snapshot.outcome.value
                    if snapshot.outcome
                    else None,
                    snapshot.reason_code,
                    snapshot.version,
                    int(bool(snapshot.input_accepted)),
                    snapshot.started_at.isoformat() if snapshot.started_at else None,
                    snapshot.finished_at.isoformat() if snapshot.finished_at else None,
                    snapshot.run_id,
                    snapshot.session_id,
                    snapshot.version,
                ),
            )

    def settle(self, run_id: str, outcome: str, reason: str = "") -> None:
        with self._connect(timeout=0.05) as conn:
            conn.execute(
                "UPDATE session_requests SET status='terminal',outcome=?,reason_code=?,finished_at=? WHERE run_id=? AND status!='terminal'",
                (outcome, reason, datetime.now(UTC).isoformat(), run_id),
            )

    def get(self, run_id: str) -> dict[str, Any] | None:
        with self._connect(timeout=0.05) as conn:
            row = conn.execute(
                "SELECT * FROM session_requests WHERE run_id=?", (run_id,)
            ).fetchone()
        return self._decode(row) if row else None

    def record_effective_options(self, run_id: str, options: dict[str, Any]) -> None:
        with self._connect(timeout=0.05) as conn:
            conn.execute(
                "UPDATE session_requests SET effective_options_json=? WHERE run_id=? AND status!='terminal'",
                (json.dumps(options, ensure_ascii=False), run_id),
            )

    def pending_scheduled(self, session_id: str) -> list[dict[str, Any]]:
        """All cancellable scheduled inputs in the display order of the receipts view."""
        with self._connect() as conn:
            if not self._pending_scheduled_index_ready:
                # Build the derived index on first use, outside ordinary Bridge startup.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS request_pending_scheduled ON session_requests("
                    "session_id, created_at, run_id DESC) WHERE " + _PENDING_SCHEDULED
                )
                self._pending_scheduled_index_ready = True
            rows = conn.execute(
                "SELECT * FROM session_requests WHERE session_id=? AND "
                + _PENDING_SCHEDULED
                + " ORDER BY created_at, run_id DESC",
                (session_id,),
            ).fetchall()
        return [self._decode(row) for row in rows]

    def list(self, session_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM session_requests WHERE session_id=? ORDER BY created_at DESC,run_id LIMIT ?",
                (session_id, max(1, min(limit, 100))),
            ).fetchall()
        return [self._decode(row) for row in reversed(rows)]

    def recover(
        self,
        terminal: Callable[[str, str], tuple[str, str] | None],
        *,
        scheduled_recovery: Callable[[str, str, str], None] | None = None,
    ) -> None:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT session_id,run_id,CASE WHEN json_valid(input_json) THEN "
                "json_extract(input_json,'$.source') ELSE 'invalid' END AS source "
                "FROM session_requests WHERE status!='terminal'"
            ).fetchall()
        for row in rows:
            try:
                # Only the scheduled owner can check the matching occurrence.
                # Leave open occurrences for the tracker after launch recovery.
                source = json.loads(row["source"]) if row["source"] else {}
                if source.get("kind") == "scheduled_task":
                    if scheduled_recovery is not None:
                        scheduled_recovery(
                            row["run_id"], row["session_id"], source["occurrence_id"]
                        )
                    continue
                known = terminal(row["session_id"], row["run_id"])
                outcome, reason = known or ("interrupted", "runtime_restarted")
                self.settle(row["run_id"], outcome, reason)
            except Exception:
                # A failed read does not prove the original execution had no result.
                logger.exception("Request recovery unconfirmed run=%s", row["run_id"])

    def referenced_assets(
        self, candidates: set[str] | None = None, *, check: Callable[[], None] = lambda: None
    ) -> set[str]:
        with self._connect() as conn:
            return _REQUEST_REFS.references(conn, candidates, check)

    @staticmethod
    def _decode(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["input"] = json.loads(result.pop("input_json"))
        result["input_accepted"] = bool(result["input_accepted"])
        effective = result.pop("effective_options_json")
        result["effective_options"] = json.loads(effective) if effective else None
        return result
