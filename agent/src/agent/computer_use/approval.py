"""Host-owned approval of one target and the complete ordered input batch."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import uuid4

from ..approvals import ApprovalBroker
from ..approvals.models import (
    ApprovalDecisionSource,
    ApprovalLifecycle,
    RiskAssessment,
    SessionApprovalMode,
    TurnApprovalScope,
)
from ..command_runtime.models import CommandApprovalDecision
from ..tool_runtime.control import ToolInvocationControl


@dataclass
class PendingComputerApproval(ApprovalLifecycle):
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    turn_scope: TurnApprovalScope | None = field(default=None, repr=False)
    approval_mode: SessionApprovalMode = "per_request"
    approval_mode_source: str = "session"
    approval_mode_version: int = 0
    decision_source: ApprovalDecisionSource | None = None
    risk_assessment: RiskAssessment | None = None
    review_assessment: dict[str, object] | None = None
    review_fallback: str | None = None
    review_fingerprint: str | None = None
    review_context: object | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, object]:
        return {
            **self.lifecycle_dict(),
            "reason": self.reason,
            "details": deepcopy(self.details),
            "can_allow_turn": ApprovalBroker.can_allow_turn(self),
            "approval_mode": self.approval_mode,
            "approval_mode_source": self.approval_mode_source,
            "approval_mode_version": self.approval_mode_version,
            "decision_source": self.decision_source,
            "review": self.review_assessment,
            "review_fallback": self.review_fallback,
            "review_fingerprint": self.review_fingerprint,
            "risk": self.risk_assessment.to_dict() if self.risk_assessment else None,
        }

    @staticmethod
    def cancelled_decision() -> CommandApprovalDecision:
        return CommandApprovalDecision(allow=False)

    @staticmethod
    def fully_approved_decision() -> CommandApprovalDecision:
        return CommandApprovalDecision(allow=True)


def request_approval(
    broker: ApprovalBroker,
    control: ToolInvocationControl,
    *,
    session_id: str,
    run_id: str,
    tool_call_id: str,
    surface: str,
    review_context: object | None,
    reason: str,
    application_id: str,
    application: str,
    window_title: str,
    operation: Literal["discover", "observe", "act"],
    foreground: bool,
    screenshot: bool,
    actions: list[dict[str, Any]],
) -> PendingComputerApproval:
    """The caller owns window resolution and validation before and after approval."""
    if not all((session_id, run_id, tool_call_id)):
        raise ValueError("missing_execution_identity")
    if (operation == "act") != bool(actions):
        raise ValueError("invalid_computer_operation")
    scope = None
    if operation != "discover" and application_id and application:
        flags = frozenset(
            name
            for name, enabled in (("foreground", foreground), ("screenshot", screenshot))
            if enabled
        )
        scope = TurnApprovalScope(
            target=application_id,
            operation=operation,
            flags=flags,
            actions=frozenset(action["type"] for action in actions),
        )
    request = PendingComputerApproval(
        request_id=f"computerreq_{uuid4().hex}",
        kind="computer_use",
        session_id=session_id,
        run_id=run_id,
        tool_call_id=tool_call_id,
        reason=reason,
        details={
            "application": application,
            "window_title": window_title,
            "operation": operation,
            "foreground": foreground,
            "screenshot": screenshot,
            "actions": deepcopy(actions),
        },
        turn_scope=scope,
        review_context=review_context,
    )

    def cancel_pending(_reason: str) -> None:
        broker.cancel_request(session_id, run_id, request.request_id)

    token = control.add_cancel_callback(cancel_pending)
    try:
        # Bind here as well as in the executor. The broker checks the same stop
        # token while registering, including cancellation just before registration.
        with control.bind():
            broker.request(request, timeout_seconds=300, surface=surface)
    finally:
        control.remove_cancel_callback(token)
        request.review_context = None
    control.check_cancelled()
    return request


def approval_current(broker: ApprovalBroker, request: PendingComputerApproval) -> bool:
    """Recheck before dispatch, including between actions in a batch."""
    if request.status != "approved":
        return False
    if request.decision_source == "user_turn":
        return broker.turn_grant_current(request)
    if request.decision_source == "user_once" and request.review_fallback:
        state = broker.mode_state(request.session_id, request.run_id)
        return state.mode == "auto_review" and state.version == request.approval_mode_version
    return broker.policy_current(request)
