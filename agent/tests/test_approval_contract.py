"""Approval requests must retain the reviewed action and its original authority."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from agent.approvals import ApprovalBroker, ApprovalRequestStaleError, CatastrophicActionPolicy
from agent.approvals.automatic import AutomaticApprovals, action_fingerprint, action_payload
from agent.approvals.models import APPROVAL_KINDS
from agent.computer_use.approval import PendingComputerApproval
from agent.desktop_applications.models import PendingApplicationApproval
from agent.memory_maintenance.approval import PendingMemoryApproval
from agent.tools.builtin.social_platforms.bilibili_interactions.approval import (
    PendingSocialApproval,
)

from .test_automatic_approvals import allow, request
from .test_session_approval_broker import _broker, _command_request, _request


def _actions(target: str) -> dict[str, Any]:
    command = _command_request(argv=("editor", target))
    return {
        "filesystem": request(Path(target)),
        "command": command,
        "desktop_application": PendingApplicationApproval.create(
            session_id="sid-1",
            run_id="run-1",
            tool_call_id=command.tool_call_id,
            reason=command.reason,
            details=command.details,
        ),
        "computer_use": PendingComputerApproval(
            "computer", "computer_use", "sid-1", "run-1", "call", details={"application": target}
        ),
        "social_comment": PendingSocialApproval(
            "post", "social_comment", "sid-1", "run-1", "call", details={"text": target}
        ),
        "memory_maintenance": PendingMemoryApproval(
            "edit", "memory_maintenance", "sid-1", "run-1", "call", details={"id": target}
        ),
    }


@pytest.mark.parametrize("kind", sorted(APPROVAL_KINDS))
def test_risk_review_and_decision_bind_the_actual_target(kind: str) -> None:
    first, second = _actions("first")[kind], _actions("second")[kind]
    second.tool_call_id = first.tool_call_id
    policy = CatastrophicActionPolicy()
    assert policy.assess(first).fingerprint != policy.assess(second).fingerprint
    action = action_payload(first)
    assert action["kind"] == kind
    assert action_fingerprint(action) != action_fingerprint(action_payload(second))
    broker = ApprovalBroker(risk_policy=policy)
    with broker.run_mode(first.session_id, first.run_id, "session_auto"):
        assert broker.request(first, timeout_seconds=1).approved
        assert broker.decision_current(first)
        if kind == "filesystem":
            first.items = second.items
        else:
            first.details = second.details
        assert not broker.decision_current(first)


def test_unknown_kind_or_missing_review_target_never_enters_auto_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = ApprovalBroker()
    item = _command_request()
    item.kind = "unknown"
    with pytest.raises(ValueError, match="unsupported approval kind"):
        CatastrophicActionPolicy().assess(item)
    with broker.run_mode("sid-1", "run-1", "session_auto"):
        with pytest.raises(ValueError, match="unsupported approval kind"):
            broker.request(item, timeout_seconds=1)
        item.kind = "command"
        monkeypatch.setattr(item, "to_dict", lambda: {"kind": "command", "reason": "test"})
        with pytest.raises(ValueError, match="missing approval target"):
            broker.request(item, timeout_seconds=1)
    assert not broker.pending()
    assert not broker.decision_current(item)


def test_private_launch_target_must_still_match_after_approval() -> None:
    broker = ApprovalBroker()
    item = _command_request()
    with broker.run_mode("sid-1", "run-1", "session_auto"):
        assert broker.request(item, timeout_seconds=1).approved
        before = action_payload(item)
        item.details = replace(item.details, launch_argv=("another",))
        assert action_payload(item) == before
        assert not broker.decision_current(item)
        with pytest.raises(ApprovalRequestStaleError):
            broker.request(item, timeout_seconds=1)


def test_a_pending_card_cannot_authorize_a_replaced_action(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    item = _request()
    accepted: list[bool] = []

    def replace_target(snapshot: dict[str, object]) -> None:
        if snapshot["status"] == "pending":
            item.items = (replace(item.items[0], path=tmp_path / "other"),)
            accepted.append(broker.decide(item.request_id, item.fully_approved_decision()))
            broker.cancel_run(item.session_id, item.run_id)

    broker.add_listener(replace_target)
    assert not broker.request(item, timeout_seconds=1).approved
    assert accepted == [False]


def test_matching_mode_and_version_do_not_transfer_between_owners(tmp_path: Path) -> None:
    broker = _broker(tmp_path)
    broker.automatic = AutomaticApprovals(policy=lambda: ("auto_review", 1), review=allow)
    broker.set_session_mode("sid-1", mode="auto_review", expected_version=0)
    assert broker.trusted_route("sid-1", "run-1", "desktop_chat")
    for source in ("im:qq", "voice_call", "inner_world", ""):
        assert not broker.trusted_route("sid-1", "run-1", source)
    override = _request()
    with broker.run_mode("sid-1", "run-1", "auto_review"):
        assert broker.request(override, timeout_seconds=1).approved
        assert broker.decision_current(override)
    assert not broker.decision_current(override)
    with broker.run_mode("sid-1", "run-1", "auto_review"):
        assert not broker.decision_current(override)
    session = _request()
    assert broker.request(session, timeout_seconds=1).approved
    broker.is_companionship = lambda _: True
    assert broker.trusted_route("sid-1", "run-1", "inner_world")
    assert not broker.decision_current(session)
    global_request = _request()
    assert broker.request(global_request, timeout_seconds=1).approved
    assert broker.decision_current(global_request)
    broker.is_companionship = lambda _: False
    assert not broker.decision_current(global_request)


@pytest.mark.parametrize("end", ["cancel", "finish", "unbind"])
def test_original_qq_decision_expires_after_run_or_binding_ends(tmp_path: Path, end: str) -> None:
    broker = _broker(tmp_path)
    broker.set_session_mode("sid-1", mode="session_auto", expected_version=0)
    bound = True
    broker.register_surface_run("sid-1", "run-1", "im:qq", binding_current=lambda: bound)
    item = _request()
    assert broker.request(item, timeout_seconds=1, surface="im:qq").approved
    broker.unregister_surface_run("sid-1", "run-1", cancel_pending=False)
    assert broker.decision_current(item)
    broker.register_surface_run("sid-1", "run-1", "im:qq")
    if end == "cancel":
        broker.cancel_run("sid-1", "run-1")
    elif end == "finish":
        broker.finish_run("sid-1", "run-1")
    else:
        bound = False
    assert not broker.decision_current(item)
