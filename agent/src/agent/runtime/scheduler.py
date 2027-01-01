"""Per-session mailbox + 有界 worker pool 调度器。"""

from __future__ import annotations

import heapq
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from itertools import count
from typing import TYPE_CHECKING

from ..latency import RunLatencyContext, log_run_latency, monotonic_ms
from .cancellation import CancelReason, RunCancelled
from .errors import SessionBusyError, run_failure_reason_code
from .models import (
    InteractiveBusyPolicy,
    RunCancelResult,
    RunChangeCallback,
    RunExecutionResult,
    RunHandle,
    RunOutcome,
    RunPriority,
    RunRequest,
    RunSnapshot,
    TurnStatus,
)
from .steering import InputTicket

if TYPE_CHECKING:
    from ..session_requests.user_input import UserInput
    from .steering import RunInputBuffer

logger = logging.getLogger(__name__)

RunExecutor = Callable[[RunRequest, RunHandle], RunExecutionResult | None]


@dataclass(frozen=True)
class RuntimeActivitySnapshot:
    accepting: bool
    queued: int
    running: int


@dataclass(frozen=True)
class RuntimeDrainReport:
    queued_cancelled: int
    running_at_start: int
    completed_during_grace: int
    cancellation_requested: int
    still_running: int
    timed_out: bool


