"""One approval boundary for prepared actions, including direct host tool calls."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, NamedTuple

from ..tool_runtime.control import ToolInvocationControl
from .broker import ApprovalBroker


class _ApprovalScope(NamedTuple):
    kind: str | None
    session_id: str
    run_id: str
    tool_call_id: str
    surface: str


_scope: ContextVar[_ApprovalScope | None] = ContextVar("approval_scope", default=None)


@contextmanager
def approval_scope(kind: str | None, args: dict[str, Any]) -> Iterator[bool]:
    """Freeze the host's identity before handing arguments to the implementation."""
    if kind is None:
        # A nested query must not inherit the calling tool's approval authority.
        scope = _ApprovalScope(None, "", "", "", "")
    elif kind == "memory_maintenance":
        from ..memory_maintenance.dispatch import INVOCATION_ARG

        invocation = args.get(INVOCATION_ARG)
        scope = _ApprovalScope(
            kind,
            getattr(invocation, "session_id", ""),
            getattr(invocation, "run_id", ""),
            getattr(invocation, "tool_call_id", ""),
            getattr(invocation, "surface", ""),
        )
    else:
        prefix = "__agent_friend_" if kind == "social_comment" else "__agent_friend_current_"
        scope = _ApprovalScope(
            kind,
            args.get("__agent_friend_current_session_id", ""),
            args.get(prefix + "run_id", ""),
            args.get(prefix + "tool_call_id", ""),
            args.get("__agent_friend_interaction_surface", ""),
        )
    token = _scope.set(scope)
    try:
        yield kind is None or all(
            isinstance(value, str) and value
            for value in (scope.session_id, scope.run_id, scope.tool_call_id)
        )
    finally:
        _scope.reset(token)


def approval_available(
    broker: ApprovalBroker | None, session_id: str, run_id: str, surface: str
) -> bool:
    """An automatic decision needs no prompt, but still needs a trusted origin."""
    return bool(
        broker is not None
        and session_id
        and run_id
        and broker.trusted_route(session_id, run_id, surface)
        and broker.surface_available(session_id, run_id, surface)
    )


def request_approval(
    broker: ApprovalBroker,
    request: Any,
    *,
    surface: str,
    control: ToolInvocationControl | None = None,
) -> Any:
    """Preserve the capability's typed decision, including partial file grants."""
    session_id, run_id = request.session_id, request.run_id
    bound = _scope.get()
    if (
        (
            bound is not None
            and bound != (request.kind, session_id, run_id, request.tool_call_id, surface)
        )
        or not request.tool_call_id
        or not approval_available(broker, session_id, run_id, surface)
    ):
        request.status = "cancelled"
        request.review_context = None
        return request.cancelled_decision()
    control = control or ToolInvocationControl.current() or ToolInvocationControl()

    def cancel(_: str) -> None:
        broker.cancel_request(session_id, run_id, request.request_id)

    token = control.add_cancel_callback(cancel)
    try:
        with control.bind():
            control.check_cancelled()
            decision = broker.request(request, timeout_seconds=300, surface=surface)
            if decision is not None and decision.approved:
                control.check_cancelled()
                if not broker.decision_current(request):
                    request.status = "cancelled"
                    return request.cancelled_decision()
            return decision
    finally:
        control.remove_cancel_callback(token)
        request.review_context = None
