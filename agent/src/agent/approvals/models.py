"""Common approval request fields shared by typed capability payloads."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

ApprovalStatus = Literal[
    "pending",
    "reviewing",
    "approved",
    "denied",
    "expired",
    "cancelled",
    "aborted",
    "timed_out",
    "failed",
]
ApprovalLifetime = Literal["once", "turn", "session", "persistent"]
# A tool request is always one-shot. Only an explicit human decision can
# extend it, and only for a capability that supplies a trusted turn scope.
ENABLED_APPROVAL_LIFETIMES: frozenset[ApprovalLifetime] = frozenset({"once"})
APPROVAL_KINDS = frozenset(
    {
        "filesystem",
        "command",
        "desktop_application",
        "computer_use",
        "social_comment",
        "memory_maintenance",
    }
)
SessionApprovalMode = Literal["per_request", "session_auto", "auto_review", "full_access"]
ApprovalDecisionSource = Literal[
    "user_once",
    "user_turn",
    "user_enable_session_auto",
    "session_auto",
    "request_auto",
    "catastrophic_policy",
    "auto_review",
    "full_access",
]
RiskLevel = Literal["normal", "catastrophic"]


@dataclass(frozen=True)
class TurnApprovalScope:
    """Host-defined resource and action classes covered by one manual decision."""

    target: str
    operation: str
    flags: frozenset[str]
    actions: frozenset[str]

    def covers(self, other: TurnApprovalScope) -> bool:
        return (
            self.target == other.target
            and self.operation == other.operation
            and self.flags == other.flags
            and other.actions <= self.actions
        )


@dataclass(frozen=True)
class SessionApprovalModeState:
    """Effective per-session approval routing state.

    The mode controls how each new typed one-shot request is decided.  It is
    deliberately separate from ``ApprovalLifetime`` so a session setting can
    never turn one approved path or command into a reusable capability.
    """

    mode: SessionApprovalMode = "per_request"
    version: int = 0

    def to_dict(self) -> dict[str, object]:
        return {"approval_mode": self.mode, "approval_mode_version": self.version}


@dataclass(frozen=True)
class RiskAssessment:
    level: RiskLevel
    fingerprint: str
    code: str | None = None
    message: str | None = None
    evidence: tuple[str, ...] = ()

    @property
    def catastrophic(self) -> bool:
        return self.level == "catastrophic"

    def to_dict(self) -> dict[str, object]:
        return {
            "level": self.level,
            "fingerprint": self.fingerprint,
            "code": self.code,
            "message": self.message,
            "evidence": list(self.evidence),
        }


@runtime_checkable
class ApprovalDecisionLike(Protocol):
    @property
    def approved(self) -> bool: ...


@runtime_checkable
class PendingApproval(Protocol):
    request_id: str
    kind: str
    session_id: str
    run_id: str
    tool_call_id: str
    requested_lifetime: ApprovalLifetime
    status: ApprovalStatus
    version: int
    _decision: object | None
    _event: threading.Event
    approval_mode: SessionApprovalMode
    approval_mode_version: int
    decision_source: ApprovalDecisionSource | None
    risk_assessment: RiskAssessment | None

    def to_dict(self) -> dict[str, object]: ...

    def cancelled_decision(self) -> ApprovalDecisionLike: ...

    def fully_approved_decision(self) -> ApprovalDecisionLike: ...


@dataclass
class ApprovalLifecycle:
    """Reusable lifecycle fields for typed approval request dataclasses."""

    request_id: str
    kind: str
    session_id: str
    run_id: str
    tool_call_id: str
    requested_lifetime: ApprovalLifetime = "once"
    version: int = 1
    status: ApprovalStatus = "pending"
    _decision: object | None = field(default=None, repr=False)
    _event: threading.Event = field(default_factory=threading.Event, repr=False)

    def lifecycle_dict(self) -> dict[str, object]:
        return {
            "request_id": self.request_id,
            "kind": self.kind,
            "session_id": self.session_id,
            "run_id": self.run_id,
            "tool_call_id": self.tool_call_id,
            "requested_lifetime": self.requested_lifetime,
            "version": self.version,
            "status": self.status,
        }
