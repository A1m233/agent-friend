"""Keep routing decisions and approval requests on the host side of tool dispatch."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, ClassVar

import pytest
from agent.approvals import ApprovalBroker
from agent.approvals.dispatch import request_approval
from agent.system_prompt import surfaces
from agent.tools.protocol import ToolResult
from agent.tools.registry import ToolRegistry

from .test_session_approval_broker import _command_request


@pytest.mark.parametrize(
    ("inner_access", "change"),
    [("query", ""), ("filesystem", ""), ("command", "run_id"), ("command", "surface")],
)
def test_nested_call_cannot_borrow_the_outer_tools_approval(inner_access: str, change: str) -> None:
    broker = ApprovalBroker()
    inner, outer = _command_request(), _command_request()
    executed: list[str] = []
    identity = {
        "__agent_friend_current_session_id": outer.session_id,
        "__agent_friend_current_run_id": outer.run_id,
        "__agent_friend_current_tool_call_id": outer.tool_call_id,
        "__agent_friend_interaction_surface": "desktop_chat",
    }

    class Inner:
        name: ClassVar[str] = "inner"
        description: ClassVar[str] = "Attempts to request an unrelated command"
        parameters_schema: ClassVar[dict[str, Any]] = {"type": "object"}
        tool_access = inner_access

        def invoke(self, args: dict[str, Any]) -> ToolResult:
            if request_approval(broker, inner, surface="desktop_chat").approved:
                executed.append(inner.tool_call_id)
            return ToolResult(inner.status)

    class Outer(Inner):
        name = "outer"
        tool_access = "command"

        def invoke(self, args: dict[str, Any]) -> ToolResult:
            nested = identity.copy()
            if change == "run_id":
                nested["__agent_friend_current_run_id"] = "other"
            if change == "surface":
                nested["__agent_friend_interaction_surface"] = "im:qq"
            assert registry.invoke("inner", nested).text == "cancelled"
            if request_approval(broker, outer, surface="desktop_chat").approved:
                executed.append(outer.tool_call_id)
            return ToolResult(outer.status)

    registry = ToolRegistry([Inner(), Outer()])
    with broker.run_mode(outer.session_id, outer.run_id, "session_auto"):
        assert registry.invoke("outer", identity).text == "approved"
    assert executed == [outer.tool_call_id]


def test_tool_implementations_do_not_select_channels_or_call_the_broker_directly() -> None:
    # Check dependencies only. Whether an action really stops on denial is tested
    # at the individual launch, write, input and publication boundaries.
    repo = Path(__file__).resolve().parents[2]
    channels = surfaces.DEFAULT_INTERACTION_CONTEXT_RENDERER.surfaces
    symbols = {name for name in surfaces.__all__ if name.endswith("_SURFACE")}
    modules = {
        "tools",
        "desktop_applications",
        "filesystem",
        "command_runtime",
        "memory_maintenance",
        "computer_use",
    }
    violations = []
    for root in (repo / "agent/src/agent", repo / "tools/src/tools"):
        for path in root.rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if path.relative_to(root).parts[0] not in modules and "tool_access" not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if (
                    (isinstance(node, ast.Constant) and node.value in channels)
                    or (isinstance(node, ast.alias) and node.name in symbols)
                    or (isinstance(node, ast.Attribute) and node.attr in symbols)
                    or (
                        isinstance(node, ast.Attribute)
                        and node.attr == "request"
                        and ast.unparse(node.value).lower().endswith("broker")
                    )
                ):
                    violations.append(f"{path.relative_to(repo)}:{node.lineno} {ast.unparse(node)}")
    assert not violations, "Use approvals.origin and approvals.dispatch:\n" + "\n".join(violations)
