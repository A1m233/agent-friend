"""Reversible admission checks for a supervisor-owned desktop update."""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock, Timer
from typing import TYPE_CHECKING, Literal, Protocol

from agent.session_workspaces.resource_reconciliation import resource_blockers
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from ..assembly import BridgeRuntime

logger = logging.getLogger(__name__)
UpdatePhase = Literal["probe", "prepare", "recheck", "release"]
_PROTECTION = timedelta(minutes=10)
_LEASE_SECONDS = 30.0


class UpdateAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    attempt_id: str = Field(alias="attemptId", min_length=1, max_length=128, pattern=r"^\S+$")
    instance_id: str = Field(alias="instanceId", min_length=1, max_length=128, pattern=r"^\S+$")
    boot_generation: int = Field(alias="bootGeneration", ge=0)
    automatic: bool


class _Participant(Protocol):
    def reserve_update(self, attempt_id: str) -> bool: ...

    def release_update(self, attempt_id: str) -> None: ...


@dataclass
class _Lease:
    attempt: UpdateAttempt
    expires_at: float
    releases: ExitStack


def _stale() -> HTTPException:
    return HTTPException(status_code=409, detail={"code": "stale_update_attempt"})


class BridgeUpdateGuard:
    def __init__(
        self,
        runtime: BridgeRuntime,
        available: Callable[[], bool],
        *,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._runtime = runtime
        self._available = available
        self._monotonic = monotonic
        self._now = now
        self._started = monotonic()
        self._lock = Lock()
        self._lease: _Lease | None = None
        self._retired: deque[str] = deque(maxlen=256)

    def check(self, phase: UpdatePhase, attempt: UpdateAttempt) -> dict[str, object]:
        identity = self._runtime.runtime_identity
        if (
            identity.bridge_instance_id != attempt.instance_id
            or identity.supervisor_generation != attempt.boot_generation
        ):
            raise _stale()
        with self._lock:
            lease = self._current(attempt)
            if phase in ("release", "recheck") and lease is None:
                # A supervisor timeout may overtake a prepare still reading its stores.
                # Its delayed response must not install a reservation after cancellation.
                if phase == "release":
                    self._retired.append(attempt.attempt_id)
                raise _stale()
            if phase == "release":
                self._release()
                return {"ready": True, "reason": None}

        # No owner or lifecycle lock during store reads. In particular a slow recheck
        # cannot prevent a lost host's timer from reopening admission.
        reason = self._blocker(attempt.automatic)
        if lease is None and phase == "prepare" and reason is None:
            with self._lock:
                lease = self._current(attempt)
                if lease is None:
                    reason = self._reserve(attempt)
                    lease = self._lease
            if lease is not None:
                reason = self._blocker(attempt.automatic)

        if lease is not None:
            with self._lock:
                if self._current(attempt) is not lease:
                    raise _stale()
                if reason is not None and phase != "probe":
                    self._release()
        return {"ready": reason is None, "reason": reason}

    def _current(self, attempt: UpdateAttempt) -> _Lease | None:
        if self._lease is not None and self._monotonic() >= self._lease.expires_at:
            self._release()
        if attempt.attempt_id in self._retired or (
            self._lease is not None and self._lease.attempt != attempt
        ):
            raise _stale()
        return self._lease

    def _expire(self, attempt: UpdateAttempt) -> None:
        with self._lock:
            if self._lease is not None and self._lease.attempt == attempt:
                self._release()

    def _release(self) -> None:
        lease, self._lease = self._lease, None
        if lease is not None:
            self._retired.append(lease.attempt.attempt_id)
            lease.releases.close()

    def _reserve(self, attempt: UpdateAttempt) -> str | None:
        runtime = self._runtime
        requests = runtime.session_request_service
        if requests is None or not self._available():
            return "service_unavailable"
        # Pause producers before stopping admission. Unwind in reverse order so
        # queued IM input only resumes once the runtime can accept it again.
        participants: tuple[tuple[_Participant | None, str], ...] = (
            (runtime.schedule_coordinator, "schedule_busy"),
            (runtime.companionship, "task_active"),
            (runtime.session_delivery, "delivery_pending"),
            (runtime.im_runtime, "input_pending"),
            (runtime.command_runtime, "command_active"),
            (requests.input_admission, "input_pending"),
            (runtime.agent_runtime, "task_active"),
        )
        try:
            with ExitStack() as releases:
                for participant, reason in participants:
                    if participant is None:
                        continue
                    if not participant.reserve_update(attempt.attempt_id):
                        return reason
                    releases.callback(participant.release_update, attempt.attempt_id)
                timer = Timer(_LEASE_SECONDS, self._expire, args=(attempt,))
                timer.daemon = True
                timer.start()
                releases.callback(timer.cancel)
                self._lease = _Lease(
                    attempt, self._monotonic() + _LEASE_SECONDS, releases.pop_all()
                )
        except Exception:
            logger.warning("Desktop update admission unavailable")
            return "service_unavailable"
        return None

    def _blocker(self, automatic: bool) -> str | None:
        try:
            return self._read_blocker(automatic)
        except Exception:
            # Owner failures may contain credentials or message data. Return only a code.
            logger.warning("Desktop update activity check unavailable")
            return "activity_unknown"

    def _read_blocker(self, automatic: bool) -> str | None:
        runtime = self._runtime
        agent = runtime.agent_runtime
        coordinator = runtime.schedule_coordinator
        tracker = runtime.scheduled_run_tracker
        requests = runtime.session_request_service
        delivery = runtime.session_delivery
        approvals = runtime.approval_broker
        commands = runtime.command_runtime
        workspaces = runtime.workspace_manager
        if (
            not self._available()
            or agent is None
            or coordinator is None
            or tracker is None
            or requests is None
            or delivery is None
            or approvals is None
            or commands is None
            or workspaces is None
        ):
            return "service_unavailable"
        if automatic:
            if self._monotonic() - self._started < _PROTECTION.total_seconds():
                return "activity_unknown"
            if runtime.presence_registry is None:
                return "activity_unknown"
            last = runtime.presence_registry.last_active_desktop_input()
            if last is not None and self._now() - last < _PROTECTION:
                return "recent_interaction"
            if coordinator.has_work_through(self._now() + _PROTECTION):
                return "tasks_due"
        if approvals.pending():
            return "approval_pending"
        if not tracker.update_idle():
            return "schedule_busy"
        if not commands.update_idle() or resource_blockers(workspaces):
            return "command_active"
        if runtime.companionship is not None and not runtime.companionship.update_idle():
            return "task_active"
        if not delivery.update_idle():
            return "delivery_pending"
        if runtime.im_runtime is not None:
            blocked = runtime.im_runtime.update_blocker(automatic=automatic)
            if blocked:
                return blocked
        blocked = requests.input_admission.update_blocker(
            recent_seconds=_PROTECTION.total_seconds() if automatic else 0
        )
        if blocked:
            return blocked
        if not coordinator.update_idle():
            return "schedule_busy"
        if not agent.update_idle():
            return "task_active"
        return None if self._available() else "service_unavailable"