class RunScheduler:
    """同 session 串行、跨 session 有界并发的进程内调度器。"""

    def __init__(
        self,
        execute: RunExecutor,
        *,
        max_workers: int = 4,
        max_queued_runs: int = 256,
        max_session_queue: int = 32,
        now_factory: Callable[[], datetime] | None = None,
        on_run_changed: RunChangeCallback | None = None,
        on_cancelled: Callable[[RunRequest], None] | None = None,
        known_run: Callable[[str], bool] | None = None,
    ) -> None:
        if max_workers <= 0 or max_queued_runs <= 0 or max_session_queue <= 0:
            raise ValueError("scheduler limits must be positive")
        if max_session_queue > max_queued_runs:
            raise ValueError("max_session_queue cannot exceed max_queued_runs")
        self._execute = execute
        self._max_workers = max_workers
        self._max_queued_runs = max_queued_runs
        self._max_session_queue = max_session_queue
        self._now = now_factory or (lambda: datetime.now(UTC))
        self._on_run_changed = on_run_changed
        self._on_cancelled = on_cancelled
        self._known_run = known_run
        self._condition = threading.Condition()
        self._mailboxes: dict[str, list[tuple[int, int, str]]] = {}
        self._handles: dict[str, RunHandle] = {}
        self._requests: dict[str, RunRequest] = {}
        self._dedupe: dict[tuple[str, str], str] = {}
        self._active: dict[str, str] = {}
        self._mutating_sessions: set[str] = set()
        self._update_owner: str | None = None
        self._update_interrupted = False
        self._ready: list[tuple[int, int, str]] = []
        self._seq = count()
        self._queued_count = 0
        self._accepting = False
        self._stop = False
        self._workers: list[threading.Thread] = []
        self._drain_epoch = 0
        self._resume_allowed = False

    def start(self) -> bool:
        with self._condition:
            if self._workers:
                return not self._stop
            self._accepting = True
            self._stop = False
            self._resume_allowed = False
            for index in range(self._max_workers):
                worker = threading.Thread(
                    target=self._worker_loop, name=f"AgentRun-{index}", daemon=True
                )
                worker.start()
                self._workers.append(worker)
            return True

    def submit(self, request: RunRequest) -> RunHandle:
        if request.input_buffer is not None and (
            request.session_id != request.input_buffer.session_id
            or request.run_id != request.input_buffer.run_id
        ):
            raise ValueError("input buffer belongs to a different run")
        actions: list[Callable[[], None]] = []
        with self._condition:
            duplicate = request.run_id in self._handles or (
                self._known_run is not None and self._known_run(request.run_id)
            )
            if duplicate:
                # A collision never owns the existing journal, token, input buffer
                # or terminal writer. A *different* submitter still needs its
                # pending receipt and attachment holds released outside the lock.
                owner = self._requests.get(request.run_id)
                inputs = request.input_buffer
                if inputs is not None and (owner is None or inputs is not owner.input_buffer):
                    actions.append(partial(inputs.close, "duplicate_run_id"))
                handle = RunHandle(
                    replace(request, input_buffer=None, unbound_terminal_callback=None),
                    primary_consumer=False,
                )
                actions.append(
                    partial(self._retire, handle, RunOutcome.REJECTED, "duplicate_run_id")
                )
            else:
                handle = RunHandle(
                    request,
                    primary_consumer=not bool(request.metadata.get("detached", False)),
                    on_change=self._on_run_changed,
                    on_cancel=self._cancel_handle,
                )
                self._handles[request.run_id] = handle
                self._requests[request.run_id] = request
                rejection = self._admit_locked(request, actions)
                if rejection is None:
                    handle.publish_initial(defer=True)
                    self._condition.notify_all()
                else:
                    actions.append(partial(self._retire, handle, *rejection))
        self._run_actions(actions)
        handle.publish_changes()
        return handle

    def _admit_locked(
        self, request: RunRequest, actions: list[Callable[[], None]]
    ) -> tuple[RunOutcome, str] | None:
        if self._update_owner is not None:
            self._update_interrupted = True
            return RunOutcome.REJECTED, "runtime_not_accepting"
        if not self._accepting:
            return RunOutcome.REJECTED, "runtime_not_accepting"
        now = self._now()
        if request.expires_at is not None and request.expires_at <= now:
            return RunOutcome.EXPIRED, "expired_before_enqueue"

        sid = request.session_id
        if request.priority is RunPriority.INTERACTIVE:
            if request.supersede_lower_priority:
                self._supersede_locked(sid, actions)
            if (
                request.interactive_busy_policy is InteractiveBusyPolicy.REJECT_IF_INTERACTIVE_BUSY
                and self._has_interactive_work_locked(sid)
            ):
                return RunOutcome.REJECTED, "session_busy"

        # Deduplication can replace a waiting item even at the capacity limit.
        if request.dedupe_key is not None:
            old_id = self._dedupe.get((sid, request.dedupe_key))
            if old_id is not None:
                self._cancel_locked(self._handles[old_id], CancelReason.DEDUPLICATED, actions)
        if self._full_locked(sid):
            # Expired entries in other sessions must not consume the last slot.
            for mailbox in tuple(self._mailboxes.values()):
                for _, _, rid in tuple(mailbox):
                    deadline = self._requests[rid].expires_at
                    if deadline is not None and deadline <= now:
                        self._expire_locked(self._handles[rid], actions)
            if self._full_locked(sid):
                outcome = (
                    RunOutcome.REJECTED
                    if request.priority is RunPriority.INTERACTIVE
                    else RunOutcome.SKIPPED
                )
                return outcome, "queue_full"

        if request.dedupe_key is not None:
            self._dedupe[sid, request.dedupe_key] = request.run_id
        heapq.heappush(
            self._mailboxes.setdefault(sid, []),
            (int(request.priority), next(self._seq), request.run_id),
        )
        self._queued_count += 1
        self._refresh_ready_locked(sid)
        return None

    def _full_locked(self, sid: str) -> bool:
        return (
            self._queued_count >= self._max_queued_runs
            or len(self._mailboxes.get(sid, ())) >= self._max_session_queue
        )

    def wait_for_stopping_owner(self, session_id: str, timeout: float) -> bool:
        """Only a read that collided with this session's stopping writer may wait here."""
        with self._condition:
            owner = self._active.get(session_id)
            if owner is None or not self._handles[owner].token.is_cancelled:
                return False
            return self._condition.wait_for(
                lambda: self._active.get(session_id) != owner, timeout=timeout
            )

    def _input_buffers_locked(self, session_id: str) -> Iterator[RunInputBuffer]:
        if not self._accepting:
            return
        active = self._active.get(session_id)
        candidates = ([active] if active else []) + [
            entry[2] for entry in sorted(self._mailboxes.get(session_id, ()))
        ]
        for run_id in candidates:
            request = self._requests.get(run_id)
            if request is not None and request.input_buffer is not None:
                yield request.input_buffer

    def can_offer_user_input(self, session_id: str) -> bool:
        """Preflight only. A concurrent seal can still refuse the actual offer."""
        with self._condition:
            return any(buffer.accepting for buffer in self._input_buffers_locked(session_id))

    def offer_user_input(self, session_id: str, message: UserInput) -> InputTicket | None:
        """Offer to the session's human execution, including a registered successor."""
        with self._condition:
            for buffer in self._input_buffers_locked(session_id):
                ticket = buffer.offer(message)
                if ticket is not None:
                    return ticket
            return None

    def offer_session_receipt(self, session_id: str, key: str, write: Callable[[], None]) -> bool:
        with self._condition:
            active = self._active.get(session_id)
            handle = self._handles.get(active) if active else None
            return handle is not None and handle.token.offer_receipt(key, write)

    def cancel_run(
        self,
        run_id: str,
        *,
        expected_session_id: str,
        required_control_scope: str,
        terminal_wait: float = 0.0,
    ) -> tuple[RunCancelResult, RunSnapshot | None]:
        actions: list[Callable[[], None]] = []
        with self._condition:
            handle = self._handles.get(run_id)
            if handle is None:
                return RunCancelResult.NOT_FOUND, None
            if handle.request.session_id != expected_session_id:
                return RunCancelResult.SESSION_MISMATCH, handle.snapshot()
            if handle.request.control_scope != required_control_scope:
                return RunCancelResult.SCOPE_MISMATCH, handle.snapshot()
            result = self._cancel_locked(handle, CancelReason.EXPLICIT_REQUEST, actions)
        self._run_actions(actions)
        if result is RunCancelResult.FINALIZING and handle.wait(terminal_wait) is not None:
            result = RunCancelResult.ALREADY_TERMINAL
        return result, handle.snapshot()

    def _cancel_handle(self, handle: RunHandle, reason: CancelReason) -> bool:
        actions: list[Callable[[], None]] = []
        with self._condition:
            if self._handles.get(handle.run_id) is not handle:
                return False
            result = self._cancel_locked(handle, reason, actions)
        self._run_actions(actions)
        return result is RunCancelResult.ACCEPTED

    def _cancel_locked(
        self,
        handle: RunHandle,
        reason: CancelReason,
        actions: list[Callable[[], None]],
        *,
        code: str | None = None,
    ) -> RunCancelResult:
        sid = handle.request.session_id
        active = self._active.get(sid) == handle.run_id
        if not active and not any(
            rid == handle.run_id for _, _, rid in self._mailboxes.get(sid, ())
        ):
            return (
                RunCancelResult.ALREADY_TERMINAL
                if handle.terminal is not None
                else RunCancelResult.FINALIZING
            )
        result, release = handle.begin_cancel(reason)
        if result is not RunCancelResult.ACCEPTED:
            return result
        if release is not None:
            actions.append(release)
        if active:
            if self._on_cancelled is not None and not handle.request_only:
                actions.append(partial(self._on_cancelled, handle.request))
        else:
            self._remove_waiter_locked(handle.request)
            outcome = (
                RunOutcome.SKIPPED if reason is CancelReason.DEDUPLICATED else RunOutcome.CANCELLED
            )
            actions.append(partial(self._retire, handle, outcome, code or str(reason)))
        return result

    def _expire_locked(self, handle: RunHandle, actions: list[Callable[[], None]]) -> None:
        self._remove_waiter_locked(handle.request)
        actions.append(partial(self._retire, handle, RunOutcome.EXPIRED, "expired_before_start"))

    def _remove_waiter_locked(self, request: RunRequest) -> None:
        sid = request.session_id
        mailbox = self._mailboxes[sid]
        if mailbox[0][2] == request.run_id:
            heapq.heappop(mailbox)
        else:
            mailbox.remove(next(item for item in mailbox if item[2] == request.run_id))
            heapq.heapify(mailbox)
        if not mailbox:
            del self._mailboxes[sid]
        self._queued_count -= 1
        if request.dedupe_key is not None:
            self._dedupe.pop((sid, request.dedupe_key), None)
        self._refresh_ready_locked(sid)
        self._condition.notify_all()

    @staticmethod
    def _run_actions(actions: list[Callable[[], None]]) -> None:
        for action in actions:
            try:
                action()
            except Exception:
                logger.exception("deferred run cleanup failed")

    def _retire(self, handle: RunHandle, outcome: RunOutcome, code: str) -> None:
        try:
            handle.finish_once(outcome, reason_code=code)
        finally:
            with self._condition:
                self._drop_run_locked(handle)

    def _drop_run_locked(self, handle: RunHandle) -> None:
        if self._handles.get(handle.run_id) is handle:
            self._handles.pop(handle.run_id)
            self._requests.pop(handle.run_id)
            self._condition.notify_all()

    @contextmanager
    def try_reserve_session_mutation(
        self, session_id: str, *, cancel_queued: bool = False
    ) -> Iterator[None]:
        """Prevent starts while the caller mutates the session, retaining waiters on failure."""
        with self._condition:
            if self._update_owner is not None:
                self._update_interrupted = True
                raise SessionBusyError(f"session {session_id!r} is busy")
            if (
                session_id in self._active
                or (not cancel_queued and self._mailboxes.get(session_id))
                or session_id in self._mutating_sessions
            ):
                raise SessionBusyError(f"session {session_id!r} is busy")
            self._mutating_sessions.add(session_id)
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            actions: list[Callable[[], None]] = []
            with self._condition:
                if cancel_queued and succeeded:
                    for _, _, rid in tuple(self._mailboxes.get(session_id, ())):
                        self._cancel_locked(
                            self._handles[rid],
                            CancelReason.EXPLICIT_REQUEST,
                            actions,
                            code="session_mutation",
                        )
                self._mutating_sessions.discard(session_id)
                self._refresh_ready_locked(session_id)
                self._condition.notify_all()
            self._run_actions(actions)

    def update_idle(self) -> bool:
        """Include handles retiring after execution and outstanding session mutations."""
        with self._condition:
            return (
                self._accepting
                and not self._handles
                and not self._active
                and not self._queued_count
                and not self._mutating_sessions
                and not self._update_interrupted
            )

    def reserve_update(self, attempt_id: str) -> bool:
        # Independent of quiesce: releasing a lease must never undo a concurrent stop.
        with self._condition:
            if self._update_owner is not None or not self.update_idle():
                return False
            self._update_owner = attempt_id
            return True

    def release_update(self, attempt_id: str) -> None:
        with self._condition:
            if self._update_owner == attempt_id:
                self._update_owner = None
                self._update_interrupted = False
                self._condition.notify_all()

    def activity_snapshot(self) -> RuntimeActivitySnapshot:
        with self._condition:
            return RuntimeActivitySnapshot(
                accepting=self._accepting,
                queued=self._queued_count,
                running=len(self._active),
            )

    def quiesce(self) -> RuntimeActivitySnapshot:
        with self._condition:
            self._accepting = False
            self._resume_allowed = False
            self._drain_epoch += 1
            return self.activity_snapshot()

    def _cancel_waiters_locked(self, actions: list[Callable[[], None]], code: str) -> None:
        for mailbox in tuple(self._mailboxes.values()):
            for _, _, rid in tuple(mailbox):
                self._cancel_locked(
                    self._handles[rid], CancelReason.RUNTIME_STOPPING, actions, code=code
                )

    def drain(
        self,
        *,
        grace_timeout: float = 5.0,
        cancel_timeout: float = 5.0,
    ) -> RuntimeDrainReport:
        if grace_timeout < 0 or cancel_timeout < 0:
            raise ValueError("drain timeouts must be non-negative")
        grace_deadline = time.monotonic() + grace_timeout
        actions: list[Callable[[], None]] = []
        with self._condition:
            self.quiesce()
            epoch = self._drain_epoch
            queued_cancelled = self._queued_count
            running_at_start = len(self._active)
            self._cancel_waiters_locked(actions, "runtime_draining")
        self._run_actions(actions)
        actions.clear()
        with self._condition:
            self._condition.wait_for(
                lambda: not self._active, timeout=max(0, grace_deadline - time.monotonic())
            )
            completed_during_grace = running_at_start - len(self._active)
            cancel_deadline = time.monotonic() + cancel_timeout
            cancellation_requested = sum(
                self._cancel_locked(self._handles[rid], CancelReason.RUNTIME_STOPPING, actions)
                is RunCancelResult.ACCEPTED
                for rid in tuple(self._active.values())
            )
        self._run_actions(actions)
        with self._condition:
            self._condition.wait_for(
                lambda: not self._handles, timeout=max(0, cancel_deadline - time.monotonic())
            )
            timed_out = bool(self._handles)
            if epoch == self._drain_epoch:
                self._resume_allowed = timed_out and not self._stop
            return RuntimeDrainReport(
                queued_cancelled=queued_cancelled,
                running_at_start=running_at_start,
                completed_during_grace=completed_during_grace,
                cancellation_requested=cancellation_requested,
                still_running=len(self._active),
                timed_out=timed_out,
            )

    def resume_after_drain(self) -> bool:
        """Only the authenticated lifecycle owner may request this transition."""
        with self._condition:
            if (
                not self._resume_allowed
                or self._stop
                or len(self._workers) != self._max_workers
                or not all(worker.is_alive() for worker in self._workers)
            ):
                return False
            self._resume_allowed = False
            self._accepting = True
            self._condition.notify_all()
            return True

    def stop(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        actions: list[Callable[[], None]] = []
        with self._condition:
            self.quiesce()
            self._stop = True
            self._cancel_waiters_locked(actions, "runtime_stopping")
            for rid in tuple(self._active.values()):
                self._cancel_locked(self._handles[rid], CancelReason.RUNTIME_STOPPING, actions)
            workers = self._workers
            self._condition.notify_all()
        self._run_actions(actions)
        for worker in workers:
            if worker is not threading.current_thread():
                worker.join(timeout=max(0, deadline - time.monotonic()))
        with self._condition:
            if workers is not self._workers:
                return not self._workers
            if self._handles or any(worker.is_alive() for worker in workers):
                return False
            self._workers = []
            self._ready.clear()
            return True

    def _supersede_locked(self, session_id: str, actions: list[Callable[[], None]]) -> None:
        active = self._active.get(session_id)
        ids = [rid for _, _, rid in self._mailboxes.get(session_id, ())]
        if active is not None:
            ids.append(active)
        for rid in ids:
            request = self._requests[rid]
            if request.priority > RunPriority.INTERACTIVE and request.replaceable:
                self._cancel_locked(self._handles[rid], CancelReason.SUPERSEDED_BY_USER, actions)

    def _has_interactive_work_locked(self, session_id: str) -> bool:
        active = self._active.get(session_id)
        if active is not None and self._requests[active].priority is RunPriority.INTERACTIVE:
            return True
        return any(
            self._requests[rid].priority is RunPriority.INTERACTIVE
            for _, _, rid in self._mailboxes.get(session_id, ())
        )

    def _ready_head_locked(self, sid: str) -> tuple[int, int, str] | None:
        mailbox = self._mailboxes.get(sid)
        if not mailbox or sid in self._active or sid in self._mutating_sessions:
            return None
        priority, seq, _ = mailbox[0]
        return priority, seq, sid

    def _refresh_ready_locked(self, sid: str) -> None:
        # The insertion sequence is unique even when a session ID is reused.
        head = self._ready_head_locked(sid)
        if head is not None:
            heapq.heappush(self._ready, head)
        if len(self._ready) > 2 * self._queued_count + self._max_workers:
            self._ready = [
                item
                for session in self._mailboxes
                if (item := self._ready_head_locked(session)) is not None
            ]
            heapq.heapify(self._ready)

    def _worker_loop(self) -> None:
        # A worker owns no more than one run. There is no second executor queue.
        while True:
            actions: list[Callable[[], None]] = []
            with self._condition:
                self._condition.wait_for(lambda: self._stop or bool(self._ready))
                if self._stop:
                    return
                entry = heapq.heappop(self._ready)
                sid = entry[2]
                if entry != self._ready_head_locked(sid):
                    continue
                _, _, rid = self._mailboxes[sid][0]
                request, handle = self._requests[rid], self._handles[rid]
                if request.expires_at is not None and request.expires_at <= self._now():
                    self._expire_locked(handle, actions)
                elif handle.mark_running(defer=True):
                    self._active[sid] = rid
                    self._remove_waiter_locked(request)
                else:
                    self._remove_waiter_locked(request)
                    actions.append(
                        partial(
                            self._retire, handle, RunOutcome.CANCELLED, "cancelled_before_start"
                        )
                    )
            if actions:
                self._run_actions(actions)
            else:
                handle.publish_changes()
                self._run_one(request, handle)
            # The next wait can last indefinitely. Drop the worker's references
            # to callbacks, buffered events and any terminal exception traceback.
            del request, handle, actions

    def _run_one(self, request: RunRequest, handle: RunHandle) -> None:
        execution_started_ms = monotonic_ms()
        run_latency = RunLatencyContext(
            run_id=request.run_id,
            session_id=request.session_id,
            started_ms=request.latency_started_ms,
        )
        log_run_latency(
            logger,
            run_latency,
            "scheduler_start",
            pre_submit_ms=max(0, request.scheduler_submitted_ms - request.latency_started_ms),
            queue_ms=max(0, execution_started_ms - request.scheduler_submitted_ms),
            priority=int(request.priority),
            origin=request.metadata.get("protocol", "runtime"),
        )
        try:
            handle.token.raise_if_cancelled()
            result = self._execute(request, handle)
            handle.token.raise_if_cancelled()
            if handle.terminal is not None:
                return
            if result is None:
                # Preserve the generic scheduler's legacy executor contract. The
                # AgentRuntime adapter enforces user-visible TurnDone before it
                # reaches this boundary and returns a structured result.
                result = RunExecutionResult(
                    turn_status=TurnStatus.COMPLETED,
                    reason_code="end_turn",
                )
            if result.turn_status is TurnStatus.COMPLETED:
                outcome = RunOutcome.COMPLETED
            elif result.turn_status is TurnStatus.INTERRUPTED:
                outcome = RunOutcome.CANCELLED
            elif result.turn_status is TurnStatus.FAILED:
                outcome = RunOutcome.FAILED
            else:  # pragma: no cover - execution result is terminal by contract
                raise RuntimeError(f"non-terminal execution result: {result.turn_status}")
            handle.finish_once(
                outcome,
                reason_code=result.reason_code,
                turn_status=result.turn_status,
                total_tool_calls=result.total_tool_calls,
                tool_call_items=result.tool_call_items,
                model_calls=result.model_calls,
                model_continuations=result.model_continuations,
                budget_dimension=result.budget_dimension,
            )
        except RunCancelled as exc:
            logger.info(
                "run cancelled: run_id=%s session_id=%s reason=%s",
                request.run_id,
                request.session_id,
                exc.cancellation.reason,
            )
            handle.finish_once(
                RunOutcome.CANCELLED,
                reason_code=str(exc.cancellation.reason),
                error=exc,
                turn_status=TurnStatus.INTERRUPTED,
            )
        except BaseException as exc:
            logger.exception("run executor failed: %s", request.run_id)
            handle.finish_once(
                RunOutcome.FAILED,
                reason_code=run_failure_reason_code(exc, default="executor_error"),
                error=exc,
                turn_status=TurnStatus.FAILED,
            )
        finally:
            terminal = handle.terminal
            log_run_latency(
                logger,
                run_latency,
                "run_terminal",
                outcome=terminal.outcome if terminal is not None else "unknown",
                reason_code=terminal.reason_code if terminal is not None else "missing_terminal",
                execution_ms=max(0, monotonic_ms() - execution_started_ms),
            )
            with self._condition:
                if self._active.get(request.session_id) == request.run_id:
                    del self._active[request.session_id]
                self._drop_run_locked(handle)
                self._refresh_ready_locked(request.session_id)
                self._condition.notify_all()
