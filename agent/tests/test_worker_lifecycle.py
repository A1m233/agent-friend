from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from typing import Never

import pytest
from agent.runtime import AgentRuntime, RunHandle, RunOutcome, RunRequest, RunStatus, UserEvent
from agent.runtime.models import (
    ConsumerAbandonPolicy,
    RunCancelResult,
    RunPriority,
    RunSnapshot,
    RunTerminal,
)
from agent.runtime.scheduler import RunScheduler


def request(session: str, rid: str) -> RunRequest:
    return RunRequest(
        UserEvent(session_id=session, user_input="test"),
        run_id=rid,
        control_scope="desktop_text",
    )


def terminal(handle: RunHandle) -> RunTerminal:
    outcome = handle.wait(3)
    assert outcome is not None
    return outcome


def test_single_slot_is_owned_by_actual_worker_and_queue_can_be_reused() -> None:
    entered, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def execute(req: RunRequest, handle: RunHandle) -> None:
        calls.append(req.run_id)
        entered.set()
        assert release.wait(5)

    scheduler = RunScheduler(execute, max_workers=1, max_queued_runs=1, max_session_queue=1)
    scheduler.start()
    try:
        first = scheduler.submit(request("one", "a"))
        assert entered.wait(2)
        waiting = scheduler.submit(request("two", "b"))
        assert waiting.status is RunStatus.QUEUED
        assert waiting.snapshot().started_at is None
        for i in range(3):
            refused = scheduler.submit(request(str(i), str(i)))
            assert terminal(refused).reason_code == "queue_full"
        assert scheduler.activity_snapshot().running == scheduler.activity_snapshot().queued == 1
        waiting.abandon_consumer()
        assert terminal(waiting).outcome is RunOutcome.CANCELLED
        assert waiting.snapshot().started_at is None
        replacement = scheduler.submit(request("two", "c"))
        assert replacement.status is RunStatus.QUEUED
        assert not scheduler.stop(0.01)
        assert terminal(replacement).outcome is RunOutcome.CANCELLED
        assert scheduler.activity_snapshot().queued == 0
        assert not scheduler.start()
        assert not scheduler.resume_after_drain()
        release.set()
        assert terminal(first).outcome is RunOutcome.CANCELLED
        assert scheduler.stop()
        assert scheduler.start()
        assert terminal(scheduler.submit(request("two", "d"))).outcome is RunOutcome.COMPLETED
        assert calls == ["a", "d"]
    finally:
        release.set()
        assert scheduler.stop()


def test_cross_session_expiry_at_claim_and_deduplication_at_capacity() -> None:
    now = datetime.now(UTC)
    entered, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def execute(req: RunRequest, handle: RunHandle) -> None:
        calls.append(req.run_id)
        entered.set()
        assert release.wait(4)

    scheduler = RunScheduler(
        execute, max_workers=1, max_queued_runs=1, max_session_queue=1, now_factory=lambda: now
    )
    scheduler.start()
    try:
        first = scheduler.submit(request("one", "a"))
        assert entered.wait(2)

        def pending(rid: str) -> RunHandle:
            return scheduler.submit(
                RunRequest(
                    UserEvent(session_id="two", user_input="test"),
                    run_id=rid,
                    priority=RunPriority.PROACTIVE,
                    expires_at=now + timedelta(seconds=1),
                    dedupe_key="ambient",
                )
            )

        old = pending("b")
        current = pending("c")
        assert terminal(old).reason_code == "deduplicated"
        assert current.status is RunStatus.QUEUED
        now += timedelta(seconds=2)
        release.set()
        assert terminal(first).outcome is RunOutcome.COMPLETED
        assert terminal(current).outcome is RunOutcome.EXPIRED
        assert current.snapshot().started_at is None
        assert calls == ["a"]
    finally:
        release.set()
        assert scheduler.stop()


@pytest.mark.parametrize("same_session", [False, True])
def test_stop_removes_waiters_and_never_leaks_capacity(same_session: bool) -> None:
    entered, release = threading.Event(), threading.Event()

    def execute(req: RunRequest, handle: RunHandle) -> None:
        entered.set()
        assert release.wait(4)

    scheduler = RunScheduler(execute, max_workers=1, max_queued_runs=1, max_session_queue=1)
    scheduler.start()
    try:
        first = scheduler.submit(request("one", "a"))
        assert entered.wait(2)
        waiting = scheduler.submit(request("one" if same_session else "two", "b"))
        assert not scheduler.stop(0.01)
        assert terminal(waiting).outcome is RunOutcome.CANCELLED
        release.set()
        assert terminal(first).outcome is RunOutcome.CANCELLED
        assert scheduler.stop()
        assert scheduler.activity_snapshot().queued == 0
        scheduler.start()
        assert terminal(scheduler.submit(request("one", "c"))).outcome is RunOutcome.COMPLETED
    finally:
        release.set()
        assert scheduler.stop()


