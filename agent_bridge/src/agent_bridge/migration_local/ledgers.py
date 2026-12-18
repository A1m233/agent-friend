"""Retire device-local work while the migration owner excludes all producers.

Open existing databases only. Normal service constructors may recover interrupted
claims or start new work, neither of which is appropriate during a replacement.
Each transaction is repeatable before ordinary workers are allowed back in.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from agent.paths import notifications_db_path, session_delivery_db_path, session_requests_db_path
from agent.scheduling import advance_due_window, schedule_from_dict

from ..settings import BridgeSettings


def _ledgers(settings: BridgeSettings) -> dict[str, Path]:
    root = settings.sessions_dir.parent
    im = settings.im_resume_dir.parent
    return {
        "batches": im / "im-inbox" / "inbox.db",
        "replies": im / "im-replies" / "replies.db",
        "scheduled_tasks": settings.scheduled_tasks_db
        or root / "scheduled-tasks" / "scheduled-tasks.db",
        "reminders": settings.todos_db or root / "todos" / "todos.db",
        "notifications": notifications_db_path(root),
        "deliveries": session_delivery_db_path(root),
        "session_requests": settings.session_requests_db or session_requests_db_path(root),
    }


@contextmanager
def _open(path: Path, table: str, *, write: bool) -> Iterator[sqlite3.Connection]:
    mode = "rw" if write else "ro"
    with closing(
        sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=1)
    ) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in ((0, 1) if table == "batches" else (0,)):
                raise ValueError("unsupported local migration ledger version")
            if not _has(db, table):
                raise ValueError("unexpected local migration ledger")
            yield db


def _has(db: sqlite3.Connection, table: str) -> bool:
    return (
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        is not None
    )


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute("SELECT * FROM pragma_table_info(?)", (table,))}


def inventory(settings: BridgeSettings) -> dict[str, str]:
    """Only absence is optional. Check the original file identity again before writes."""
    result: dict[str, str] = {}
    for table, path in _ledgers(settings).items():
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        with _open(path, table, write=False):
            result[table] = f"{stat.st_dev}:{stat.st_ino}"
    return result


def active_targets(settings: BridgeSettings, files: dict[str, str]) -> set[str]:
    result: set[str] = set()
    for table, column in (
        ("scheduled_tasks", "target_session_id"),
        ("reminders", "origin_session_id"),
    ):
        if table not in files:
            continue
        with _open(_ledgers(settings)[table], table, write=False) as db:
            if column in _columns(db, table):
                result.update(
                    row[0]
                    for row in db.execute(
                        f"SELECT DISTINCT {column} FROM {table} WHERE status='active' AND {column} IS NOT NULL"
                    )
                )
    return result


def original_results(
    settings: BridgeSettings,
    files: dict[str, str],
    terminal: Callable[[str, str], tuple[str, str] | None],
) -> dict[str, tuple[str, str]]:
    """Close gaps using the original stores, never a journal from imported data."""
    paths = _ledgers(settings)
    owners: dict[str, str] = {}
    observed: dict[str, tuple[str, str]] = {}
    occurrences: dict[str, str] = {}
    # A missing result for a submitted execution after drain is an interruption,
    # never permission to run it again. Contradictory results block replacement.
    if "session_requests" in files:
        with _open(paths["session_requests"], "session_requests", write=False) as db:
            for row in db.execute(
                "SELECT run_id,session_id,user_event_id,json_extract(input_json,'$.source') AS source "
                "FROM session_requests WHERE status!='terminal'"
            ):
                owners[row["run_id"]] = row["session_id"]
                source = json.loads(row["source"]) if row["source"] else {}
                if source.get("kind") == "scheduled_task":
                    oid = source["occurrence_id"]
                    if row["user_event_id"] != f"scheduled:{oid}":
                        raise ValueError("scheduled input identity conflict")
                    occurrences[row["run_id"]] = oid
    if "scheduled_tasks" in files:
        with _open(paths["scheduled_tasks"], "scheduled_tasks", write=False) as db:
            for row in db.execute(
                "SELECT id,session_id,run_id FROM scheduled_occurrences WHERE state IN ('submitted','running')"
            ):
                key, sid = row["run_id"], row["session_id"]
                if (
                    not key
                    or not sid
                    or owners.setdefault(key, sid) != sid
                    or occurrences.setdefault(key, row["id"]) != row["id"]
                ):
                    raise ValueError("scheduled operation identity conflict")
            for key, oid in occurrences.items():
                row = db.execute(
                    "SELECT session_id,run_id,outcome,reason_code FROM scheduled_occurrences "
                    "WHERE id=? AND state='terminal'",
                    (oid,),
                ).fetchone()
                if row:
                    if (
                        row["session_id"] != owners[key]
                        or row["run_id"] != key
                        or not row["outcome"]
                    ):
                        raise ValueError("scheduled receipt identity conflict")
                    observed[key] = (row["outcome"], row["reason_code"])
    if "session_requests" in files:
        with _open(paths["session_requests"], "session_requests", write=False) as db:
            for key, sid in owners.items():
                row = db.execute(
                    "SELECT session_id,outcome,reason_code FROM session_requests "
                    "WHERE run_id=? AND status='terminal'",
                    (key,),
                ).fetchone()
                if row:
                    if row["session_id"] != sid or not row["outcome"]:
                        raise ValueError("request receipt identity conflict")
                    observed[key] = (row["outcome"], row["reason_code"])
    for key, sid in owners.items():
        journal = terminal(sid, key)
        outcome, reason = observed.setdefault(key, journal or ("interrupted", "data_replaced"))
        status = outcome if outcome in ("completed", "failed") else "interrupted"
        if journal is not None and journal != (status, reason):
            raise ValueError("terminal journal conflicts with original receipt")
    return observed


def _retire_inbox(db: sqlite3.Connection) -> None:
    # Keep source_key tombstones across replacement, including unbound batches.
    db.execute(
        "UPDATE sources SET payload=NULL WHERE batch IN (SELECT id FROM batches WHERE pending=1)"
    )
    db.execute(
        "UPDATE batches SET pending=0,phase='retired',reason='data_replaced' WHERE pending=1"
    )


def _retire_replies(db: sqlite3.Connection) -> None:
    db.execute(
        "UPDATE reply_parts SET payload=NULL,state='skipped',error='data_replaced' WHERE state='pending'"
    )
    db.execute("UPDATE replies SET ready=0 WHERE ready=1")


def _retire_notifications(db: sqlite3.Connection) -> None:
    # Suppress generation as well as presentation. A receipt for an already
    # displayed item survives, but it cannot become memory in a different store.
    db.execute(
        """UPDATE notifications SET generation_status='suppressed', diagnostic='data_replaced',
           version=version+1 WHERE notification_id IN (
           SELECT notification_id FROM notification_deliveries WHERE channel='pet'
           AND json_extract(state_json,'$.status') IN ('pending','prepared'))"""
    )
    db.execute(
        """UPDATE notification_deliveries SET state_json=json_set(state_json,'$.status','invalidated')
           WHERE channel='pet' AND json_extract(state_json,'$.status') IN ('pending','prepared')"""
    )
    db.execute(
        """UPDATE notification_deliveries SET state_json=json_set(state_json,'$.memoryStatus','discarded')
           WHERE channel='pet' AND json_extract(state_json,'$.presentedAt') IS NOT NULL
           AND json_extract(state_json,'$.memoryStatus')='pending'"""
    )


def _retire_shares(db: sqlite3.Connection) -> None:
    # A queued first contact has no destination yet. It must not pick one in
    # imported history. A possibly sent part keeps its unknown external result.
    db.execute(
        """UPDATE deliveries SET
           conversation_state=CASE WHEN conversation_state='queued' THEN 'cancelled' ELSE conversation_state END,
           im_state=CASE im_state WHEN 'pending' THEN 'cancelled' WHEN 'sending' THEN 'unknown' ELSE im_state END,
           error=CASE WHEN im_state IN ('unknown','delivered') THEN error ELSE 'data_replaced' END
           WHERE conversation_state='queued' OR im_state IN ('pending','sending')"""
    )
    if "feedback_state" in _columns(db, "deliveries"):
        db.execute(
            "UPDATE deliveries SET feedback_state='unavailable' WHERE feedback_state='pending'"
        )


def _retire_scheduled(db: sqlite3.Connection, now: str) -> None:
    db.execute(
        """UPDATE scheduled_occurrences SET state='terminal',
           outcome=CASE WHEN state IN ('pending','claimed') THEN 'skipped' ELSE 'interrupted' END,
           reason_code='data_replaced',claim_until=NULL,finished_at=?,updated_at=?
           WHERE state IN ('pending','claimed','submitted','running')""",
        (now, now),
    )
    if _has(db, "scheduled_notifications"):
        db.execute(
            "UPDATE scheduled_notification_deliveries SET state='skipped',error_kind='data_replaced',"
            "updated_at=? WHERE state='pending'",
            (now,),
        )
        db.execute(
            "UPDATE scheduled_notifications SET state=CASE WHEN state='ready' THEN 'settled' "
            "ELSE 'skipped' END,reason='data_replaced' "
            "WHERE state IN ('pending','ready')"
        )


def _retire_reminders(db: sqlite3.Connection, now: str) -> None:
    db.execute(
        """UPDATE reminder_occurrences SET invalidated_at=?,invalidation_reason='data_replaced',
           claim_until=NULL,next_attempt_at=NULL,updated_at=?,
           agent_response_status=CASE WHEN agent_response_status='pending' THEN 'skipped'
           ELSE agent_response_status END
           WHERE state IN ('pending','claimed','failed') AND invalidated_at IS NULL""",
        (now, now),
    )
    if _has(db, "reminder_occurrence_deliveries"):
        db.execute(
            "UPDATE reminder_occurrence_deliveries SET state='skipped',error_kind='data_replaced',"
            "updated_at=? WHERE state='pending'",
            (now,),
        )


def _advance_schedules(
    db: sqlite3.Connection,
    table: str,
    now: datetime,
    valid: Callable[[str | None, bool, bool], bool],
    sessions: dict[str, str],
) -> None:
    reminder = table == "reminders"
    target = "origin_session_id" if reminder else "target_session_id"
    columns = _columns(db, table)
    if not reminder and target not in columns:
        # The pre-target schema already requires confirmation on its next upgrade.
        return
    for row in db.execute(f"SELECT * FROM {table} WHERE status='active'").fetchall():
        sid = row[target] if target in columns else None
        uses_im = reminder or ("notify_bound_im" in columns and bool(row["notify_bound_im"]))
        if not valid(sid, uses_im, reminder):
            if not reminder and sid:
                # Keep the former target as history only. A non-null live
                # target would let "run now" bypass the required reselection.
                db.execute(
                    """CREATE TABLE IF NOT EXISTS scheduled_replaced_targets (
                        task_id TEXT NOT NULL, revision INTEGER NOT NULL, session_id TEXT NOT NULL,
                        session_created_at TEXT, replaced_at TEXT NOT NULL,
                        PRIMARY KEY(task_id,revision))"""
                )
                db.execute(
                    "INSERT INTO scheduled_replaced_targets VALUES(?,?,?,?,?)",
                    (row["id"], row["revision"], sid, sessions.get(sid), now.isoformat()),
                )
            pause = (
                "status='disabled'"
                if reminder
                else "status='paused',target_session_id=NULL,pause_reason='target_confirmation_required'"
            )
            db.execute(
                f"UPDATE {table} SET {pause},next_fire_at_utc=NULL,revision=revision+1,"
                "updated_at=? WHERE id=? AND status='active'",
                (now.isoformat(), row["id"]),
            )
            continue
        if not row["next_fire_at_utc"]:
            continue
        due = datetime.fromisoformat(row["next_fire_at_utc"])
        if due > now:
            continue
        # A missed trigger without a row is still old work. Keep the original
        # recurrence's limits, skipping the elapsed window without dispatch.
        window = advance_due_window(
            schedule_from_dict(json.loads(row["schedule_json"])),
            due,
            now,
            generated_count=row["fire_count"],
        )
        db.execute(
            f"UPDATE {table} SET status=?,next_fire_at_utc=?,fire_count=fire_count+?,"
            "revision=revision+1,updated_at=? WHERE id=? AND status='active'",
            (
                "active" if window.next_fire_at else "exhausted",
                window.next_fire_at.astimezone(UTC).isoformat() if window.next_fire_at else None,
                window.due_count,
                now.isoformat(),
                row["id"],
            ),
        )


def retire(
    settings: BridgeSettings,
    files: dict[str, str],
    now: datetime,
    valid: Callable[[str | None, bool, bool], bool],
    outcomes: dict[str, tuple[str, str]],
    sessions: dict[str, str],
) -> int:
    if inventory(settings) != files:
        raise ValueError("local migration ledger changed")
    timestamp = now.isoformat()
    paused = 0
    for table, path in _ledgers(settings).items():
        if table not in files:
            continue
        with _open(path, table, write=True) as db:
            if table == "batches":
                _retire_inbox(db)
            elif table == "replies":
                _retire_replies(db)
            elif table == "deliveries":
                _retire_shares(db)
            elif table == "notifications":
                _retire_notifications(db)
            elif table == "session_requests":
                db.executemany(
                    "UPDATE session_requests SET status='terminal',outcome=?,"
                    "reason_code=?,finished_at=? WHERE run_id=? AND status!='terminal'",
                    [
                        (outcome, reason, timestamp, key)
                        for key, (outcome, reason) in outcomes.items()
                    ],
                )
            elif table in ("scheduled_tasks", "reminders"):
                if table == "scheduled_tasks":
                    for row in db.execute(
                        "SELECT id,run_id FROM scheduled_occurrences WHERE state IN ('submitted','running')"
                    ).fetchall():
                        outcome, reason = outcomes[row["run_id"]]
                        db.execute(
                            "UPDATE scheduled_occurrences SET state='terminal',outcome=?,reason_code=?,"
                            "finished_at=?,updated_at=?,claim_until=NULL WHERE id=?",
                            (outcome, reason, timestamp, timestamp, row["id"]),
                        )
                    _retire_scheduled(db, timestamp)
                else:
                    _retire_reminders(db, timestamp)
                _advance_schedules(db, table, now, valid, sessions)
                paused += db.execute(
                    f"SELECT count(*) FROM {table} WHERE status IN ('paused','disabled') AND updated_at=?",
                    (timestamp,),
                ).fetchone()[0]
    return paused
