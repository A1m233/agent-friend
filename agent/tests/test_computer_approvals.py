from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from agent.approvals import ApprovalBroker, CatastrophicActionPolicy, SessionApprovalMode
from agent.approvals.automatic import AutomaticApprovals
from agent.approvals.reviewer import ReviewAssessment
from agent.computer_use.approval import PendingComputerApproval, request_approval
from agent.memory_maintenance.approval import PendingMemoryApproval
from agent.sessions.metadata import SessionMetadataStore
from agent.tool_runtime.control import ToolInvocationCancelled, ToolInvocationControl


def propose(broker: ApprovalBroker, **overrides: Any) -> PendingComputerApproval:
    arguments = {
        "session_id": "chat",
        "run_id": "one",
        "tool_call_id": "call",
        "surface": "desktop_chat",
        "review_context": None,
        "reason": "编辑测试文档",
        "application_id": "pid-start-time",
        "application": "Editor",
        "window_title": "First",
        "operation": "act",
        "foreground": False,
        "screenshot": False,
        "actions": [{"type": "click", "target": "note"}, {"type": "type_text", "text": "春天"}],
        **overrides,
    }
    return request_approval(broker, arguments.pop("control", ToolInvocationControl()), **arguments)


def manual_broker(tmp_path: Path, lifetime: str = "turn", allow_count: int = 1) -> ApprovalBroker:
    """Decide a fixed number of requests without waiting for a real user."""
    broker = ApprovalBroker(
        mode_store=SessionMetadataStore(tmp_path / "metadata.json"),
        risk_policy=CatastrophicActionPolicy(),
    )

    def decide(payload: dict[str, object]) -> None:
        nonlocal allow_count
        if payload["status"] != "pending":
            return
        request = broker.pending()[0]
        allow = allow_count > 0
        allow_count -= 1
        accepted = broker.decide(
            request.request_id,
            request.fully_approved_decision() if allow else request.cancelled_decision(),
            session_id=request.session_id,
            run_id=request.run_id,
            expected_kind=request.kind,
            expected_version=request.version,
            lifetime=lifetime if allow else "once",
        )
        if not accepted:
            broker.cancel_run(request.session_id, request.run_id)

    broker.add_listener(decide)
    return broker


def test_turn_is_explicit_and_scoped_to_application_and_action_classes(tmp_path: Path) -> None:
    broker = manual_broker(tmp_path)
    first = propose(broker)
    assert broker.decision_current(first)
    assert first.decision_source == "user_turn"
    assert not first.to_dict()["can_allow_turn"]
    assert "pid-start-time" not in str(first.to_dict())

    second = propose(broker, window_title="Second", actions=[{"type": "click", "target": "save"}])
    assert broker.decision_current(second)
    assert second.decision_source == "user_turn"
    assert second.request_id != first.request_id
    assert second.risk_assessment != first.risk_assessment
    assert broker.mode_state("chat").mode == "per_request"

    for change in (
        {"foreground": True},
        {"screenshot": True},
        {"application_id": "pid-reused-new-start"},
        {"run_id": "two"},
        {"session_id": "other"},
        {"actions": [*first.details["actions"], {"type": "hotkey"}]},
        {"operation": "observe", "actions": []},
        {"operation": "discover", "actions": []},
    ):
        rejected = propose(broker, **change)
        assert rejected.status == "denied"
        assert not broker.decision_current(rejected)


def test_once_does_not_create_a_grant(tmp_path: Path) -> None:
    broker = manual_broker(tmp_path, "once")
    assert propose(broker).decision_source == "user_once"
    assert propose(broker).status == "denied"


def test_no_turn_scope_for_untargeted_discovery_or_other_tools(tmp_path: Path) -> None:
    broker = manual_broker(tmp_path)
    discovery = propose(broker, operation="discover", actions=[])
    assert discovery.status == "cancelled"
    other = PendingMemoryApproval(
        request_id="memory",
        kind="memory_maintenance",
        session_id="chat",
        run_id="one",
        tool_call_id="call",
    )
    assert not manual_broker(tmp_path).request(other, timeout_seconds=1).approved
    assert other.status == "cancelled"


