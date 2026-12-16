"""The submission, session journal and scheduled receipt can fail independently."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest
from agent.runtime import RunCancelResult, RunHandle, RunOutcome, RunSnapshot, RunStatus
from agent.scheduled_tasks import (
    ScheduledOccurrence,
    ScheduledOccurrenceOutcome,
    ScheduledTaskService,
    ScheduledTaskStore,
)
from agent.scheduling import OnceSchedule
from agent.session_requests.errors import SessionRequestError
from agent.sessions import SessionCorruptError, SessionPersistError
from agent_bridge.scheduled_tasks import ScheduledRunTracker
from agent_bridge.session_bridge import PersistentBootstrap
from agent_bridge.session_requests import SessionRequestService
from fastapi import HTTPException
from test_human_input import make_runtime
from test_startup_input_contention import RecordingModel

from llm_providers import LanguageModel

# The contract is the exact ordering of callbacks, not a model-start latency.
_DEADLOCK_GUARD = 20


def _scheduled(tmp_path: Path) -> ScheduledOccurrence:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    tasks = ScheduledTaskStore(tmp_path / "tasks.db")
    planner = ScheduledTaskService(tasks, clock=lambda: now)
    task = planner.create(
        name="daily",
        instruction="report",
        target_session_id="room",
        schedule=OnceSchedule(datetime(2027, 1, 1), "UTC"),
        persona_name="default",
        model_id="deepseek/deepseek-chat",
    )
    planner.run_now(task.id)
    occurrence = tasks.claim_pending(now)[0].occurrence
    return tasks.mark_submitted(occurrence.id, now=now, skill_source=None, skill_version=None)


def test_second_writer_losing_admission_cannot_submit_or_finish_the_first_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    manager.create("default", runtime.default_model, session_id="room")
    requests = SessionRequestService(runtime)
    admit = requests.store.admit

    def raced(*args: Any) -> bool:
        assert admit(*args)  # Another submitter registered the receipt since the initial lookup.
        return admit(*args)

    monkeypatch.setattr(requests.store, "admit", raced)
    try:
        with pytest.raises(HTTPException) as conflict:
            requests.submit(
                boot=PersistentBootstrap("room", "report", "default", runtime.default_model),
                run_id="original",
                user_event_id="message",
            )
        assert conflict.value.status_code == 409
        assert isinstance(conflict.value.detail, dict)
        assert conflict.value.detail["error"] == "request_already_accepted"
        assert engine.get_run_snapshot("original") is None
        receipt = requests.store.get("original")
        assert receipt and receipt["status"] == "queued"
    finally:
        manager.close()


@pytest.mark.parametrize("lost_handle", [False, True])
def test_result_before_submit_returns_survives_lost_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost_handle: bool
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    manager.create("default", runtime.default_model, session_id="room")
    requests = SessionRequestService(runtime)
    occurrence = _scheduled(tmp_path)
    tasks = ScheduledTaskStore(tmp_path / "tasks.db")
    tracker = ScheduledRunTracker(tasks, scheduled_lookup=requests.scheduled_terminal)
    run_id = occurrence.run_id
    assert run_id
    boot = PersistentBootstrap("room", "report", "default", runtime.default_model)
    finished = threading.Event()
    start = requests._start_execution
    observe = requests.store.observe

    def unavailable(snapshot: RunSnapshot) -> None:
        if snapshot.status is RunStatus.TERMINAL:
            finished.set()
        raise sqlite3.OperationalError("database is locked")

    def finish_before_return(**kwargs: Any) -> RunHandle:
        handle = start(**kwargs)
        assert finished.wait(_DEADLOCK_GUARD)
        assert handle.terminal and handle.terminal.outcome is RunOutcome.COMPLETED
        if lost_handle:
            raise OSError("submit reply lost")
        return handle

    def submit() -> RunHandle:
        return requests.submit(
            boot=boot,
            run_id=run_id,
            user_event_id=f"scheduled:{occurrence.id}",
            source={"kind": "scheduled_task", "occurrence_id": occurrence.id},
            detached=True,
        )

    engine.start()
    try:
        monkeypatch.setattr(requests.store, "observe", unavailable)
        monkeypatch.setattr(requests, "_start_execution", finish_before_return)
        if lost_handle:
            with pytest.raises(OSError, match="submit reply lost"):
                submit()
            tracker.submission_uncertain(occurrence)
        else:
            tracker.track(occurrence.id, submit())
        assert requests.terminal_receipt(run_id) is None
        with pytest.raises(HTTPException) as conflict:
            submit()
        assert conflict.value.status_code == 409
        assert isinstance(conflict.value.detail, dict)
        assert conflict.value.detail["error"] == "request_already_finished"

        def lost_ack(value: RunSnapshot) -> None:
            observe(value)
            raise OSError("receipt reply lost")

        write = Mock(side_effect=lost_ack)
        monkeypatch.setattr(requests.store, "observe", write)
        with monkeypatch.context() as patch:
            patch.setattr(
                runtime.persistent_store,
                "confirm_journal_version",
                Mock(side_effect=SessionPersistError("sync failed")),
            )
            with pytest.raises(SessionPersistError, match="sync failed"):
                tracker.reconcile(occurrence)
            write.assert_not_called()
        with pytest.raises(OSError, match="receipt reply lost"):
            tracker.reconcile(occurrence)
        assert tasks.get_occurrence(occurrence.id).outcome is None
        tracker.reconcile(occurrence)
        assert tasks.get_occurrence(occurrence.id).outcome is ScheduledOccurrenceOutcome.COMPLETED
        assert requests.terminal_receipt(run_id) == ("completed", "end_turn")
        assert write.call_count == len(model.calls) == 1
    finally:
        engine.stop()
        manager.close()


def test_scheduled_recovery_requires_matching_receipt_and_confirmed_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    requests = SessionRequestService(runtime)
    occurrence = _scheduled(tmp_path)
    run_id = occurrence.run_id
    assert run_id
    requests.store.admit(
        run_id,
        "room",
        f"scheduled:{occurrence.id}",
        {"source": {"kind": "scheduled_task", "occurrence_id": occurrence.id}},
    )
    try:
        reopened = SessionRequestService(runtime)
        with pytest.raises(ValueError, match="identity_conflict"):
            reopened.scheduled_terminal(replace(occurrence, id="other"), restarted=True)
        with monkeypatch.context() as patch:
            patch.setattr(reopened, "_terminal", Mock(side_effect=OSError("read failed")))
            with pytest.raises(OSError, match="read failed"):
                reopened.scheduled_terminal(occurrence, restarted=True)
        assert reopened.terminal_receipt(run_id) is None
        assert reopened.scheduled_terminal(occurrence) is None
        assert reopened.scheduled_terminal(occurrence, admission_unconfirmed=True) is None
        assert reopened.scheduled_terminal(occurrence, restarted=True) == (
            "interrupted",
            "bridge_restarted_after_submit",
        )
        assert reopened.terminal_receipt(run_id) == ("interrupted", "bridge_restarted_after_submit")
    finally:
        manager.close()


def test_torn_tail_cannot_authorize_a_missing_terminal_on_restart(tmp_path: Path) -> None:
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    manager.create("default", runtime.default_model, session_id="room")
    requests = SessionRequestService(runtime)
    occurrence = _scheduled(tmp_path)
    try:
        with (runtime.settings.sessions_dir / "room.jsonl").open("ab") as journal:
            journal.write(b'{"type":"run_terminal","uuid":"partial')
        with pytest.raises(SessionCorruptError):
            requests.scheduled_terminal(occurrence, restarted=True)
    finally:
        manager.close()


def test_pre_submit_read_lock_only_proves_rejection_after_ledger_reopens(tmp_path: Path) -> None:
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    requests = SessionRequestService(runtime)
    occurrence = _scheduled(tmp_path)
    run_id = occurrence.run_id
    assert run_id
    try:
        with closing(sqlite3.connect(requests.store.path)) as lock:
            lock.execute("BEGIN EXCLUSIVE")
            with pytest.raises(SessionRequestError) as blocked:
                requests.submit(
                    boot=PersistentBootstrap("room", "report", "default", runtime.default_model),
                    run_id=run_id,
                    user_event_id=f"scheduled:{occurrence.id}",
                )
            assert blocked.value.kind == "request_admission_unconfirmed"
            with pytest.raises(sqlite3.OperationalError):
                requests.scheduled_terminal(occurrence, admission_unconfirmed=True)
        assert requests.scheduled_terminal(occurrence) is None
        assert requests.scheduled_terminal(occurrence, admission_unconfirmed=True) == (
            "rejected",
            "request_admission_failed",
        )
        assert engine.get_run_snapshot(run_id) is None
    finally:
        manager.close()


def test_legacy_terminal_occurrence_repairs_only_a_matching_receipt(tmp_path: Path) -> None:
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    occurrence = _scheduled(tmp_path)
    tasks = ScheduledTaskStore(tmp_path / "tasks.db")
    requests = SessionRequestService(runtime)
    run_id = occurrence.run_id
    assert run_id
    for run in (run_id, "unrelated"):
        requests.store.admit(
            run,
            "room",
            f"scheduled:{occurrence.id}",
            {"source": {"kind": "scheduled_task", "occurrence_id": occurrence.id}},
        )
    try:
        completed = tasks.mark_terminal(
            occurrence.id,
            outcome=ScheduledOccurrenceOutcome.CANCELLED,
            reason_code="user_cancelled",
            now=occurrence.updated_at,
        )
        reopened = SessionRequestService(replace(runtime, scheduled_task_store=tasks))
        with pytest.raises(ValueError, match="outcome_conflict"):
            reopened.scheduled_terminal(replace(completed, reason_code="unrelated"))
        assert reopened.terminal_receipt(run_id) == ("cancelled", "user_cancelled")
        assert reopened.terminal_receipt("unrelated") is None
    finally:
        manager.close()


def test_short_receipt_and_output_ignore_unrelated_request_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    manager.create("default", runtime.default_model, session_id="room")
    requests = SessionRequestService(runtime)
    writes = Mock(wraps=requests.store.observe)
    monkeypatch.setattr(requests.store, "observe", writes)
    done, published = threading.Event(), threading.Event()
    engine.add_terminal_observer(lambda _: published.set())
    seen = Mock()
    requests.add_output_listener(Mock(side_effect=OSError("observer unavailable")))
    requests.add_output_listener(seen)
    requests.add_terminal_listener(lambda *_: done.set())
    engine.start()
    try:
        with closing(sqlite3.connect(requests.store.path)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            receipt = requests.receive_human(
                boot=PersistentBootstrap("room", "hello", "default", runtime.default_model),
                run_id="ordinary",
                user_event_id="message",
            )
            assert done.wait(_DEADLOCK_GUARD) and published.wait(_DEADLOCK_GUARD)
        snapshot = engine.get_run_snapshot(receipt.run_id)
        assert snapshot and snapshot.outcome is RunOutcome.COMPLETED
        assert len(model.calls) == 1 and seen.called
        writes.assert_not_called()
        broker, commands = Mock(), Mock()
        requests.runtime = replace(runtime, approval_broker=broker, command_runtime=commands)
        result, prior = requests.cancel("room", receipt.run_id)
        assert result is RunCancelResult.ALREADY_TERMINAL and prior == snapshot
        broker.cancel_run.assert_not_called()
        commands.terminate_run.assert_not_called()
        with pytest.raises(ValueError, match="request_id_conflict"):
            requests.submit(
                boot=PersistentBootstrap("room", "other", "default", runtime.default_model),
                run_id=receipt.run_id,
                user_event_id="unrelated",
            )
        assert requests.store.get(receipt.run_id) is None
    finally:
        engine.stop()
        manager.close()
