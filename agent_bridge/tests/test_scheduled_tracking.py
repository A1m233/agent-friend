"""Execution, receipt and occurrence writes fail independently."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from agent.runtime import AgentRuntime, RunHandle, RunOutcome, RunRequest, RunSnapshot, UserEvent
from agent.scheduled_tasks import (
    ScheduledOccurrence,
    ScheduledOccurrenceClaim,
    ScheduledOccurrenceOutcome,
    ScheduledOccurrenceState,
    ScheduledTaskDriver,
    ScheduledTaskError,
    ScheduledTaskService,
    ScheduledTaskStore,
)
from agent.scheduling import OnceSchedule
from agent.sessions.events import run_terminal_event
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.protocols.im.provider import OutboundSendResult
from agent_bridge.scheduled_tasks import ScheduledRunTracker, ScheduledTaskRunOrchestrator
from agent_bridge.scheduled_tasks.notifications import ScheduledIMNotifications
from agent_bridge.session_requests import SessionRequestService
from agent_bridge.settings import BridgeSettings

from agent import JsonlSessionStore, Session, SessionManager

NOW = datetime(2026, 12, 1, 8, tzinfo=UTC)
DUE = NOW + timedelta(hours=1)


def wait_for(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def pair(store: ScheduledTaskStore) -> ScheduledTaskService:
    service = ScheduledTaskService(store, clock=lambda: NOW)
    for name in ("a", "b"):
        task = service.create(
            name=name,
            target_session_id="session",
            instruction=name,
            schedule=OnceSchedule(DUE.replace(tzinfo=None), "UTC"),
            persona_name="default",
            model_id="test/model",
            notify_bound_im=True,
        )
        service.run_now(task.id)
    return service


def submitted(
    store: ScheduledTaskStore, *, created_at: datetime | None = None
) -> list[ScheduledOccurrence]:
    return [
        store.mark_submitted(
            claim.occurrence.id,
            now=NOW,
            skill_source=None,
            skill_version=None,
            claim=claim.occurrence,
            session_created_at=created_at,
        )
        for claim in store.claim_pending(NOW)
    ]


def handle(item: ScheduledOccurrence) -> RunHandle:
    assert item.session_id and item.run_id
    result = RunHandle(
        RunRequest(
            event=UserEvent(session_id=item.session_id, user_input="scheduled"),
            run_id=item.run_id,
            metadata={"protocol": "session_request"},
        ),
        primary_consumer=False,
    )
    result.publish_initial()
    result.mark_running()
    return result


@pytest.mark.parametrize("locked", [False, True])
def test_two_terminals_survive_sqlite_writer_and_next_plan_point(
    tmp_path: Path, locked: bool
) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    tracker = ScheduledRunTracker(store, poll_seconds=0.01, max_tracked=2)
    tracker.start()
    try:
        pair(store)
        first, second = submitted(store)
        handles = {item.id: handle(item) for item in (first, second)}
        with closing(sqlite3.connect(store.path)) as writer:
            if locked:
                writer.execute("BEGIN IMMEDIATE")
            for key, run in handles.items():
                run.finish_once(RunOutcome.COMPLETED, reason_code="end_turn")
                tracker.track(key, run)
            if locked:
                wait_for(lambda: tracker.diagnostics()["pending"] == 2)
                assert not tracker.update_idle()
                assert tracker.capacity() == 0
                assert tracker.diagnostics()["last_error"] == "OperationalError"
                assert tracker.diagnostics()["oldest_pending_at"]
                assert tracker.diagnostics()["retry_in_seconds"] is not None
                writer.rollback()
            # Deliberately don't wait for the next tracker poll after unlock.
            store.create_due_occurrences(DUE)
            wait_for(lambda: tracker.capacity() == 2)
            store.create_due_occurrences(DUE + timedelta(seconds=2))
        for item in (first, second):
            current, previous = store.list_occurrences(item.task_id)
            assert current.state == "pending" and current.scheduled_at_utc == DUE
            assert previous.id == item.id and previous.outcome == "completed"
            assert previous.started_at == handles[item.id].snapshot().started_at
            assert previous.finished_at == handles[item.id].snapshot().finished_at
        assert tracker.diagnostics()["pending"] == 0
        assert tracker.update_idle()
        assert not tracker.diagnostics()["last_error"]
    finally:
        assert tracker.stop()


def test_one_unreadable_result_defers_only_that_plan_and_never_queues_manual_retry(
    tmp_path: Path,
) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    blocked = ""

    def lookup(
        item: ScheduledOccurrence,
        *,
        restarted: bool = False,
        snapshot: RunSnapshot | None = None,
        admission_unconfirmed: bool = False,
    ) -> tuple[str, str]:
        if item.id == blocked:
            raise OSError("one unavailable receipt")
        return "completed", "end_turn"

    tracker = ScheduledRunTracker(store, scheduled_lookup=lookup, poll_seconds=0.01)
    tracker.start()
    try:
        service = pair(store)
        first, second = submitted(store)
        blocked = first.id
        for item in (first, second):
            run = handle(item)
            run.finish_once(RunOutcome.COMPLETED, reason_code="end_turn")
            tracker.track(item.id, run)
        wait_for(
            lambda: tracker.diagnostics()["pending"] == 1 and tracker.diagnostics()["tracked"] == 1
        )
        with pytest.raises(ScheduledTaskError, match="确认"):
            service.run_now(first.task_id)
        assert len(store.create_due_occurrences(DUE)) == 1
        assert store.get_task(first.task_id).next_fire_at_utc == DUE
        assert len(store.list_occurrences(first.task_id)) == 1
        assert store.list_occurrences(second.task_id)[0].state == "pending"
        assert store.next_wakeup_at() == DUE
        assert store.claim_pending(DUE)[0].task.id == second.task_id
        assert store.next_wakeup_at() == DUE + timedelta(seconds=1)
        blocked = ""
        wait_for(lambda: tracker.diagnostics()["tracked"] == 0)
        assert len(store.create_due_occurrences(DUE + timedelta(seconds=1))) == 1
        assert store.list_occurrences(first.task_id)[0].state == "pending"
    finally:
        blocked = ""
        assert tracker.stop()


def test_ack_lost_after_commit_is_checked_before_rewrite_and_im_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    sessions = JsonlSessionStore(tmp_path / "sessions")
    sessions.create(
        Session.new("test", "default", "test/model", session_id="session", created_at=NOW)
    )
    im = Mock()
    im.presence_snapshots.return_value = [
        SimpleNamespace(
            session_id="session",
            destination_id="qq|bot|c2c|user|session",
            binding_id="original",
            session_created_at=NOW,
        )
    ]
    im.send_proactive.return_value = OutboundSendResult("delivered")
    worker = ScheduledIMNotifications(store, sessions, im)
    tracker = ScheduledRunTracker(store, notifications=worker, poll_seconds=0.01)
    original = store.mark_terminal
    writes = []

    def lost_ack(key: str, **kwargs: Any) -> None:
        original(key, **kwargs)
        writes.append(key)
        raise OSError("commit acknowledgement lost")

    monkeypatch.setattr(store, "mark_terminal", lost_ack)
    tracker.start()
    try:
        pair(store)
        first, second = submitted(store, created_at=NOW)
        for item in (first, second):
            run = handle(item)
            run.finish_once(RunOutcome.COMPLETED, reason_code="end_turn")
            tracker.track(item.id, run)
        wait_for(
            lambda: tracker.diagnostics()["tracked"] == 0 and im.send_proactive.call_count == 2
        )
        assert sorted(writes) == sorted([first.id, second.id])
    finally:
        assert tracker.stop()
    reopened = ScheduledTaskStore(store.path)
    assert reopened.recover_startup(DUE)["interrupted_runs"] == 0
    ScheduledIMNotifications(reopened, sessions, im).deliver_pending()
    assert im.send_proactive.call_count == 2


def test_startup_rechecks_journal_and_receipt_individually_outside_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    pair(store)
    first, second = submitted(store)
    assert first.run_id and second.run_id
    sessions = JsonlSessionStore(tmp_path / "sessions")
    sessions.create(Session.new("test", "default", "test/model", session_id="session"))
    sessions.append_events(
        "session",
        [
            run_terminal_event(
                run_id=first.run_id,
                status="completed",
                reason_code="end_turn",
                owner_runtime_instance_id="old",
            )
        ],
    )
    manager = SessionManager(sessions)
    runtime = cast(
        BridgeRuntime,
        SimpleNamespace(
            settings=BridgeSettings(sessions_dir=tmp_path / "sessions", memory_enabled=False),
            persistent_session_manager=manager,
            persistent_store=sessions,
            scheduled_task_store=store,
            agent_runtime=None,
        ),
    )
    requests = SessionRequestService(runtime)
    for original in (first, second):
        assert original.run_id
        requests.store.admit(
            original.run_id,
            "session",
            f"scheduled:{original.id}",
            {"source": {"kind": "scheduled_task", "occurrence_id": original.id}},
        )
    reopened = SessionRequestService(runtime)
    assert not reopened.terminal_receipt(first.run_id)
    original_lookup = reopened._terminal
    unavailable = True

    def lookup(sid: str, run_id: str, **kwargs: Any) -> tuple[str, str] | None:
        with closing(sqlite3.connect(store.path, timeout=0)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.rollback()
        if run_id == first.run_id and unavailable:
            raise OSError("transient journal failure")
        return original_lookup(sid, run_id, **kwargs)

    monkeypatch.setattr(reopened, "_terminal", lookup)
    tracker = ScheduledRunTracker(store, scheduled_lookup=reopened.scheduled_terminal)
    try:
        tracker.start()
        wait_for(lambda: tracker.diagnostics()["pending"] == 1)
        assert store.get_occurrence(first.id).state == "submitted"
        assert store.get_occurrence(second.id).outcome == "interrupted"
        assert reopened.terminal_receipt(second.run_id) == (
            "interrupted",
            "bridge_restarted_after_submit",
        )
        unavailable = False
        wait_for(lambda: tracker.diagnostics()["tracked"] == 0)
        assert reopened.terminal_receipt(first.run_id) == ("completed", "end_turn")
        assert store.get_occurrence(first.id).outcome == "completed"
        assert not store.claim_pending(NOW)
    finally:
        unavailable = False
        assert tracker.stop()
        manager.close()


def test_unknown_submission_and_pre_submit_failure_never_overwrite_a_submitted_run(
    tmp_path: Path,
) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    calls: list[str] = []
    results: dict[str, tuple[str, str]] = {}
    requests = Mock()

    def submit(**kwargs: Any) -> RunHandle:
        calls.append(kwargs["run_id"])
        if len(calls) == 1:
            raise OSError("lost after dispatch")
        run = handle(store.get_occurrence(kwargs["source"]["occurrence_id"]))
        run.finish_once(RunOutcome.COMPLETED, reason_code="end_turn")
        return run

    requests.submit.side_effect = submit
    manager = SessionManager(JsonlSessionStore(tmp_path / "sessions"))
    tracker = ScheduledRunTracker(store, terminal_lookup=results.get, poll_seconds=0.01)
    runner = ScheduledTaskRunOrchestrator(
        store=store,
        sessions=manager,
        tracker=tracker,
        agent_runtime=Mock(spec=AgentRuntime),
        skill_service=None,
        request_service=requests,
    )
    tracker.start()
    try:
        pair(store)
        claims = tuple(store.claim_pending(NOW))
        first, second = (claim.occurrence for claim in claims)
        runner.dispatch_batch(claims)
        runner.dispatch_batch(claims)
        wait_for(
            lambda: tracker.diagnostics()["pending"] == 1 and tracker.diagnostics()["tracked"] == 1
        )
        assert store.get_occurrence(first.id).state == "submitted"
        assert store.get_occurrence(second.id).outcome == "completed"
        assert first.run_id and calls == [first.run_id, second.run_id]
        results[first.run_id] = ("completed", "end_turn")
        wait_for(lambda: tracker.diagnostics()["tracked"] == 0)
        assert store.get_occurrence(first.id).outcome == "completed"
        assert len(calls) == 2
    finally:
        assert tracker.stop()
        manager.close()


def test_driver_bounds_claims_and_respects_quiesce_and_submitted_ownership(tmp_path: Path) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    pair(store)
    accepting = True
    capacity = 0
    called = []

    def dispatch(claims: tuple[ScheduledOccurrenceClaim, ...]) -> None:
        item = claims[0].occurrence
        called.append(item.id)
        if len(called) == 1:
            store.mark_submitted(item.id, now=NOW, skill_source=None, skill_version=None)
        raise OSError("after or before submission")

    driver = ScheduledTaskDriver(
        store, dispatch, capacity=lambda: capacity, accepting=lambda: accepting
    )
    assert driver.run_due(NOW) == 0 and not called
    capacity = 1
    accepting = False
    assert driver.run_due(NOW) == 0 and not called
    accepting = True
    driver.run_due(NOW)
    assert (
        len(called) == 1
        and store.get_occurrence(called[0]).state == ScheduledOccurrenceState.SUBMITTED
    )
    driver.run_due(NOW)
    assert (
        len(called) == 2
        and store.get_occurrence(called[1]).outcome == ScheduledOccurrenceOutcome.FAILED
    )


def test_lost_submission_marker_reply_does_not_dispatch_or_reclaim_committed_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    pair(store)
    requests = Mock()
    manager = SessionManager(JsonlSessionStore(tmp_path / "sessions"))
    lookup = Mock(return_value=("rejected", "request_admission_failed"))
    tracker = ScheduledRunTracker(store, scheduled_lookup=lookup)
    runner = ScheduledTaskRunOrchestrator(
        store=store,
        sessions=manager,
        tracker=tracker,
        agent_runtime=Mock(spec=AgentRuntime),
        skill_service=None,
        request_service=requests,
    )
    tracker.start()
    try:
        before, after = store.claim_pending(NOW)
        original = store.mark_submitted

        def interrupted(key: str, **kwargs: Any) -> None:
            if key == after.occurrence.id:
                original(key, **kwargs)
            raise sqlite3.OperationalError("write unconfirmed")

        monkeypatch.setattr(store, "mark_submitted", interrupted)
        runner.dispatch_batch((before, after))
        wait_for(lambda: tracker.diagnostics()["tracked"] == 0)
        requests.submit.assert_not_called()
        lookup.assert_called_once()
        assert lookup.call_args.kwargs["admission_unconfirmed"]
        assert store.get_occurrence(after.occurrence.id).outcome == "rejected"
        reclaimed = store.claim_pending(NOW + timedelta(minutes=1))
        assert [claim.occurrence.id for claim in reclaimed] == [before.occurrence.id]
        assert reclaimed[0].occurrence.run_id == before.occurrence.run_id
    finally:
        assert tracker.stop()
        manager.close()


def test_quiesce_during_batch_returns_only_unsubmitted_tail_for_resume(tmp_path: Path) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    pair(store)
    accepting = True
    runs: list[str] = []

    def dispatch(claims: tuple[ScheduledOccurrenceClaim, ...]) -> None:
        nonlocal accepting
        item = claims[0].occurrence
        store.mark_submitted(item.id, now=NOW, skill_source=None, skill_version=None, claim=item)
        runs.append(item.id)
        accepting = False

    driver = ScheduledTaskDriver(store, dispatch, accepting=lambda: accepting)
    assert driver.run_due(NOW) == 1
    assert driver.next_wakeup_at() is None
    accepting = True
    assert driver.next_wakeup_at() == NOW
    assert driver.run_due(NOW) == 1
    assert len(set(runs)) == 2


def test_stale_claim_cannot_fail_reclaimed_work(tmp_path: Path) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    pair(store)
    stale = store.claim_pending(NOW)
    store.release_claims(stale, NOW)
    fresh = store.claim_pending(NOW + timedelta(seconds=1))
    for old in stale:
        with pytest.raises(ScheduledTaskError, match="领取"):
            store.mark_submitted(
                old.occurrence.id,
                now=NOW,
                skill_source=None,
                skill_version=None,
                claim=old.occurrence,
            )
    for current in fresh:
        assert store.get_occurrence(current.occurrence.id) == current.occurrence


def test_tracker_retries_bounded_shutdown_and_never_overwrites_conflict(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    tracker = ScheduledRunTracker(store, poll_seconds=60)
    tracker.start()
    pair(store)
    first, second = submitted(store)
    writes = Mock(wraps=store.mark_running)
    monkeypatch.setattr(store, "mark_running", writes)
    run = handle(first)
    tracker.track(first.id, run)
    wait_for(lambda: store.get_occurrence(first.id).state == "running")
    for _ in range(3):
        tracker.reconcile(first)
    assert writes.call_count == 1
    store.mark_terminal(
        second.id, outcome=ScheduledOccurrenceOutcome.FAILED, reason_code="old", now=NOW
    )
    other = handle(second)
    other.finish_once(RunOutcome.COMPLETED, reason_code="end_turn")
    tracker.track(second.id, other)
    wait_for(lambda: tracker.diagnostics()["last_error"] == "terminal_conflict")
    assert store.get_occurrence(second.id).reason_code == "old"
    run.finish_once(RunOutcome.COMPLETED, reason_code="end_turn")
    tracker.reconcile(first)
    wait_for(lambda: store.get_occurrence(first.id).outcome == "completed")
    assert not tracker.stop(0.1)
    assert tracker.diagnostics()["tracked"] == 1
    assert store.get_occurrence(second.id).reason_code == "old"


def test_tracker_stop_can_resume_only_pending_confirmations(tmp_path: Path) -> None:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    tracker = ScheduledRunTracker(store, poll_seconds=0.01)
    tracker.start()
    pair(store)
    first, second = submitted(store)
    with closing(sqlite3.connect(store.path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        for item in (first, second):
            run = handle(item)
            run.finish_once(RunOutcome.CANCELLED, reason_code="runtime_stopping")
            tracker.track(item.id, run)
        wait_for(lambda: tracker.diagnostics()["pending"] == 2)
        assert not tracker.stop(0.05)
        writer.rollback()
    assert tracker.stop(3)
    assert store.get_occurrence(first.id).outcome == "interrupted"
    assert store.get_occurrence(second.id).outcome == "interrupted"
    assert tracker.diagnostics()["tracked"] == 0