def test_turn_grants_never_merge_separate_batches(tmp_path: Path) -> None:
    broker = manual_broker(tmp_path, allow_count=2)
    click = {"type": "click", "target": "note"}
    text = {"type": "type_text", "text": "春天"}
    assert broker.decision_current(propose(broker, actions=[click]))
    assert broker.decision_current(propose(broker, actions=[text]))
    assert propose(broker, actions=[click, text]).status == "denied"


@pytest.mark.parametrize("close", ["finish_run", "cancel_run", "deny_session", "policy"])
def test_turn_invalidated_before_next_action(tmp_path: Path, close: str) -> None:
    broker = manual_broker(tmp_path)
    first = propose(broker)
    assert broker.decision_current(first)
    if close == "policy":
        broker.set_session_mode("chat", mode="session_auto", expected_version=0)
        broker.set_session_mode("chat", mode="per_request", expected_version=1)
    elif close == "deny_session":
        broker.deny_session("chat")
    else:
        getattr(broker, close)("chat", "one")
    assert not broker.decision_current(first)
    assert propose(broker).status == "denied"


def test_automatic_modes_review_whole_action_without_manual_grant() -> None:
    broker = ApprovalBroker()
    reviewed: list[dict[str, Any]] = []

    def review(request: Any, action: dict[str, Any], *_: object) -> ReviewAssessment:
        assert request.review_context == "trusted transcript"
        reviewed.append(action)
        return ReviewAssessment("allow", "low", "high", "ok")

    broker.automatic = AutomaticApprovals(policy=lambda: ("auto_review", 0), review=review)
    modes: tuple[SessionApprovalMode, ...] = ("session_auto", "auto_review", "full_access")
    for mode in modes:
        with broker.run_mode("chat", "one", mode):
            request = propose(broker, review_context="trusted transcript")
            assert broker.decision_current(request)
            assert not broker.turn_grant_current(request)
            assert request.review_context is None
            assert request.decision_source == ("request_auto" if mode == "session_auto" else mode)
        assert not broker.decision_current(request)
    assert len(reviewed) == 1
    assert reviewed[0]["details"]["actions"] == request.details["actions"]


def test_manual_fallback_cannot_create_a_turn_grant() -> None:
    broker = ApprovalBroker()
    broker.automatic = AutomaticApprovals(
        policy=lambda: ("auto_review", 0),
        review=lambda *_: ReviewAssessment("deny", "medium", "unknown", "manual"),
    )
    answers: list[bool] = []

    def decide(payload: dict[str, object]) -> None:
        if payload["status"] != "pending":
            return
        answers.append(bool(payload["can_allow_turn"]))
        request = broker.pending()[0]
        for lifetime in ("turn", "once"):
            answers.append(
                broker.decide(
                    request.request_id,
                    request.fully_approved_decision(),
                    session_id="chat",
                    run_id="one",
                    expected_kind=request.kind,
                    lifetime=lifetime,
                    expected_version=request.version,
                )
            )

    broker.add_listener(decide)
    with broker.run_mode("chat", "one", "auto_review"):
        first = propose(broker)
        assert first.review_fallback == "denied"
        assert first.decision_source == "user_once"
        assert broker.decision_current(first)
        assert answers == [False, False, True]
        unknown = propose(broker, surface="no_human_surface", review_context="private context")
        assert unknown.status == "cancelled" and unknown.review_assessment is None
        assert unknown.review_context is None

    broker.is_companionship = lambda _: True
    denied = propose(broker, surface="inner_world")
    assert denied.status == "denied"
    with pytest.raises(ValueError, match="stale"):
        broker.automatic.reauthorize(denied.request_id, "chat", expected_version=denied.version)


def test_stop_retires_pending_request_and_missing_surface_fails_closed() -> None:
    broker = ApprovalBroker()
    assert propose(broker, surface="im:qq").status == "cancelled"
    control = ToolInvocationControl()
    broker.add_listener(
        lambda row: control.cancel("stopped") if row["status"] == "pending" else None
    )
    with pytest.raises(ToolInvocationCancelled):
        propose(broker, control=control)
    assert not broker.pending()
