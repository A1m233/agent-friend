"""The installed registry is the inventory, including optional tools and subsets."""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import Mock, patch

import pytest
from agent.approvals import ApprovalBroker
from agent.approvals.models import APPROVAL_KINDS
from agent.personas.editor import ProposePersonaTool
from agent.tools.access import ToolAccess
from agent.tools.factory import make_default_registry
from agent.tools.protocol import ToolResult
from agent.tools.registry import ToolRegistry


class MixedTool:
    name: ClassVar[str] = "example"
    description: ClassVar[str] = "Example"
    parameters_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"action": {"type": "string", "enum": ["read", "change"]}},
        "required": ["action"],
        "additionalProperties": False,
    }

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        raise AssertionError("invalid or undeclared tool ran")


def test_registration_requires_a_known_policy_and_exhaustive_mixed_operations() -> None:
    with pytest.raises(ValueError, match="example: missing tool_access"):
        ToolRegistry([MixedTool()])
    for declaration in (
        "unknown",
        {"read": "query"},
        {"read": "query", "change": "unknown"},
        {"read": "query", "change": "owner", "extra": "service"},
    ):
        tool: Any = MixedTool()
        tool.tool_access = declaration
        with pytest.raises(ValueError, match=r"example.*tool_access"):
            ToolRegistry([tool])


def test_mixed_policy_is_frozen_and_schema_errors_precede_dispatch() -> None:
    class Example(MixedTool):
        tool_access: ClassVar[dict[str, str]] = {"read": "query", "change": "owner"}

    tool = Example()
    registry = ToolRegistry([tool])
    tool.tool_access["change"] = "query"
    assert registry.access_for(tool.name, {"action": "change"}).requires_owner
    assert registry.invoke(tool.name, {"action": "missing"}).is_error
    assert registry.invoke(tool.name, {}).is_error


@pytest.mark.parametrize("kind", sorted(APPROVAL_KINDS))
def test_approval_tool_without_host_context_cannot_enter_its_implementation(kind: str) -> None:
    class ProtectedTool(MixedTool):
        tool_access = kind

    tool = ProtectedTool()
    result = ToolRegistry([tool]).invoke(tool.name, {"action": "change"})
    assert result.is_error and result.meta["executed"] is False


def test_actual_tool_families_and_optional_registration(tmp_path: Path) -> None:
    minimal = make_default_registry(
        stderr_warn=False, social_platform_service=Mock(bilibili_interactions=None)
    )
    with patch("agent.computer_use.vendor.driver_available", return_value=True):
        full = make_default_registry(
            session_store=Mock(),
            memory_search=Mock(),
            memory_maintenance=Mock(),
            todo_service=Mock(),
            scheduled_task_service=Mock(),
            scheduled_task_model_id="test",
            session_catalog=Mock(),
            tavily_api_key="fixture",
            social_platform_service=Mock(),
            skill_service=Mock(),
            approval_broker=ApprovalBroker(),
            filesystem_policy=Mock(),
            command_runtime=Mock(),
            workspace_manager=Mock(workspaces_root=tmp_path),
            workspace_recovery=Mock(),
            tool_execution_evidence_store=Mock(),
            attachment_store=Mock(),
            stderr_warn=False,
        )
    assert "launch_desktop_application" not in minimal
    assert "bilibili_reply" not in minimal
    assert "calculate" in minimal
    tools = [*full.all_tools(), ProposePersonaTool(Mock())]
    registry = ToolRegistry(tools)
    kinds = set()
    for tool in tools:
        assert registry.get(tool.name) is tool
        policy = getattr(tool, "tool_access", None)
        schema = tool.parameters_schema
        if isinstance(policy, dict):
            key = next(k for k in ("action", "operation") if k in schema["required"])
            args = [{key: value} for value in schema["properties"][key]["enum"]]
        else:
            args = [{}]
        for fields in args:
            access = registry.access_for(tool.name, fields)
            if access.approval_kind:
                kinds.add(access.approval_kind)
    assert kinds == APPROVAL_KINDS
    assert all("tool_access" not in str(spec) for spec in registry.to_openai_tools())
    assert registry.access_for("calculate", {}) == ToolAccess.QUERY
    assert registry.access_for("propose_persona", {}) == ToolAccess.SERVICE
    assert registry.access_for("request_social_auth", {}) == ToolAccess.INTERACTION
    assert (
        registry.access_for("launch_desktop_application", {}).approval_kind == "desktop_application"
    )
    assert registry.access_for("manage_companionship", {"action": "status"}) == ToolAccess.QUERY
    assert registry.access_for("manage_companionship", {"action": "resume_activity"}).requires_owner
    assert registry.access_for("semantic_memory_changes", {"action": "list"}) == ToolAccess.QUERY
    apply = registry.access_for("semantic_memory_changes", {"action": "apply"})
    assert apply.requires_owner and apply.approval_kind == "memory_maintenance"