def test_terminal_publication_with_full_stream_does_not_block_successor() -> None:
    def execute(req: RunRequest, handle: RunHandle) -> None:
        if req.run_id == "a":
            for i in range(128):
                handle.emit(i)

    scheduler = RunScheduler(execute, max_workers=1)
    scheduler.start()
    try:
        first = scheduler.submit(request("s", "a"))
        assert terminal(first).outcome is RunOutcome.COMPLETED
        second = scheduler.submit(request("s", "b"))
        assert terminal(second).outcome is RunOutcome.COMPLETED
        assert list(first.events()) == list(range(128))
        assert not first.token.is_cancelled
    finally:
        assert scheduler.stop()


def test_slow_primary_and_async_reader_lost_wakeup_boundaries() -> None:
    async def scenario() -> None:
        handle = RunHandle(
            RunRequest(
                UserEvent(session_id="s", user_input="test"),
                consumer_abandon_policy=ConsumerAbandonPolicy.DETACH,
            ),
            event_queue_size=1,
        )
        events = handle.poll_events()
        assert next(events) is None
        handle.emit("a")
        await asyncio.wait_for(handle.wait_readable(), 1)
        assert handle.consumer_stall_seconds() is not None
        assert next(events) == "a"
        assert handle.consumer_stall_seconds() is None
        pending = asyncio.create_task(handle.wait_readable())
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        pending = asyncio.create_task(handle.wait_readable())
        await asyncio.sleep(0)
        handle.abandon_consumer()
        await asyncio.wait_for(pending, 1)
        assert list(events) == []
        assert not handle.token.is_cancelled

    asyncio.run(scenario())


def test_stop_during_commit_and_reused_id_leave_original_owner_untouched() -> None:
    writing, resume = threading.Event(), threading.Event()
    effects: list[str] = []

    def persist(result: RunTerminal) -> None:
        writing.set()
        assert resume.wait(4)

    def execute(req: RunRequest, handle: RunHandle) -> None:
        handle.set_terminal_callback(persist)

    def unused(sid: str) -> Never:
        raise AssertionError("no conversation should be opened")

    engine = AgentRuntime(conversation_factory=unused)
    engine._scheduler._execute = execute
    engine.add_cancel_observer(lambda sid, rid: effects.append(rid))
    engine.start()
    try:
        first = engine.submit(request("s", "r").event, run_id="r", control_scope="desktop_text")
        assert writing.wait(2)
        other = engine.submit(request("s", "r").event, run_id="r", control_scope="desktop_text")
        assert terminal(other).reason_code == "duplicate_run_id"
        assert engine.get_run_snapshot("r") == first.snapshot()
        result, snapshot = engine.cancel_run(
            "r", expected_session_id="s", required_control_scope="desktop_text"
        )
        assert result is RunCancelResult.FINALIZING
        assert snapshot and snapshot.finished_at is None
        resume.set()
        assert terminal(first).outcome is RunOutcome.COMPLETED
        assert not first.token.is_cancelled
        assert effects == []
    finally:
        resume.set()
        assert engine.stop()


def test_slow_observer_does_not_hold_scheduler_lock() -> None:
    slow, release = threading.Event(), threading.Event()
    observed: list[RunStatus] = []

    def observe(snapshot: RunSnapshot) -> None:
        if snapshot.run_id == "slow":
            observed.append(snapshot.status)
            if snapshot.status is RunStatus.RUNNING:
                slow.set()
                assert release.wait(4)

    scheduler = RunScheduler(lambda req, handle: None, max_workers=2, on_run_changed=observe)
    scheduler.start()
    try:
        first = scheduler.submit(request("one", "slow"))
        assert slow.wait(2)
        assert terminal(scheduler.submit(request("two", "fast"))).outcome is RunOutcome.COMPLETED
        assert first.cancel()
        assert not first.cancel()
        release.set()
        assert terminal(first).outcome is RunOutcome.CANCELLED
    finally:
        release.set()
        assert scheduler.stop()
    assert observed == [RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.TERMINAL]
