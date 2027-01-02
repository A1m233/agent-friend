"""Thread-safe broker for typed approval requests and explicit run-scoped grants."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol, cast
from weakref import WeakValueDictionary

from .automatic import AutomaticApprovals, request_fingerprint
from .models import (
    ENABLED_APPROVAL_LIFETIMES,
    ApprovalDecisionLike,
    SessionApprovalMode,
    SessionApprovalModeState,
    TurnApprovalScope,
)
from .reviewer import ReviewAssessment
from .risk import CatastrophicActionPolicy

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _SurfaceBinding:
    surface: str
    binding_current: Callable[[], bool] | None
    route_id: str | None

    def current(self) -> bool:
        # The host may take its own route lock. Never call it under a broker lock.
        return self.binding_current is None or self.binding_current()


@dataclass(frozen=True)
class _RequestBinding:
    fingerprint: str
    override: SessionApprovalModeState | None
    surface: _SurfaceBinding | None
    run_ended: threading.Event
    session_identity: str | None

    def matches(self, request: Any) -> bool:
        try:
            return not self.run_ended.is_set() and self.fingerprint == request_fingerprint(request)
        except (AttributeError, TypeError, ValueError):
            return False


@dataclass(frozen=True)
class _TurnGrant:
    kind: str
    mode_source: str
    mode_version: int
    scope: TurnApprovalScope
    session_identity: str | None

    @classmethod
    def for_request(cls, request: Any) -> _TurnGrant | None:
        scope = getattr(request, "turn_scope", None)
        if (
            not isinstance(scope, TurnApprovalScope)
            or not scope.target
            or request.approval_mode != "per_request"
            or getattr(request, "review_fallback", None)
            or (request.risk_assessment is not None and request.risk_assessment.catastrophic)
        ):
            return None
        binding = getattr(request, "_approval", None)
        return cls(
            request.kind,
            request.approval_mode_source,
            request.approval_mode_version,
            scope,
            binding.session_identity if binding is not None else None,
        )

    def covers(self, other: _TurnGrant) -> bool:
        return (
            self.kind == other.kind
            and self.session_identity == other.session_identity
            and self.mode_source == other.mode_source
            and self.mode_version == other.mode_version
            and self.scope.covers(other.scope)
        )


class ApprovalModeStore(Protocol):
    def get(self, session_id: str) -> Any: ...

    def approval_identity(self, session_id: str) -> str: ...

    def compare_and_set_approval_mode(
        self,
        session_id: str,
        *,
        expected_version: int,
        mode: SessionApprovalMode,
        expected_identity: str | None = None,
    ) -> tuple[SessionApprovalModeState, bool]: ...


class ApprovalModeConflictError(RuntimeError):
    def __init__(self, current: SessionApprovalModeState) -> None:
        super().__init__("session approval mode changed")
        self.current = current


class ApprovalRequestStaleError(RuntimeError):
    pass


class ApprovalBroker:
    """Own the lifecycle and routing of every local capability approval.

    Resource-specific request types still own their exact decision payloads.
    This broker is the single control plane for pending state, session-mode
    routing, cancellation and notifications, so command and filesystem paths
    cannot drift into parallel state machines.
    """

    def __init__(
        self,
        *,
        mode_store: ApprovalModeStore | None = None,
        risk_policy: CatastrophicActionPolicy | None = None,
        session_exists: Callable[[str], bool] | None = None,
        on_mode_changed: Callable[[str, SessionApprovalModeState], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, Any] = {}
        self._turn_grants: dict[tuple[str, str], set[_TurnGrant]] = {}
        self._run_modes: dict[tuple[str, str], SessionApprovalModeState] = {}
        self._run_surfaces: dict[tuple[str, str], _SurfaceBinding] = {}
        # A run can end after a decision was issued but before its first side effect.
        self._live_runs = WeakValueDictionary[tuple[str, str], threading.Event]()
        self._listeners: list[Callable[[dict[str, object]], None]] = []
        self._session_locks: dict[str, threading.RLock] = {}
        self._mode_store = mode_store
        self._risk_policy = risk_policy
        self._session_exists = session_exists
        self._on_mode_changed = on_mode_changed
        self.is_companionship: Callable[[str], bool] = lambda _: False
        self.automatic: AutomaticApprovals | None = None

    def add_listener(self, listener: Callable[[dict[str, object]], None]) -> None:
        with self._lock:
            self._listeners.append(listener)

    def register_surface_run(
        self,
        session_id: str,
        run_id: str,
        surface: str,
        *,
        binding_current: Callable[[], bool] | None = None,
        route_id: str | None = None,
    ) -> None:
        """Register a host-owned approval route, never a model-supplied capability."""
        if not session_id or not run_id or surface != "im:qq":
            raise ValueError("invalid approval surface registration")
        with self._session_lock(session_id), self._lock:
            key = (session_id, run_id)
            if key in self._run_surfaces:
                raise ValueError("duplicate approval surface registration")
            self._run_surfaces[key] = _SurfaceBinding(surface, binding_current, route_id)

    def unregister_surface_run(
        self, session_id: str, run_id: str, *, cancel_pending: bool = True
    ) -> None:
        """Withdraw the route for new proposals. Existing proposals can outlive a segment."""
        with self._session_lock(session_id):
            with self._lock:
                self._run_surfaces.pop((session_id, run_id), None)
                if cancel_pending:
                    self._retire_run_locked((session_id, run_id))
            if cancel_pending:
                self._cancel_session_requests(session_id, lambda item: item.run_id == run_id)

    def _binding(self, session_id: str, run_id: str, surface: str) -> _SurfaceBinding | None:
        with self._lock:
            binding = self._run_surfaces.get((session_id, run_id))
        if binding is not None and binding.surface == surface and binding.current():
            return binding
        return None

    def trusted_route(self, session_id: str, run_id: str, surface: str) -> bool:
        if not session_id or not run_id:
            return False
        if surface in {"", "inner_world"}:
            return self.automatic is not None and self.is_companionship(session_id)
        return surface == "desktop_chat" or self._binding(session_id, run_id, surface) is not None

    def surface_available(self, session_id: str, run_id: str, surface: str) -> bool:
        if self.mode_state(session_id, run_id).mode in {"auto_review", "full_access"}:
            return True
        return surface == "desktop_chat" or self._binding(session_id, run_id, surface) is not None

    def mode_state(self, session_id: str, run_id: str | None = None) -> SessionApprovalModeState:
        return self._effective_policy(session_id, run_id)[0]

    def _session_identity(self, session_id: str) -> str | None:
        store = self._mode_store
        return store.approval_identity(session_id) if store is not None else None

    def _effective_policy(
        self, session_id: str, run_id: str | None
    ) -> tuple[SessionApprovalModeState, str]:
        if self.automatic is not None and self.is_companionship(session_id):
            mode, version = self.automatic.mode()
            return SessionApprovalModeState(cast(SessionApprovalMode, mode), version), "global"
        if run_id is not None:
            with self._lock:
                override = self._run_modes.get((session_id, run_id))
            if override is not None:
                return override, "request"
        store = self._mode_store
        if store is None:
            return SessionApprovalModeState(), "session"
        metadata = store.get(session_id)
        state = SessionApprovalModeState(
            getattr(metadata, "approval_mode", "per_request"),
            getattr(metadata, "approval_mode_version", 0),
        )
        return state, "session"

    @contextmanager
    def run_mode(
        self, session_id: str, run_id: str, mode: SessionApprovalMode | None
    ) -> Iterator[None]:
        """Bind a trusted request override without writing session settings."""
        if mode is None:
            yield
            return
        with self._session_lock(session_id), self._lock:
            key = (session_id, run_id)
            if key in self._run_modes:
                raise ValueError("duplicate run approval binding")
            self._run_modes[key] = SessionApprovalModeState(mode, 1)
        try:
            yield
        finally:
            with self._session_lock(session_id), self._lock:
                self._run_modes.pop(key, None)
                self._turn_grants.pop(key, None)

    def turn_grant_current(self, request: Any) -> bool:
        with self._session_lock(request.session_id):
            return self.policy_current(request) and self._has_turn_grant(request)

    def _has_turn_grant(self, request: Any) -> bool:
        """Caller holds the session lock and checked the effective mode."""
        grant = _TurnGrant.for_request(request)
        if grant is None:
            return False
        if self._session_exists is not None and not self._session_exists(request.session_id):
            return False
        key = (request.session_id, request.run_id)
        with self._lock:
            source = "request" if key in self._run_modes else "session"
            return grant.mode_source == source and any(
                item.covers(grant) for item in self._turn_grants.get(key, ())
            )

    @staticmethod
    def can_allow_turn(request: Any) -> bool:
        return request.status == "pending" and _TurnGrant.for_request(request) is not None

    def policy_current(self, request: Any) -> bool:
        binding = getattr(request, "_approval", None)
        if not isinstance(binding, _RequestBinding):
            return False
        current, source = self._effective_policy(request.session_id, request.run_id)
        mode = request.approval_mode
        if mode == "per_request" and request.review_fallback:
            # Manual fallback changes the card, not the underlying approval setting.
            mode = "auto_review"
        return (
            source == request.approval_mode_source
            and current.mode == mode
            and current.version == request.approval_mode_version
            and (source != "request" or current is binding.override)
            and binding.session_identity == self._session_identity(request.session_id)
        )

    def decision_current(self, request: Any) -> bool:
        """Revalidate the original action and authority immediately before use."""
        if (
            request.status != "approved"
            or request._decision is None
            or not request._decision.approved
            or not isinstance(getattr(request, "_approval", None), _RequestBinding)
            or not request._approval.matches(request)
        ):
            return False
        binding = request._approval.surface
        if binding is not None and not binding.current():
            return False
        with self._session_lock(request.session_id):
            if request._approval.run_ended.is_set() or not self.policy_current(request):
                return False
            if request.decision_source == "user_turn":
                return self._has_turn_grant(request)
            return self._session_exists is None or self._session_exists(request.session_id)

    def reassess(self, request: Any) -> Any | None:
        """Re-run the deterministic policy immediately before a side effect."""

        if request.approval_mode in {"auto_review", "full_access"} and not self.policy_current(
            request
        ):
            from .models import RiskAssessment

            return RiskAssessment(
                "catastrophic",
                "global_policy_changed",
                "approval_policy_changed",
                "授权模式已改变；请重新审批。",
            )
        if self._risk_policy is None:
            return None
        return self._risk_policy.assess(request)

    def set_session_mode(
        self,
        session_id: str,
        *,
        mode: SessionApprovalMode,
        expected_version: int,
    ) -> SessionApprovalModeState:
        if self.is_companionship(session_id):
            raise ValueError("自主陪伴的授权模式请在自主陪伴设置中调整。")
        lock = self._session_lock(session_id)
        changed = False
        resolved: tuple[Any, ...] = ()
        listeners: tuple[Callable[[dict[str, object]], None], ...] = ()
        with lock:
            self._require_session(session_id)
            identity = self._session_identity(session_id)
            state, changed = self._set_mode_locked(
                session_id,
                mode=mode,
                expected_version=expected_version,
                expected_identity=identity,
            )
            if changed and state.mode == "session_auto":
                with self._lock:
                    resolved = self._resolve_pending_for_session_auto_locked(
                        session_id,
                        state,
                        session_identity=identity,
                    )
                    listeners = tuple(self._listeners)
        if changed:
            self._notify_mode_changed(session_id, state)
        for request in resolved:
            self._notify(listeners, request)
        return state

    def request(self, request: Any, *, timeout_seconds: float, surface: str | None = None) -> Any:
        from ..tool_runtime.control import ToolInvocationControl

        control = ToolInvocationControl.current()
        if control is not None:
            control.check_cancelled()
        decision = self._request(request, timeout_seconds=timeout_seconds, surface=surface)
        # The decision can win the broker race while the owning run has already stopped.
        if control is not None and request.status == "approved":
            control.check_cancelled()
        return decision

    def _request(self, request: Any, *, timeout_seconds: float, surface: str | None) -> Any:
        from ..tool_runtime.control import ToolInvocationControl

        if request.requested_lifetime not in ENABLED_APPROVAL_LIFETIMES:
            raise ValueError(f"approval lifetime is not enabled: {request.requested_lifetime}")
        binding = (
            self._binding(request.session_id, request.run_id, surface)
            if surface == "im:qq"
            else None
        )
        fingerprint = request_fingerprint(request)
        assessment = self._risk_policy.assess(request) if self._risk_policy is not None else None
        lock = self._session_lock(request.session_id)
        immediate = False
        with lock:
            if request.status != "pending" or request._event.is_set():
                raise ApprovalRequestStaleError("approval request is no longer pending")
            if getattr(request, "_approval", None) is not None:
                raise ValueError(f"duplicate approval request: {request.request_id}")
            # An id and version zero can both be reused by a replacement journal.
            identity = self._session_identity(request.session_id)
            mode_state, source = self._effective_policy(request.session_id, request.run_id)
            # Serialize registration with cancel_run. It may have drained the pending
            # set while this worker was assessing risk or resolving the current mode.
            control = ToolInvocationControl.current()
            if control is not None:
                control.check_cancelled()
            request.approval_mode = mode_state.mode
            request.approval_mode_version = mode_state.version
            request.approval_mode_source = source
            key = (request.session_id, request.run_id)
            with self._lock:
                request._approval = _RequestBinding(
                    fingerprint,
                    mode_state if source == "request" else None,
                    binding,
                    self._live_runs.setdefault(key, threading.Event()),
                    identity,
                )
            request.risk_assessment = assessment
            automatic = (
                self.automatic if mode_state.mode in {"auto_review", "full_access"} else None
            )
            manual_surface = surface
            # A new reply segment cannot acquire an existing proposal. Check
            # registration again under the session lock after preparing it.
            if surface not in {None, "desktop_chat"} and (
                binding is None or self._run_surfaces.get(key) is not binding
            ):
                manual_surface = ""
            if manual_surface == "" and (automatic is None or surface == "im:qq"):
                automatic = None
                immediate = True
                request._decision = request.cancelled_decision()
                request.status = "cancelled"
                request.version += 1
                request._event.set()
                with self._lock:
                    listeners = tuple(self._listeners)
            elif automatic is None and (
                mode_state.mode == "session_auto" or self._has_turn_grant(request)
            ):
                immediate = True
                if assessment is not None and assessment.catastrophic:
                    decision = request.cancelled_decision()
                    request.decision_source = "catastrophic_policy"
                    request.status = "denied"
                else:
                    decision = request.fully_approved_decision()
                    request.decision_source = (
                        "user_turn"
                        if mode_state.mode == "per_request"
                        else "request_auto"
                        if request.approval_mode_source == "request"
                        else "session_auto"
                    )
                    request.status = "approved"
                request._decision = decision
                request.version += 1
                request._event.set()
                with self._lock:
                    listeners = tuple(self._listeners)
            else:
                with self._lock:
                    if request.request_id in self._pending:
                        raise ValueError(f"duplicate approval request: {request.request_id}")
                    self._pending[request.request_id] = request
                    listeners = tuple(self._listeners)
        if automatic is not None:
            try:
                return automatic.decide(
                    request,
                    timeout=timeout_seconds,
                    publish=lambda: self._notify(listeners, request, surface=manual_surface),
                    policy_current=lambda: self.policy_current(request),
                    manual_fallback=lambda status, review: self._manual_fallback(
                        request,
                        status,
                        review,
                        surface=manual_surface,
                        timeout_seconds=timeout_seconds,
                        listeners=listeners,
                    ),
                )
            finally:
                with self._lock:
                    self._pending.pop(request.request_id, None)
        self._notify(listeners, request, surface=manual_surface)
        if immediate:
            return request._decision

        return self._wait_for_decision(request, timeout_seconds=timeout_seconds)

    def _manual_fallback(
        self,
        request: Any,
        status: str,
        review: ReviewAssessment | None,
        *,
        surface: str | None,
        timeout_seconds: float,
        listeners: tuple[Callable[[dict[str, object]], None], ...],
    ) -> bool:
        """Hand the same action to the existing human flow, without a terminal gap."""
        binding = request._approval.surface
        if surface == "" or (binding is not None and not binding.current()):
            return False
        with self._session_lock(request.session_id):
            if (
                self.is_companionship(request.session_id)
                or request.approval_mode != "auto_review"
                or not self.policy_current(request)
                or request._event.is_set()
            ):
                return False
            with self._lock:
                if self._pending.get(request.request_id) is not request:
                    return False
                assert request is not None
                request.approval_mode = "per_request"
                request.decision_source = None
                request.review_fallback = status
                request.review_assessment = review.to_dict() if review else None
                request.review_context = None
                request.status = "pending"
                request.version += 1
        self._notify(listeners, request, surface=surface)
        self._wait_for_decision(request, timeout_seconds=timeout_seconds)
        return True

    def _wait_for_decision(self, request: Any, *, timeout_seconds: float) -> Any:
        lock = self._session_lock(request.session_id)

        if not request._event.wait(timeout_seconds):
            with lock, self._lock:
                if request._event.is_set():
                    self._pending.pop(request.request_id, None)
                    return request._decision
                self._pending.pop(request.request_id, None)
                request.status = "expired"
                request.version += 1
                listeners = tuple(self._listeners)
            self._notify(listeners, request)
            return None
        with lock, self._lock:
            self._pending.pop(request.request_id, None)
        return request._decision

    def pending(
        self,
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        kind: str | None = None,
    ) -> tuple[Any, ...]:
        with self._lock:
            return tuple(
                request
                for request in self._pending.values()
                if (session_id is None or request.session_id == session_id)
                and (run_id is None or request.run_id == run_id)
                and (kind is None or request.kind == kind)
                and not request._event.is_set()
            )

    def pending_for_session(self, session_id: str) -> tuple[Any, ...]:
        return self.pending(session_id=session_id)

    def decide(
        self,
        request_id: str,
        decision: ApprovalDecisionLike,
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        expected_kind: str | None = None,
        lifetime: str = "once",
        expected_version: int | None = None,
    ) -> bool:
        if lifetime == "turn":
            if not (
                decision.approved and session_id and run_id and expected_version and expected_kind
            ):
                return False
        elif lifetime not in ENABLED_APPROVAL_LIFETIMES:
            return False
        effective_session_id = session_id or self._pending_session_id(request_id)
        if effective_session_id is None:
            return False
        lock = self._session_lock(effective_session_id)
        with lock:
            if self._session_exists is not None and not self._session_exists(effective_session_id):
                return False
            with self._lock:
                proposal = self._pending.get(request_id)
            if (
                proposal is None
                or (expected_version is not None and proposal.version != expected_version)
                or not self._matches_pending(
                    proposal,
                    session_id=effective_session_id,
                    run_id=run_id,
                    expected_kind=expected_kind,
                    lifetime="once",
                )
            ):
                return False
            # Keep the session lock while checking storage, never the global queue lock.
            # A stale proposal can still be denied.
            if decision.approved and (
                not proposal._approval.matches(proposal) or not self.policy_current(proposal)
            ):
                return False
            with self._lock:
                request = self._pending.get(request_id)
                if request is None or request is not proposal or request._event.is_set():
                    return False
                if lifetime == "turn":
                    key = (request.session_id, request.run_id)
                    grant = _TurnGrant.for_request(request)
                    if grant is None:
                        return False
                    self._turn_grants.setdefault(key, set()).add(grant)
                request._decision = decision
                request.decision_source = "user_turn" if lifetime == "turn" else "user_once"
                request.status = "approved" if decision.approved else "denied"
                request.version += 1
                request._event.set()
                listeners = tuple(self._listeners)
        self._notify(listeners, request)
        return True

    def decide_and_enable_session_auto(
        self,
        request_id: str,
        *,
        session_id: str,
        run_id: str,
        expected_request_version: int,
        expected_mode_version: int,
        precondition: Callable[[Any], None] | None = None,
    ) -> SessionApprovalModeState:
        if self.is_companionship(session_id):
            raise ValueError("请在自主陪伴设置中选择授权模式。")
        lock = self._session_lock(session_id)
        resolved: tuple[Any, ...] = ()
        with lock:
            self._require_session(session_id)
            with self._lock:
                request = self._pending.get(request_id)
                if (
                    request is None
                    or not self._matches_pending(
                        request,
                        session_id=session_id,
                        run_id=run_id,
                        expected_kind=None,
                        lifetime="once",
                    )
                    or request.version != expected_request_version
                    or not request._approval.matches(request)
                ):
                    raise ApprovalRequestStaleError("approval request is no longer pending")
            assert request is not None
            if request.approval_mode_source != "session" or (session_id, run_id) in self._run_modes:
                raise ApprovalRequestStaleError("本次请求使用独立权限配置，请选择仅本次允许。")
            identity = request._approval.session_identity
            if (
                request.approval_mode_version != expected_mode_version
                or identity != self._session_identity(session_id)
            ):
                raise ApprovalRequestStaleError("approval request is no longer current")
            pending_request = cast(Any, request)
            if precondition is not None:
                precondition(pending_request)
            state, changed = self._set_mode_locked(
                session_id,
                mode="session_auto",
                expected_version=expected_mode_version,
                expected_identity=identity,
            )
            # Only a successful transition can approve a pending manual card.
            # A restored session can already have this mode at the same version.
            if not changed:
                raise ApprovalModeConflictError(state)
            with self._lock:
                current = self._pending.get(request_id)
                if (
                    current is None
                    or current is not pending_request
                    or pending_request._event.is_set()
                ):
                    raise ApprovalRequestStaleError("approval request changed during transition")
                pending_request._decision = pending_request.fully_approved_decision()
                pending_request.decision_source = "user_enable_session_auto"
                pending_request.status = "approved"
                pending_request.approval_mode = state.mode
                pending_request.approval_mode_version = state.version
                pending_request.version += 1
                pending_request._event.set()
                resolved = self._resolve_pending_for_session_auto_locked(
                    session_id,
                    state,
                    session_identity=identity,
                    exclude_request_id=request_id,
                )
                listeners = tuple(self._listeners)
        self._notify(listeners, pending_request)
        for request in resolved:
            self._notify(listeners, request)
        self._notify_mode_changed(session_id, state)
        return state

    def cancel_run(self, session_id: str, run_id: str) -> None:
        self.unregister_surface_run(session_id, run_id)

    def _retire_run_locked(self, key: tuple[str, str]) -> None:
        self._turn_grants.pop(key, None)
        ended = self._live_runs.pop(key, None)
        if ended is not None:
            ended.set()

    def finish_run(self, session_id: str, run_id: str) -> None:
        """Retire grants even when the run completed without cancellation."""
        self.cancel_run(session_id, run_id)
        if self.automatic is not None:
            self.automatic.finish_run(session_id, run_id)

    def cancel_request(self, session_id: str, run_id: str, request_id: str) -> bool:
        """Retire only this pending proposal when its owning interaction goes away."""
        return self._cancel_session_requests(
            session_id, lambda item: item.run_id == run_id and item.request_id == request_id
        )

    def deny_session(self, session_id: str) -> None:
        """Compatibility entrypoint; new cancellation paths should use cancel_run."""

        with self._session_lock(session_id):
            with self._lock:
                for key in set(self._turn_grants).union(self._live_runs):
                    if key[0] == session_id:
                        self._retire_run_locked(key)
            self._cancel_session_requests(session_id, lambda _item: True)

    def _cancel_session_requests(
        self,
        session_id: str,
        predicate: Callable[[Any], bool],
    ) -> bool:
        lock = self._session_lock(session_id)
        with lock, self._lock:
            requests = [
                request
                for request in self._pending.values()
                if request.session_id == session_id
                and predicate(request)
                and not request._event.is_set()
            ]
            for request in requests:
                request._decision = request.cancelled_decision()
                request.status = "cancelled"
                request.version += 1
                request._event.set()
            listeners = tuple(self._listeners)
        for request in requests:
            self._notify(listeners, request)
        return bool(requests)

    def _set_mode_locked(
        self,
        session_id: str,
        *,
        mode: SessionApprovalMode,
        expected_version: int,
        expected_identity: str | None,
    ) -> tuple[SessionApprovalModeState, bool]:
        store = self._mode_store
        if store is None:
            raise RuntimeError("session approval mode store is unavailable")
        current = self.mode_state(session_id)
        if current.version != expected_version:
            raise ApprovalModeConflictError(current)
        if current.mode == mode:
            return current, False
        state, changed = store.compare_and_set_approval_mode(
            session_id,
            expected_version=expected_version,
            mode=mode,
            expected_identity=expected_identity,
        )
        if not changed:
            if state.mode == mode and state.version == expected_version:
                return state, False
            raise ApprovalModeConflictError(state)
        return state, True

    def _resolve_pending_for_session_auto_locked(
        self,
        session_id: str,
        state: SessionApprovalModeState,
        *,
        session_identity: str | None,
        exclude_request_id: str | None = None,
    ) -> tuple[Any, ...]:
        """Resolve pre-existing pending requests after an acknowledged auto-mode switch.

        The caller holds both the per-session lock and ``self._lock``.  Normal
        requests receive their exact full decision; catastrophic requests are
        denied by the same deterministic policy used for newly-created requests.
        """

        resolved = tuple(
            request
            for request in self._pending.values()
            if request.session_id == session_id
            and request._approval.session_identity == session_identity
            and request.approval_mode_version == state.version - 1
            and request.approval_mode_source == "session"
            and (session_id, request.run_id) not in self._run_modes
            and request.approval_mode == "per_request"
            and request.request_id != exclude_request_id
            and not request._event.is_set()
        )
        for request in resolved:
            assessment = request.risk_assessment
            if assessment is not None and assessment.catastrophic:
                request._decision = request.cancelled_decision()
                request.decision_source = "catastrophic_policy"
                request.status = "denied"
            else:
                request._decision = request.fully_approved_decision()
                request.decision_source = "session_auto"
                request.status = "approved"
            request.approval_mode = state.mode
            request.approval_mode_version = state.version
            request.version += 1
            request._event.set()
        return resolved

    def _require_session(self, session_id: str) -> None:
        if self._session_exists is not None and not self._session_exists(session_id):
            raise KeyError(session_id)

    def _session_lock(self, session_id: str) -> threading.RLock:
        with self._lock:
            return self._session_locks.setdefault(session_id, threading.RLock())

    def _pending_session_id(self, request_id: str) -> str | None:
        with self._lock:
            request = self._pending.get(request_id)
            return request.session_id if request is not None else None

    @staticmethod
    def _matches_pending(
        request: Any | None,
        *,
        session_id: str | None,
        run_id: str | None,
        expected_kind: str | None,
        lifetime: str,
    ) -> bool:
        return bool(
            request is not None
            and request.approval_mode == "per_request"
            and not request._event.is_set()
            and (session_id is None or request.session_id == session_id)
            and (run_id is None or request.run_id == run_id)
            and (expected_kind is None or request.kind == expected_kind)
            and request.requested_lifetime == lifetime
        )

    def _notify_mode_changed(
        self,
        session_id: str,
        state: SessionApprovalModeState,
    ) -> None:
        callback = self._on_mode_changed
        if callback is None:
            return
        try:
            callback(session_id, state)
        except Exception:
            logger.warning("approval mode listener failed", exc_info=True)

    @staticmethod
    def _notify(
        listeners: tuple[Callable[[dict[str, object]], None], ...],
        request: Any,
        *,
        surface: str | None = None,
    ) -> None:
        payload = request.to_dict()
        if surface is not None:
            payload["approval_surface"] = surface
            binding = request._approval.surface
            if binding is not None and binding.route_id is not None:
                payload["approval_route_id"] = binding.route_id
        for listener in listeners:
            try:
                listener(payload)
            except Exception:
                logger.warning("approval listener failed", exc_info=True)


__all__ = [
    "ApprovalBroker",
    "ApprovalModeConflictError",
    "ApprovalRequestStaleError",
]
