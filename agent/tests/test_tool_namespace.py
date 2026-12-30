from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from typing import Any, ClassVar, cast

from agent.command_runtime import CommandRuntime, make_command_tools
from agent.filesystem import make_filesystem_tools
from agent.tools import Tool, ToolRegistry, ToolResult
from agent.tools.builtin.calculate import CalculateTool
from agent.tools.builtin.social_platforms import SocialReadTool, SocialSearchTool
from agent.tools.builtin.social_platforms.service import SocialPlatformService

from agent import ToolId


class _ExternalEchoTool:
    tool_access = "query"
    name: ClassVar[str] = "echo"
    description: ClassVar[str] = "echo"
    parameters_schema: ClassVar[dict[str, Any]] = {"type": "object"}

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(text=str(args))


class _PinnedEchoTool(_ExternalEchoTool):
    name: ClassVar[str] = "pinned_echo"
    result_context_retention: ClassVar[str] = "pinned"


class _InvalidRetentionTool(_ExternalEchoTool):
    name: ClassVar[str] = "invalid_retention"
    result_context_retention: ClassVar[str] = "typo"


class _StrictEchoTool:
    tool_access = "query"
    name: ClassVar[str] = "strict_echo"
    description: ClassVar[str] = "Echo one declared string."
    parameters_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"message": {"type": "string"}},
        "required": ["message"],
        "additionalProperties": False,
    }

    def __init__(self) -> None:
        self.invocations = 0

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        self.invocations += 1
        return ToolResult(text=str(args["message"]))


def test_builtin_namespace_is_derived_from_relative_capability_package() -> None:
    registry = ToolRegistry([CalculateTool()])

    assert registry.identity("calculate") == ToolId(
        namespace="calculate",
        name="calculate",
    )
    assert registry.all_identities() == [ToolId(namespace="calculate", name="calculate")]


def test_tools_in_one_capability_share_generated_namespace() -> None:
    unused_service = cast(SocialPlatformService, object())
    registry = ToolRegistry(
        cast(
            list[Tool],
            [SocialSearchTool(unused_service), SocialReadTool(unused_service)],
        )
    )

    assert registry.identity("social_search").namespace == "social_platforms"
    assert registry.identity("social_read").namespace == "social_platforms"
    assert registry.identity("social_read").qualified_name == "social_platforms/social_read"
    assert registry.render_capability_catalog() == (
        "<tool_capability_catalog>\n"
        "  <instruction>目录列出当前请求的可用工具；无 namespace 的工具直接列出。"
        "namespace 是工具相对于内置工具根目录的可信模块路径；"
        "调用时仍使用 callable_as。</instruction>\n"
        '  <namespace path="social_platforms">\n'
        '    <tool name="social_read" callable_as="social_read" />\n'
        '    <tool name="social_search" callable_as="social_search" />\n'
        "  </namespace>\n"
        "</tool_capability_catalog>"
    )


def test_catalog_filter_and_wire_names_remain_backward_compatible() -> None:
    registry = ToolRegistry([CalculateTool()])

    assert registry.render_capability_catalog(callable_names=set()) == ""
    assert registry.to_openai_tools()[0]["function"]["name"] == "calculate"
    assert registry.invoke("calculate", {"operation": "evaluate", "expression": "1+1"})


def test_injected_tool_outside_builtin_root_remains_callable_but_unscoped() -> None:
    registry = ToolRegistry([_ExternalEchoTool()])

    assert registry.identity("echo") == ToolId(namespace=None, name="echo")
    catalog = ET.fromstring(registry.render_capability_catalog())
    assert [tool.attrib["callable_as"] for tool in catalog.findall("tool")] == ["echo"]
    assert registry.invoke("echo", {"value": "ok"}).text == "{'value': 'ok'}"


def test_catalog_covers_public_file_and_command_tools_and_honors_filter() -> None:
    # Construct the real tool definitions without starting a command runtime.
    registry = ToolRegistry(
        [
            CalculateTool(),
            *make_filesystem_tools(),
            *make_command_tools(cast(CommandRuntime, object()), None),
            _ExternalEchoTool(),
        ]
    )
    wire_names = [spec["function"]["name"] for spec in registry.to_openai_tools()]
    assert {"exec_command", "host_process_start", "filesystem_read_text"} <= set(wire_names)
    catalog = ET.fromstring(registry.render_capability_catalog(callable_names=wire_names))
    assert sorted(tool.attrib["callable_as"] for tool in catalog.iter("tool")) == sorted(wire_names)

    selected = {"calculate", "exec_command", "filesystem_read_text", "echo"}
    catalog = ET.fromstring(registry.render_capability_catalog(callable_names=selected))
    assert {tool.attrib["callable_as"] for tool in catalog.iter("tool")} == selected
    assert registry.render_capability_catalog(callable_names=set()) == ""


def test_result_retention_defaults_to_recoverable_and_fails_safe() -> None:
    registry = ToolRegistry(
        cast(list[Tool], [_ExternalEchoTool(), _PinnedEchoTool(), _InvalidRetentionTool()])
    )

    assert registry.result_context_retention("echo") == "recoverable"
    assert registry.result_context_retention("pinned_echo") == "pinned"
    assert registry.result_context_retention("invalid_retention") == "pinned"
    assert registry.result_context_retention("not_registered") == "pinned"


def test_registry_enforces_public_schema_but_ignores_host_injected_context() -> None:
    tool = _StrictEchoTool()
    registry = ToolRegistry(cast(list[Tool], [tool]))

    accepted = registry.invoke(
        "strict_echo",
        {"message": "ok", "__agent_friend_current_session_id": "session-a"},
    )
    rejected = registry.invoke("strict_echo", {"message": 7, "extra": True})
    payload = json.loads(rejected.text)

    assert accepted.text == "ok"
    assert tool.invocations == 1
    assert rejected.is_error is True
    assert payload["error"] == "invalid_arguments"
    assert payload["field"] in {"$", "message"}
    assert payload["rule"] in {"additionalProperties", "type"}


def test_openai_compatible_projection_keeps_draft7_schema_and_omits_provider_strict() -> None:
    tool = _StrictEchoTool()
    function = ToolRegistry(cast(list[Tool], [tool])).to_openai_tools()[0]["function"]

    assert function == {
        "name": "strict_echo",
        "description": tool.description,
        "parameters": tool.parameters_schema,
    }
    assert "strict" not in function
