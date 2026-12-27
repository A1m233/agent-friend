"""Bridge orchestration from claimed Scheduled occurrences to AgentRuntime runs."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from agent.runtime import (
    AgentRuntime,
    RunHandle,
    RunSnapshot,
    RunStatus,
)
from agent.scheduled_tasks import (
    ScheduledOccurrence,
    ScheduledOccurrenceClaim,
    ScheduledOccurrenceOutcome,
    ScheduledOccurrenceState,
    ScheduledTaskError,
    ScheduledTaskStore,
)
from agent.session_requests.errors import SessionRequestError
from agent.sessions.errors import SessionError, SessionHistoryChanged
from agent.skills import SkillCatalogService, SkillSelection, SkillTurnSnapshot

from agent import SessionManager

from ..session_requests import SessionRequestService
from .notifications import ScheduledIMNotifications

logger = logging.getLogger(__name__)

Clock = Callable[[], datetime]


class ScheduledTaskRunOrchestrator:
    def __init__(
        self,
        *,
        store: ScheduledTaskStore,
        sessions: SessionManager,
        agent_runtime: AgentRuntime,
        tracker: ScheduledRunTracker,
        skill_service: SkillCatalogService | None,
        clock: Clock | None = None,
        request_service: SessionRequestService | None = None,
    ) -> None:
        self._request_service = request_service
        self._store = store
        self._sessions = sessions
        self._agent_runtime = agent_runtime
        self._tracker = tracker
        self._skill_service = skill_service
        self._clock = clock or (lambda: datetime.now(UTC))

    def dispatch_batch(self, claims: tuple[ScheduledOccurrenceClaim, ...]) -> None:
        for claim in claims:
            created_at = None
            try:
                created_at = self._notification_session(claim.occurrence)
                self._dispatch_one(claim, created_at)
            except Exception:
                logger.exception("Failed scheduled dispatch occurrence=%s", claim.occurrence.id)
                self._fail_pre_submit(claim.occurrence, "occurrence_handler_failed", created_at)

    def _notification_session(self, occurrence: ScheduledOccurrence) -> datetime | None:
        # Before skill or admission failures can end this occurrence. The IM
        # destinations themselves are intentionally selected only at preparation.
        if occurrence.task_snapshot.notify_bound_im and occurrence.session_id:
            try:
                return self._sessions.reader.identity(occurrence.session_id).created_at
            except (SessionError, SessionHistoryChanged, OSError):
                # Normal request validation still owns acceptance and pause policy.
                # No proof here means the notification cannot later inherit a new session.
                logger.warning("Scheduled IM target unconfirmed occurrence=%s", occurrence.id)
        return None

    def _dispatch_one(self, claim: ScheduledOccurrenceClaim, created_at: datetime | None) -> None:
        occurrence = claim.occurrence
        if occurrence.state is not ScheduledOccurrenceState.CLAIMED:
            return
        if not occurrence.session_id or not occurrence.run_id:
            self._fail_pre_submit(occurrence, "missing_run_identity", created_at)
            return

        selection: SkillSelection | None = None
        skill_snapshot: SkillTurnSnapshot | None = None
        skill_source: str | None = None
        skill_version: str | None = None
        skill_id = occurrence.task_snapshot.skill_id
        if skill_id is not None:
            if self._skill_service is None:
                self._fail_pre_submit(occurrence, "skill_service_unavailable", created_at)
                return
            initial_selection = SkillSelection(id=skill_id)
            skill_snapshot = self._skill_service.begin_turn((initial_selection,))
            if skill_snapshot.activation_issues or len(skill_snapshot.activations) != 1:
                code = (
                    skill_snapshot.activation_issues[0].code
                    if skill_snapshot.activation_issues
                    else "skill_activation_failed"
                )
                self._fail_pre_submit(occurrence, code, created_at)
                return
            activation = skill_snapshot.activations[0]
            selection = SkillSelection(id=activation.record.id, expected_version=activation.version)
            skill_source = activation.record.source
            skill_version = activation.version

        if self._request_service is None:
            self._fail_pre_submit(occurrence, "request_service_unavailable", created_at)
            return
        try:
            self._request_service.validate_target(occurrence.session_id)
        except SessionRequestError as exc:
            self._store.pause_for_target(occurrence.session_id, exc.kind)
            self._fail_pre_submit(occurrence, exc.kind, created_at)
            return

        from ..session_bridge import PersistentBootstrap

        snapshot = occurrence.task_snapshot
        try:
            self._store.mark_submitted(
                occurrence.id,
                now=self._now(),
                skill_source=skill_source,
                skill_version=skill_version,
                claim=occurrence,
                session_created_at=created_at,
            )
        except (sqlite3.Error, OSError):
            # Never send on an uncertain commit. A still-claimed row can be
            # released by lease expiry. A committed marker needs reconciliation.
            logger.exception("Scheduled submission marker unconfirmed occurrence=%s", occurrence.id)
            self._tracker.submission_uncertain(
                occurrence, admission_error="request_admission_unconfirmed"
            )
            return
        try:
            handle = self._request_service.submit(
                boot=PersistentBootstrap(
                    thread_id=occurrence.session_id,
                    new_user_input=snapshot.instruction,
                    default_persona=snapshot.persona_name,
                    default_model=snapshot.model_id,
                ),
                run_id=occurrence.run_id,
                user_event_id=f"scheduled:{occurrence.id}",
                options=snapshot.request_options,
                source={
                    "kind": "scheduled_task",
                    "task_id": occurrence.task_id,
                    "occurrence_id": occurrence.id,
                    "task_name": snapshot.name,
                    "trigger_kind": occurrence.trigger_kind.value,
                    "scheduled_at_utc": occurrence.scheduled_at_utc.isoformat(),
                },
                skills=((selection,) if selection else ()),
                skill_snapshot=skill_snapshot,
                supersede_background=False,
                detached=True,
                expected_created_at=created_at,
            )
        except SessionRequestError as exc:
            self._tracker.submission_uncertain(occurrence, admission_error=exc.kind)
            return
        except Exception:
            logger.exception("Scheduled submission unconfirmed occurrence=%s", occurrence.id)
            self._tracker.submission_uncertain(occurrence)
            return
        self._tracker.track(occurrence.id, handle)

    def _fail_pre_submit(
        self, occurrence: ScheduledOccurrence, reason_code: str, created_at: datetime | None
    ) -> None:
        try:
            self._store.mark_terminal(
                occurrence.id,
                outcome=ScheduledOccurrenceOutcome.FAILED,
                reason_code=reason_code,
                now=self._now(),
                expected=(ScheduledOccurrenceState.CLAIMED,),
                claim=occurrence,
                session_created_at=created_at,
            )
        except Exception:
            logger.exception("Scheduled claim changed or unconfirmed: %s", occurrence.id)

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("ScheduledTaskRunOrchestrator clock must be timezone-aware")
        return value.astimezone(UTC)


class ScheduledLookup(Protocol):
    def __call__(
        self,
        occurrence: ScheduledOccurrence,
        /,
        *,
        restarted: bool = False,
        snapshot: RunSnapshot | None = None,
        admission_unconfirmed: bool = False,
    ) -> tuple[str, str] | None: ...


@dataclass
class _TrackedRun:
    handle: RunHandle | None = None
    snapshot: RunSnapshot | None = None
    identity: tuple[str, str] | None = None
    receipt: tuple[str, str] | None = None
    restarted: bool = False
    admission_unconfirmed: bool = False
    saved_version: int = -1
    next_check: float = 0
    busy: bool = False
    failures: int = 0
    first_failure: datetime | None = None
    error: str = ""


class ScheduledRunTracker:
    """One bounded loop. Only a confirmed write retires a terminal snapshot."""

    def __init__(
        self,
        store: ScheduledTaskStore,
        *,
        clock: Clock | None = None,
        poll_seconds: float = 0.2,
        terminal_lookup: Callable[[str], tuple[str, str] | None] | None = None,
        scheduled_lookup: ScheduledLookup | None = None,
        notifications: ScheduledIMNotifications | None = None,
        max_tracked: int = 128,
    ) -> None:
        self._store = store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._poll_seconds = poll_seconds
        self._terminal_lookup = terminal_lookup
        self._scheduled_lookup = scheduled_lookup
        self.notifications = notifications
        self._condition = threading.Condition()
        self._items: OrderedDict[str, _TrackedRun] = OrderedDict()
        self._max_tracked = max_tracked
        self._stop_at: float | None = None
        self._thread: threading.Thread | None = None
        self._store.set_reconciler(self.reconcile)

    def capacity(self) -> int:
        with self._condition:
            if self._stop_at is not None or self._thread is None:
                return 0
            return max(0, self._max_tracked - len(self._items))

    def update_idle(self) -> bool:
        # Execution can finish before the receipt or its outbound notification.
        with self._condition:
            if (
                self._items
                or self._stop_at is not None
                or self._thread is None
                or not self._thread.is_alive()
            ):
                return False
        return self.notifications is None or not self._store.notifications.pending_ids(limit=1)

    def diagnostics(self) -> dict[str, object]:
        with self._condition:
            failures = [item for item in self._items.values() if item.first_failure]
            oldest = min(
                (item.first_failure for item in failures if item.first_failure), default=None
            )
            return {
                "tracked": len(self._items),
                "pending": len(failures),
                "oldest_pending_at": oldest.isoformat() if oldest else None,
                "last_error": failures[-1].error if failures else None,
                "retry_in_seconds": max(0.0, min(i.next_check for i in failures) - time.monotonic())
                if failures
                else None,
            }

    def start(self) -> dict[str, int]:
        with self._condition:
            if self._thread is not None:
                if not self._thread.is_alive():
                    raise RuntimeError("Unconfirmed scheduled shutdown must be retried")
                return {"released_claims": 0, "interrupted_runs": 0}
            recovered = self._store.recover_startup(
                self._now(), recover=self._recover, on_error=self._retry_recovery
            )
            if self.notifications is not None:
                self.notifications.start()
            self._stop_at = None
            self._start_worker()
        return recovered

    def _start_worker(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True, name="ScheduledRunTracker")
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._condition:
            self._stop_at = deadline
            for item in self._items.values():
                item.next_check = 0
            # A previous bounded flush can have stopped with confirmations
            # outstanding. A retry may flush those same items, never re-dispatch.
            if self._items and (self._thread is None or not self._thread.is_alive()):
                self._start_worker()
            thread = self._thread
            self._condition.notify_all()
        if thread is not None:
            thread.join(timeout=max(0, deadline - time.monotonic()))
        stopped = thread is None or not thread.is_alive()
        if self.notifications is not None:
            stopped = self.notifications.stop(max(0, deadline - time.monotonic())) and stopped
        with self._condition:
            if self._items or not stopped:
                logger.warning("Scheduled shutdown unconfirmed: %s", self.diagnostics())
                return False
            self._thread = None
            return True

    def track(self, occurrence_id: str, handle: RunHandle) -> None:
        with self._condition:
            self._items.setdefault(occurrence_id, _TrackedRun(handle=handle))
            self._condition.notify_all()

    def submission_uncertain(
        self, occurrence: ScheduledOccurrence, *, admission_error: str | None = None
    ) -> None:
        assert occurrence.session_id and occurrence.run_id
        unconfirmed = admission_error == "request_admission_unconfirmed"
        item = _TrackedRun(
            identity=(occurrence.session_id, occurrence.run_id),
            receipt=("rejected", admission_error) if admission_error and not unconfirmed else None,
            admission_unconfirmed=unconfirmed,
        )
        with self._condition:
            self._items.setdefault(occurrence.id, item)
            self._condition.notify_all()

    def _retry_recovery(self, occurrence_id: str) -> None:
        self._items.setdefault(occurrence_id, _TrackedRun(restarted=True))

    def _recover(self, occurrence: ScheduledOccurrence) -> bool:
        item = self._items.setdefault(occurrence.id, _TrackedRun(restarted=True))
        if self._persist(occurrence.id, item, occurrence):
            self._items.pop(occurrence.id, None)
        return item.receipt == ("interrupted", "bridge_restarted_after_submit")

    def reconcile(self, occurrence: ScheduledOccurrence) -> None:
        """A due or manual trigger cannot infer a live run from 'submitted'."""
        with self._condition:
            item = self._items.get(occurrence.id)
            if item is not None and not item.busy:
                item.busy = True
            else:
                item = None
        if item is not None:
            self._process(occurrence.id, item)
        elif (
            self._store.get_occurrence(occurrence.id, short=True).state
            is not ScheduledOccurrenceState.TERMINAL
        ):
            # Between submission and registration, or another writer is still checking.
            raise ScheduledTaskError("run_unconfirmed", "上次运行状态仍在核对。")

    def _run(self) -> None:
        while True:
            with self._condition:
                now = time.monotonic()
                if self._stop_at is not None and (not self._items or now >= self._stop_at):
                    return
                due = [
                    key
                    for key, item in self._items.items()
                    if not item.busy and item.next_check <= now
                ]
                if not due:
                    until = min(
                        (i.next_check for i in self._items.values() if not i.busy),
                        default=self._stop_at,
                    )
                    if self._stop_at is not None and until is not None:
                        until = min(until, self._stop_at)
                    self._condition.wait(None if until is None else max(0, until - now))
                    continue
            for key in due[:16]:
                with self._condition:
                    if self._stop_at is not None and time.monotonic() >= self._stop_at:
                        return
                    item = self._items.get(key)
                    if item is None or item.busy or item.next_check > time.monotonic():
                        continue
                    self._items.move_to_end(key)
                    item.busy = True
                # _process records the individual failure and next attempt.
                with suppress(Exception):
                    self._process(key, item)
                if time.monotonic() - now >= 0.15:
                    break

    def _process(self, key: str, item: _TrackedRun) -> None:
        try:
            confirmed = self._persist(key, item)
        except Exception as exc:
            with self._condition:
                item.failures += 1
                item.error = exc.kind if isinstance(exc, ScheduledTaskError) else type(exc).__name__
                item.first_failure = item.first_failure or self._now()
                item.next_check = time.monotonic() + min(5.0, 0.1 * 2 ** min(6, item.failures - 1))
                item.busy = False
                self._condition.notify_all()
                diagnostic = self.diagnostics()
            if item.failures in (1, 4) or item.failures % 12 == 0:
                logger.warning(
                    "Scheduled result unconfirmed occurrence=%s %s", key, diagnostic, exc_info=True
                )
            raise
        with self._condition:
            if confirmed:
                self._items.pop(key, None)
            else:
                item.busy = False
                item.first_failure = None
                item.failures = 0
                item.next_check = time.monotonic() + self._poll_seconds
            self._condition.notify_all()
        if confirmed and self.notifications is not None:
            self.notifications.wake()

    def _persist(
        self, key: str, item: _TrackedRun, occurrence: ScheduledOccurrence | None = None
    ) -> bool:
        snapshot: RunSnapshot | None
        if item.handle is not None:
            snapshot = item.handle.snapshot()
            if snapshot.version <= item.saved_version:
                return False
            item.identity = (snapshot.session_id, snapshot.run_id)
            if snapshot.status is not RunStatus.TERMINAL:
                if snapshot.status is RunStatus.RUNNING:
                    self._store.mark_running(
                        key, now=snapshot.started_at or self._now(), identity=item.identity
                    )
                item.saved_version = snapshot.version
                return False
            item.snapshot = snapshot
            item.handle = None  # Never retain the executor or conversation during backoff.

        occurrence = occurrence or self._store.get_occurrence(key, short=True)
        if item.admission_unconfirmed and occurrence.state in (
            ScheduledOccurrenceState.PENDING,
            ScheduledOccurrenceState.CLAIMED,
        ):
            # No submission marker committed. The original lease still owns
            # dispatch, and no request was sent by this attempt.
            return True
        if not occurrence.session_id or not occurrence.run_id:
            raise ScheduledTaskError("missing_run_identity", "触发记录缺少运行身份")
        identity = (occurrence.session_id, occurrence.run_id)
        if item.identity is not None and item.identity != identity:
            raise ScheduledTaskError("run_identity_conflict", "触发记录与原运行身份不一致")
        item.identity = identity
        snapshot = item.snapshot
        if item.receipt is None:
            expected = None
            if snapshot is not None and snapshot.outcome is not None:
                outcome = (
                    "interrupted"
                    if snapshot.reason_code == "runtime_stopping"
                    else snapshot.outcome.value
                )
                expected = (outcome, snapshot.reason_code)
            if self._scheduled_lookup is not None:
                receipt = self._scheduled_lookup(
                    occurrence,
                    restarted=item.restarted,
                    snapshot=snapshot,
                    admission_unconfirmed=item.admission_unconfirmed,
                )
            elif expected is not None:
                receipt = expected
            else:
                receipt = (
                    self._terminal_lookup(occurrence.run_id) if self._terminal_lookup else None
                )
            if receipt is None and item.restarted:
                receipt = ("interrupted", "bridge_restarted_after_submit")
            if receipt is None:
                raise ScheduledTaskError("run_unconfirmed", "提交结果仍在核对。")
            if expected is not None and expected != receipt:
                raise ScheduledTaskError("terminal_conflict", "请求回执与原运行结果不一致")
            item.receipt = receipt
        outcome, reason = item.receipt
        if occurrence.state is ScheduledOccurrenceState.TERMINAL:
            if occurrence.outcome != outcome or occurrence.reason_code != reason:
                raise ScheduledTaskError("terminal_conflict", "触发记录与原运行结果不一致")
            return True
        self._store.mark_terminal(
            key,
            outcome=ScheduledOccurrenceOutcome(outcome),
            reason_code=reason,
            now=(snapshot.finished_at if snapshot else None) or self._now(),
            started_at=snapshot.started_at if snapshot else None,
            identity=identity,
            claim=occurrence if item.restarted else None,
            expected=(ScheduledOccurrenceState.SUBMITTED, ScheduledOccurrenceState.RUNNING),
        )
        return True

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None:
            raise ValueError("ScheduledRunTracker clock must be timezone-aware")
        return value.astimezone(UTC)
