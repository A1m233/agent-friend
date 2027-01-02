"""One-shot native requests. Never replay an operation after an ambiguous handoff."""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Condition
from time import monotonic
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .origin import UpdateOrigin
from .protocol import Completion, Snapshot

if TYPE_CHECKING:
    from ..assembly import BridgeRuntime

_TOOL_TIMEOUT = 20.0
_REPLY_TIMEOUT = 60.0
_INSTALL_WINDOW = 30 * 60.0
_PREFERENCES = {"set_auto_update", "set_notify"}
_RESTARTS = {"install", "resume"}
_MUTATIONS = {*_RESTARTS, "cancel", *_PREFERENCES}
_ACTIONS = {"status", "check", *_MUTATIONS}


@dataclass
class _Request:
    origin: UpdateOrigin
    action: str
    deadline: float
    enabled: bool | None = None
    target: str | None = None
    # A command ID identifies one dispatch. Only the desktop assigns the task ID.
    task_id: str | None = None
    restart_deadline: float | None = None
    id: str = field(default_factory=lambda: uuid4().hex)
    claimed: bool = False
    completed: bool = False
    ready: bool = False
    error: str | None = None

    def command(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": self.id, "action": self.action}
        if self.enabled is not None:
            payload["enabled"] = self.enabled
        if self.target:
            payload["targetVersion"] = self.target
        if self.action in {"cancel", "resume"}:
            payload["requestId"] = self.task_id
        return payload


class AppUpdateRelay:
    def __init__(self, runtime: BridgeRuntime) -> None:
        self._runtime = runtime
        self._changed = Condition()
        self._closed = False
        self._snapshot: Snapshot | None = None
        self._requests: dict[str, _Request] = {}
        self._cancelled: dict[tuple[str, str], float] = {}

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._requests.clear()
            self._changed.notify_all()

    def cancel_run(self, session_id: str, run_id: str) -> None:
        with self._changed:
            self._prune()
            self._cancelled[session_id, run_id] = monotonic() + _INSTALL_WINDOW
            for request in self._requests.values():
                if (request.origin.session_id, request.origin.run_id) == (session_id, run_id):
                    request.error = "app_update_stale_request"
            self._changed.notify_all()

    def _prune(self) -> None:
        now = monotonic()
        self._cancelled = {key: end for key, end in self._cancelled.items() if end > now}
        # Keep expired and completed IDs as tombstones for duplicate calls and ACKs.
        for key, request in list(self._requests.items()):
            if now > request.deadline + _INSTALL_WINDOW:
                del self._requests[key]

    def sync(self, snapshot: Snapshot) -> bool:
        with self._changed:
            if self._closed:
                return False
            if self._snapshot is not None and self._snapshot.revision >= snapshot.revision:
                return True
        # Delivery takes the companionship lock. Cancellation can come back
        # through the runtime, so never call it holding the relay condition.
        delivery = self._runtime.session_delivery
        if delivery is not None:
            delivery.sync_update_events(snapshot.model_dump())
        with self._changed:
            if self._closed:
                return False
            if self._snapshot is None or self._snapshot.revision < snapshot.revision:
                self._snapshot = snapshot
                self._changed.notify_all()
            return True

    def claim(self) -> dict[str, Any] | None:
        with self._changed:
            self._prune()
            pending = [r for r in self._requests.values() if not r.claimed and not r.error]
        for request in pending:
            state = request.origin.state(self._runtime)
            with self._changed:
                if self._closed or request.claimed or request.error:
                    continue
                if (
                    state != "running"
                    or monotonic() >= request.deadline
                    or not self._matches(request)
                ):
                    request.error = (
                        "app_update_unavailable"
                        if state == "waiting"
                        else "app_update_stale_request"
                    )
                    self._changed.notify_all()
                    continue
                request.claimed = True
                return request.command()
        return None

    def _matches(self, request: _Request) -> bool:
        current = self._snapshot
        if current is None or request.action == "status":
            return current is not None
        if not current.supported or (request.target and request.target != current.targetVersion):
            return False
        if request.task_id is None:
            return not (request.completed and request.action in _RESTARTS)
        task = current.manualRequest
        if task is None or task.id != request.task_id or task.version != request.target:
            return False
        if request.action == "cancel" and request.completed:
            return task.state == "cancelled"
        return current.manualPending and (
            request.action != "resume" or request.completed or task.state == "paused"
        )

    def complete(self, result: Completion) -> bool:
        with self._changed:
            request = self._requests.get(result.id)
            if request is None or not request.claimed:
                return False
            if request.completed:
                return True
            if request.error or monotonic() >= request.deadline:
                return False
        if not self.sync(result.snapshot):
            return False
        with self._changed:
            if self._closed or request.error or monotonic() >= request.deadline:
                return False
            if request.completed:
                return True
            request.completed = True
            task = result.snapshot.manualRequest
            if request.action in {"install", "status"} and task and result.snapshot.manualPending:
                request.task_id = task.id
            if result.error is not None:
                request.error = {
                    "update_busy": "app_update_busy",
                    "invalid_candidate": "app_update_stale_request",
                    "not_supported": "app_update_unavailable",
                }.get(result.error, "app_update_failed")
            elif not self._matches(request):
                request.error = "app_update_stale_request"
            elif request.action in _RESTARTS:
                request.deadline = monotonic() + _REPLY_TIMEOUT
                if request.action == "resume":
                    # The host also enforces the original deadline for a task
                    # started in Settings, which never had a Bridge request.
                    for previous in self._requests.values():
                        if (
                            previous is not request
                            and previous.action in _RESTARTS
                            and previous.task_id == request.task_id
                        ):
                            previous.error = "app_update_stale_request"
                            if previous.restart_deadline is not None:
                                request.restart_deadline = previous.restart_deadline
                                request.deadline = min(request.deadline, previous.restart_deadline)
            self._changed.notify_all()
            return True

    def _inquiries(self, request: _Request) -> dict[str, UpdateOrigin]:
        return {
            r.origin.message_id: r.origin
            for r in self._requests.values()
            if r.action == "status"
            and r.completed
            and not r.error
            and r.task_id == request.task_id
            and r.origin.session_id == request.origin.session_id
        }

    def install_status(self, request_id: str) -> dict[str, str | int]:
        """Only the native host sees the remaining, non-renewable restart window."""
        with self._changed:
            request = self._requests.get(request_id)
            if request is None or request.action not in _RESTARTS or not request.claimed:
                return {"status": "cancelled"}
            if request.error:
                return {"status": "cancelled"}
            if monotonic() >= request.deadline:
                return self._timeout(request)
            if not request.completed:
                return {"status": "waiting"}
            inquiries = self._inquiries(request)
        state = request.origin.state(
            self._runtime, previously_ready=request.ready, inquiries=inquiries
        )
        with self._changed:
            now = monotonic()
            if (
                self._closed
                or request.error
                or not self._matches(request)
                or state == "cancelled"
                or (request.ready and state == "running")
            ):
                request.error = "app_update_stale_request"
                return {"status": "cancelled"}
            if now >= request.deadline:
                return self._timeout(request)
            if state in ("running", "waiting"):
                return {"status": "waiting"}
            if not request.ready:
                # First confirmation of the durable reply (and delivery for QQ).
                # Rechecks, transport retries and duplicate ACKs cannot renew it.
                request.ready = True
                request.restart_deadline = request.restart_deadline or now + _INSTALL_WINDOW
                request.deadline = request.restart_deadline
            remaining_ms = int((request.deadline - now) * 1000)
            if remaining_ms <= 0:
                return self._timeout(request)
            # A progress call can complete after the first lock is released but
            # before the journal read. Recheck with a consistent set of receipts.
            if state == "checking_input" or inquiries != self._inquiries(request):
                return {"status": "waiting", "reason": "input_pending", "remainingMs": remaining_ms}
            if state == "paused":
                return {"status": "paused", "reason": "input_changed", "remainingMs": remaining_ms}
            return {"status": "ready", "remainingMs": remaining_ms}

    @staticmethod
    def _timeout(request: _Request) -> dict[str, str | int]:
        expired = request.deadline == request.restart_deadline
        return {"status": "cancelled", "reason": "install_expired" if expired else "reply_timeout"}

    def invoke(self, args: dict[str, Any]) -> dict[str, Any]:
        action = args.get("action")
        enabled = args.get("enabled")
        if (
            not isinstance(action, str)
            or action not in _ACTIONS
            or any(
                key not in {"action", "enabled"} and not key.startswith("__agent_friend_")
                for key in args
            )
            or (action in _PREFERENCES and type(enabled) is not bool)
            or (action not in _PREFERENCES and "enabled" in args)
        ):
            raise ValueError("app_update_invalid_request")
        # Capture before provenance checks. A transient read retry must not
        # redirect an older cancellation or resume to a replacement task.
        with self._changed:
            snapshot = None if self._closed else self._snapshot
        origin = UpdateOrigin.capture(self._runtime, args)
        state = origin.state(self._runtime)
        if state == "waiting":
            raise ValueError("app_update_unavailable")
        if state != "running":
            raise ValueError("app_update_not_authorized")
        deadline = monotonic() + _TOOL_TIMEOUT
        if snapshot is None or (not snapshot.supported and action != "status"):
            raise ValueError("app_update_unavailable")
        target = None
        task_id = None
        if action in {"cancel", "resume"}:
            task = snapshot.manualRequest
            if (
                task is None
                or not snapshot.manualPending
                or task.version != snapshot.targetVersion
                or (action == "resume" and task.state != "paused")
            ):
                raise ValueError("app_update_stale_request")
            task_id = task.id
            target = task.version
        elif action == "install":
            if not snapshot.targetVersion:
                snapshot = self._dispatch(_Request(origin, "check", deadline))
            target = snapshot.targetVersion
            if not target or snapshot.phase == "checking":
                raise ValueError("app_update_unavailable")
            if snapshot.manualPending and snapshot.manualRequest is not None:
                # A second install request can only read the existing operation.
                # It cannot replace its source, lift a pause or renew permission.
                action = "status"
                target = None
        result = self._dispatch(_Request(origin, action, deadline, enabled, target, task_id))
        return {
            "status": "accepted" if action in _RESTARTS else "ok",
            "snapshot": result.model_dump(
                exclude={"revision": True, "events": True, "manualRequest": {"id"}}
            ),
        }

    def _dispatch(self, request: _Request) -> Snapshot:
        agent = self._runtime.agent_runtime
        with self._changed:
            self._prune()
            if agent is None or self._closed:
                raise ValueError("app_update_unavailable")
            if (
                (request.origin.session_id, request.origin.run_id) in self._cancelled
                or monotonic() >= request.deadline
                or not self._matches(request)
            ):
                raise ValueError("app_update_stale_request")
            for previous in self._requests.values():
                if (
                    previous.origin.run_id == request.origin.run_id
                    and previous.action == request.action
                    and (
                        previous.origin.call_id == request.origin.call_id
                        or (
                            request.action in _MUTATIONS
                            and previous.origin.message_id == request.origin.message_id
                        )
                    )
                ):
                    raise ValueError("app_update_stale_request")
            if len(self._requests) >= 512:
                raise ValueError("app_update_busy")
            self._requests[request.id] = request
        agent.listeners.publish_app_update_request()
        with self._changed:
            while True:
                if self._closed:
                    raise ValueError("app_update_unavailable")
                if request.error:
                    raise ValueError(request.error)
                snapshot = self._snapshot
                if (
                    request.completed
                    and snapshot is not None
                    and (
                        request.action != "check"
                        or snapshot.phase != "checking"
                        or monotonic() >= request.deadline
                    )
                ):
                    return snapshot
                left = request.deadline - monotonic()
                if left <= 0:
                    request.error = (
                        "app_update_result_unknown" if request.claimed else "app_update_timeout"
                    )
                    raise ValueError(request.error)
                self._changed.wait(left)
