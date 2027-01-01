"""An idle scheduler worker must not keep the previous run alive."""

from __future__ import annotations

import gc
import io
import logging
import threading
import traceback
import weakref

import pytest
from agent.runtime import scheduler as scheduler_module
from agent.runtime.cancellation import CancelReason, RunCancelled
from agent.runtime.inbox import UserEvent
from agent.runtime.models import RunHandle, RunOutcome, RunRequest, RunTerminal
from agent.runtime.scheduler import RunScheduler


class _Payload:
    pass


@pytest.mark.parametrize("case", ["completed", "failed", "cancelled", "persist_failed"])
def test_idle_worker_releases_run_without_a_successor(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The pytest log capture handler would retain LogRecord.exc_info itself.
    log = io.StringIO()
    logger = logging.Logger("worker-retention")
    logger.addHandler(logging.StreamHandler(log))
    monkeypatch.setattr(scheduler_module, "logger", logger)
    started = threading.Event()
    objects: dict[str, weakref.ReferenceType[object]] = {}

    def execute(request: RunRequest, handle: RunHandle) -> None:
        local = _Payload()
        objects["executor frame"] = weakref.ref(local)
        started.set()
        if case == "cancelled":
            assert handle.token.wait(5)
            handle.token.raise_if_cancelled()
        if case == "failed":
            try:
                raise LookupError("source")
            except LookupError as cause:
                raise ValueError("failure") from cause
        if case == "persist_failed":

            def fail_persistence(_: RunTerminal) -> None:
                # Real persistence callbacks capture the conversation.
                assert local is not None
                raise OSError("persistence failure")

            handle.set_terminal_callback(fail_persistence)

    scheduler = RunScheduler(execute, max_workers=1)
    # A terminal is visible before the worker drops its slot. Wait until it
    # actually parks again without submitting a second run to wake it up.
    parked = threading.Event()
    wait = scheduler._condition.wait

    def observe_wait(timeout: float | None = None) -> bool:
        if started.is_set():
            parked.set()
        return wait(timeout)

    monkeypatch.setattr(scheduler._condition, "wait", observe_wait)
    scheduler.start()
    try:
        request = RunRequest(event=UserEvent(session_id="s", user_input="hello"))
        handle = scheduler.submit(request)
        objects["request"] = weakref.ref(request)
        objects["handle"] = weakref.ref(handle)
        assert started.wait(5)
        if case == "cancelled":
            assert handle.cancel()
        terminal = handle.wait(5)
        assert terminal is not None
        if case == "completed":
            assert terminal.outcome is RunOutcome.COMPLETED
        elif case == "failed":
            assert terminal.outcome is RunOutcome.FAILED
            assert isinstance(terminal.error, ValueError)
            assert isinstance(terminal.error.__cause__, LookupError)
            assert "in execute" in "".join(traceback.format_exception(terminal.error))
            assert "ValueError: failure" in log.getvalue()
        elif case == "cancelled":
            assert terminal.outcome is RunOutcome.CANCELLED
            assert isinstance(terminal.error, RunCancelled)
            assert terminal.error.cancellation.reason is CancelReason.EXPLICIT_REQUEST
        else:
            assert terminal.outcome is RunOutcome.FAILED
            assert terminal.reason_code == "run_terminal_persist_failed"
            assert isinstance(terminal.error, OSError)
        del terminal, handle, request

        assert parked.wait(5) and scheduler.update_idle()
        # Collect traceback cycles only in the test to detect surviving strong roots.
        gc.collect()
        assert not [name for name, reference in objects.items() if reference() is not None]
    finally:
        assert scheduler.stop()
