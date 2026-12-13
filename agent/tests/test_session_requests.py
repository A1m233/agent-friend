import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agent.runtime.inbox import UserEvent
from agent.runtime.models import RunHandle, RunRequest
from agent.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore
from agent.scheduling import OnceSchedule
from agent.session_requests import SessionRequestStore


def test_pending_scheduled_receipts_survive_history_growth_without_scanning_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionRequestStore(tmp_path / "requests.db")
    task = {"source": {"kind": "scheduled_task", "task_id": "task"}, "text": "scheduled"}
    assert store.admit("old-pending", "s", "old-pending", task)
    assert store.admit("other-session-pending", "other", "other", task)

    def cost(session_id: str) -> tuple[list[str], int, int]:
        connect = sqlite3.connect
        statements: list[str] = []
        steps = 0

        def progress() -> int:
            nonlocal steps
            steps += 1
            return 0

        def count(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            db: sqlite3.Connection = connect(*args, **kwargs)
            db.set_progress_handler(progress, 1)
            db.set_trace_callback(statements.append)
            return db

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", count)
            items = store.pending_scheduled(session_id)
        return (
            [item["run_id"] for item in items],
            sum(s.lstrip().upper().startswith("SELECT") for s in statements),
            steps,
        )

    counts: list[tuple[int, int]] = []
    assert [r["run_id"] for r in store.pending_scheduled("s")] == ["old-pending"]
    # Same-session receipts include newer scheduled requests which already started, manual
    # queued requests, and queued scheduled requests whose input is already accepted.
    for start, stop in [(0, 10), (10, 5000)]:
        with store._connect() as db:
            for i in range(start, stop):
                status = ("terminal", "running", "queued", "queued")[i % 4]
                payload = {} if i % 4 == 2 else task
                db.execute(
                    "INSERT INTO session_requests (run_id, session_id, user_event_id, input_json,"
                    "status, input_accepted, created_at) VALUES (?, 's', ?, ?, ?, ?, ?)",
                    (f"later-{i}", str(i), json.dumps(payload), status, int(i % 4 == 3), "9999"),
                )
        ids, selects, hit = cost("s")
        none, missing_selects, miss = cost("absent")
        assert ids == ["old-pending"] and none == []
        assert selects == missing_selects == 1
        counts.append((hit, miss))
    assert all(large <= small + 15 for small, large in zip(counts[0], counts[1], strict=True))
    assert "old-pending" not in {r["run_id"] for r in store.list("s")}
    store.settle("old-pending", "cancelled")
    assert not store.pending_scheduled("s")


def test_pending_view_returns_every_waiting_request_in_order_after_upgrade(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    store = SessionRequestStore(path)
    task = {"source": {"kind": "scheduled_task"}}
    expected = [f"r-{i:03}" for i in range(105)]
    with store._connect() as conn:
        assert not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='request_pending_scheduled'"
        ).fetchone()
        conn.executemany(
            "INSERT INTO session_requests (run_id,session_id,user_event_id,input_json,status,created_at)"
            " VALUES (?,'s',?,?,'queued',?)",
            [(rid, rid, json.dumps(task), f"T{i:03}") for i, rid in enumerate(expected)],
        )
    reopened = SessionRequestStore(path)
    assert [r["run_id"] for r in reopened.pending_scheduled("s")] == expected
    assert [r["run_id"] for r in reopened.list("s")] == expected[-100:]
    assert [r["run_id"] for r in SessionRequestStore(path).pending_scheduled("s")] == expected


def test_receipt_is_idempotent_and_rejects_changed_input(tmp_path: Path) -> None:
    store = SessionRequestStore(tmp_path / "requests.db")
    payload = {"text": "hello", "options": {"attachments": [{"asset_id": "asset"}]}}
    assert store.admit("r", "s", "u", payload)
    assert not store.admit("r", "s", "u", payload)
    with pytest.raises(ValueError, match="request_id_conflict"):
        store.admit("r", "other", "u", payload)
    assert store.referenced_assets() == {"asset"}
    store.settle("r", "cancelled")
    assert not store.referenced_assets()


def test_receipt_recovery_does_not_replay_or_overwrite_completed(tmp_path: Path) -> None:
    path = tmp_path / "requests.db"
    store = SessionRequestStore(path)
    for run_id in ("queued", "persisted", "completed"):
        store.admit(run_id, "s", run_id, {"text": run_id})
    store.settle("completed", "completed", "end_turn")
    restored = SessionRequestStore(path)
    restored.recover(
        lambda _session, run: ("completed", "end_turn") if run == "persisted" else None
    )
    for run_id, outcome in (
        ("queued", "interrupted"),
        ("persisted", "completed"),
        ("completed", "completed"),
    ):
        receipt = restored.get(run_id)
        assert receipt is not None and receipt["outcome"] == outcome
    handle = RunHandle(
        RunRequest(event=UserEvent(session_id="s", user_input="queued"), run_id="queued")
    )
    handle.publish_initial()
    restored.observe(handle.snapshot())
    receipt = restored.get("queued")
    assert receipt is not None and receipt["status"] == "terminal"


def test_schedule_recovery_preserves_durable_request_outcome(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    service = ScheduledTaskService(store, clock=lambda: now)
    task = service.create(
        name="test",
        instruction="hello",
        target_session_id="s",
        schedule=OnceSchedule(datetime(2027, 1, 1), "UTC"),
        persona_name="default",
        model_id="fake",
    )
    occurrence = service.run_now(task.id)
    claimed = store.claim_pending(now)[0].occurrence
    store.mark_submitted(claimed.id, now=now, skill_source=None, skill_version=None)
    store.recover_startup(
        now, lambda run: ("completed", "end_turn") if run == claimed.run_id else None
    )
    assert store.get_occurrence(occurrence.id).outcome == "completed"


def test_legacy_tasks_are_paused_without_guessing_target(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store = ScheduledTaskStore(path)
    service = ScheduledTaskService(store, clock=lambda: now)
    task = service.create(
        name="legacy",
        instruction="hello",
        target_session_id="old-target",
        origin_session_id="creation-source",
        schedule=OnceSchedule(datetime(2027, 1, 1), "UTC"),
        persona_name="default",
        model_id="custom/legacy-model",
    )
    occurrence = service.run_now(task.id)
    with sqlite3.connect(path) as conn:
        snapshot = json.loads(
            conn.execute("SELECT task_snapshot_json FROM scheduled_occurrences").fetchone()[0]
        )
        snapshot.pop("target_session_id")
        snapshot.pop("request_options")
        conn.execute(
            "UPDATE scheduled_occurrences SET task_snapshot_json=?", (json.dumps(snapshot),)
        )
        for column in ("target_session_id", "request_options_json", "pause_reason"):
            conn.execute(f"ALTER TABLE scheduled_tasks DROP COLUMN {column}")
    migrated = ScheduledTaskStore(path)
    restored = migrated.get_task(task.id)
    assert restored.status == "paused" and restored.target_session_id is None
    assert restored.origin_session_id == "creation-source"
    assert restored.request_options.model is not None
    assert restored.request_options.model.model_id == "custom/legacy-model"
    assert migrated.claim_pending(now) == []
    assert migrated.get_occurrence(occurrence.id).reason_code == "target_confirmation_required"
    assert ScheduledTaskStore(path).get_task(task.id) == restored
