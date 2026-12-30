"""Owner-sensitive tools share the latest adopted input and its original route."""

from pathlib import Path

import pytest
from agent.approvals.models import APPROVAL_KINDS
from agent.approvals.reviewer import REVIEW_CONTEXT_ARG, ReviewContext
from agent.memory_maintenance.dispatch import INVOCATION_ARG
from agent.session_requests.user_input import UserInput
from agent.sessions.steering import applied_input_event, received_user_input
from agent.system_prompt import DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE, InteractionSurfaceId
from agent.tools import ToolRegistry
from agent.tools.builtin.conversation_access.companionship import ManageCompanionshipTool
from agent.tools.builtin.semantic_memory.tools import SemanticMemoryAuditTool

from .test_tool_calling_integration import EchoTool, _make_conversation, _ScriptedLLMClient


@pytest.mark.parametrize("kind", sorted(APPROVAL_KINDS))
def test_new_approval_tool_gets_host_identity_without_name_registration(
    tmp_path: Path, kind: str
) -> None:
    class NewTool(EchoTool):
        name = "new_action"
        tool_access = kind

    tool = NewTool()
    model = _ScriptedLLMClient()
    conversation = _make_conversation(
        tmp_path, fake_llm=model, registry=ToolRegistry([tool, EchoTool()])
    )
    driver = conversation.execution()
    driver.run.run_id = "run"
    driver.run.surface = DESKTOP_CHAT_SURFACE
    start = len(conversation.session.events)
    conversation.session.append(driver.inputs.user_event("执行", event_id="owner"))
    public = {"message": "ok"}
    _, query_review = driver.calls.capture_batch([{"name": "echo", "args": public}], start)
    assert query_review is None
    origin, evidence = driver.calls.capture_batch([{"name": tool.name, "args": public}], start)
    driver.run.surface = IM_QQ_SURFACE
    conversation.session.append(driver.inputs.user_event("插话", event_id="later"))
    bound = driver.calls.tool_args_with_invocation_context(
        tool.name,
        public,
        current_turn_start_idx=start,
        tool_call_id="call",
        origin=origin,
        review_context=evidence,
    )
    session = conversation.session.session_id
    if kind == "memory_maintenance":
        context = bound.pop(INVOCATION_ARG)
        assert (context.session_id, context.run_id, context.tool_call_id, context.surface) == (
            session,
            "run",
            "call",
            DESKTOP_CHAT_SURFACE,
        )
        assert context.user_source_ref == f"{session}#owner"
        review = context.review_context
    else:
        prefix = "__agent_friend_" if kind == "social_comment" else "__agent_friend_current_"
        assert bound.pop("__agent_friend_current_session_id") == session
        assert bound.pop(prefix + "run_id") == "run"
        assert bound.pop(prefix + "tool_call_id") == "call"
        assert bound.pop("__agent_friend_interaction_surface") == DESKTOP_CHAT_SURFACE
        review = bound.pop(REVIEW_CONTEXT_ARG)
    assert review is evidence and isinstance(review, ReviewContext) and review.model is model
    assert review.transcript[-1]["event_id"] == "owner"
    assert bound == {"message": "ok"}


def test_pending_input_and_later_adoption_cannot_reassign_batch(tmp_path: Path) -> None:
    conversation = _make_conversation(tmp_path, fake_llm=_ScriptedLLMClient())
    driver = conversation.execution()
    session = conversation.session
    start = len(session.events)
    driver.run.run_id = "run"
    driver.run.surface = DESKTOP_CHAT_SURFACE
    desktop = UserInput("desktop", "检查记忆", surface=DESKTOP_CHAT_SURFACE)
    session.append(received_user_input(desktop, "run"))
    session.append(applied_input_event("run", 0, ["desktop"]))
    qq = UserInput(
        "qq",
        "继续",
        source={"kind": "im", "platform": "qq", "binding_version": "v1"},
        surface=IM_QQ_SURFACE,
        interaction_destination_id="bound",
    )
    session.append(received_user_input(qq, "run"))
    before = driver.calls.capture_origin(start)
    session.append(applied_input_event("run", 1, ["qq"]))
    # A receipt and a route from different adoptions cannot be combined.
    assert driver.calls.capture_origin(start).owner_message_id is None
    driver.run.surface = IM_QQ_SURFACE
    driver.run.destination = "bound"
    after = driver.calls.capture_origin(start)
    assert (before.owner_message_id, before.surface, before.destination) == (
        "desktop",
        DESKTOP_CHAT_SURFACE,
        "",
    )
    assert (after.owner_message_id, after.surface, after.destination) == (
        "qq",
        IM_QQ_SURFACE,
        "bound",
    )
    driver.run.destination = "rebound"
    assert driver.calls.capture_origin(start).owner_message_id is None


@pytest.mark.parametrize("case", ["scheduled", "empty", "old_run", "unbound", "owner"])
def test_memory_and_companionship_never_search_past_latest_input(tmp_path: Path, case: str) -> None:
    audit = SemanticMemoryAuditTool(None)
    manage = ManageCompanionshipTool()
    conversation = _make_conversation(
        tmp_path,
        fake_llm=_ScriptedLLMClient(),
        registry=ToolRegistry([audit, manage]),
    )
    driver = conversation.execution()
    session = conversation.session
    start = len(session.events)
    driver.run.run_id = "run"
    driver.run.surface = DESKTOP_CHAT_SURFACE
    session.append(driver.inputs.user_event("检查记忆，恢复活动", event_id="previous"))
    if case == "scheduled":
        session.append(driver.inputs.user_event("继续", request_source={"kind": "scheduled_task"}))
    else:
        if case == "unbound":
            driver.run.surface = IM_QQ_SURFACE
            driver.run.destination = "target"
        latest = UserInput(
            "latest",
            " " if case == "empty" else "继续",
            surface=driver.run.surface,
            interaction_destination_id=driver.run.destination,
        )
        session.append(received_user_input(latest, "previous-run" if case == "old_run" else "run"))
        session.append(applied_input_event("run", 0, ["latest"]))

    audit_args = driver.calls.tool_args_with_invocation_context(
        audit.name, {"action": "start"}, current_turn_start_idx=start
    )
    manage_args = driver.calls.tool_args_with_invocation_context(
        manage.name, {"action": "resume_activity"}, current_turn_start_idx=start
    )
    expected = f"{session.session_id}#latest" if case == "owner" else None
    assert audit_args[INVOCATION_ARG].user_source_ref == expected
    assert manage_args["__agent_friend_user_initiated"] is (case == "owner")


@pytest.mark.parametrize("surface", [DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE])
def test_reminder_delivery_route_does_not_grant_owner_control(
    tmp_path: Path, surface: InteractionSurfaceId
) -> None:
    tool = ManageCompanionshipTool()
    conversation = _make_conversation(
        tmp_path, fake_llm=_ScriptedLLMClient(), registry=ToolRegistry([tool])
    )
    driver = conversation.execution()
    driver.run.run_id = "reminder"
    driver.run.surface = surface
    driver.run.destination = "bound" if surface == IM_QQ_SURFACE else None
    start = len(conversation.session.events)
    driver.inputs.append_system_trigger_event(
        source_kind="todo_reminder",
        system_prompt_addendum="提醒",
        output_visibility="user",
        presentation="conversation",
    )
    args = driver.calls.tool_args_with_invocation_context(
        tool.name, {"action": "resume_activity"}, current_turn_start_idx=start
    )
    assert args["__agent_friend_user_initiated"] is False
