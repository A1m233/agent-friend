import json
from typing import Any
from unittest.mock import Mock

import pytest
from agent.product_info import ProductInfoService
from agent.tools import ToolRegistry
from agent.tools.builtin.product_info.update import ManageAppUpdateTool
from llm_providers.responses.request import prepare_request
from llm_providers.spec import ProviderSpec, ResponsesRoute

HUMAN = {"__agent_friend_user_initiated": True}


def test_update_provider_definitions_hide_authority_and_location() -> None:
    tool = ManageAppUpdateTool(Mock(spec=ProductInfoService))
    registry = ToolRegistry([tool])
    assert tool.execution_kind == "serial"
    assert registry.identity(tool.name).namespace == "product_info/update"
    tools = registry.to_openai_tools()
    spec = ProviderSpec(
        "openai/fixture",
        "fixture",
        context_window=128000,
        responses=ResponsesRoute("fixture", "https://unused.invalid"),
    )
    wire = prepare_request(spec, [], tools, {})["tools"][0]
    for definition in (wire, tools[0]["function"]):
        assert definition["name"] == "manage_app_update"
        assert "get_product_info" in definition["description"]
        assert "受理不等于完成" in definition["description"]
        assert "__agent_friend_" not in json.dumps(definition)
        params = definition["parameters"]
        assert params["additionalProperties"] is False
        assert params["required"] == ["action"]
        assert set(params["properties"]) == {"action", "enabled"}
        assert params["properties"]["enabled"]["type"] == "boolean"
        assert params["properties"]["action"]["enum"] == [
            "status",
            "check",
            "install",
            "cancel",
            "resume",
            "set_auto_update",
            "set_notify",
        ]


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"action": "downgrade"},
        {"action": "install", "path": "installer.exe"},
        {"action": "install", "url": "https://example.invalid"},
        {"action": "install", "targetVersion": "1.0.0"},
        {"action": "install", "enabled": True},
        {"action": "cancel", "requestId": "0" * 32},
        {"action": "resume", "targetVersion": "0.4.8"},
        {"action": "resume", "enabled": False},
        {"action": "cancel", "enabled": True},
        {"action": "status", "enabled": False},
        {"action": "check", "enabled": None},
        {"action": "set_auto_update"},
        {"action": "set_auto_update", "enabled": 1},
        {"action": "set_notify"},
        {"action": "set_notify", "enabled": "false"},
    ],
)
def test_reject_invalid_update_before_dispatch(invalid: dict[str, Any]) -> None:
    tool = ManageAppUpdateTool(Mock(spec=ProductInfoService))
    handler = Mock()
    tool.handler = handler
    result = ToolRegistry([tool]).invoke(tool.name, {**HUMAN, **invalid})
    assert result.is_error
    assert json.loads(result.text)["error"] == "invalid_arguments"
    handler.assert_not_called()


@pytest.mark.parametrize(
    "action,enabled",
    [
        ("status", None),
        ("check", None),
        ("install", None),
        ("cancel", None),
        ("resume", None),
        ("set_auto_update", True),
        ("set_auto_update", False),
        ("set_notify", True),
        ("set_notify", False),
    ],
)
def test_only_explicit_check_resolves_host_target(action: str, enabled: bool | None) -> None:
    service = Mock(spec=ProductInfoService)
    service.available_changes.return_value = {
        "status": "partial",
        "reasons": ["missing_release_body"],
    }
    tool = ManageAppUpdateTool(service)
    state = {
        "status": "accepted" if action in ("install", "resume") else "ok",
        "snapshot": {"targetVersion": "0.4.8", "notes": "仅单版"},
    }
    dispatch = Mock(return_value=state)
    tool.handler = dispatch
    registry = ToolRegistry([tool])
    args: dict[str, Any] = {**HUMAN, "action": action}
    if enabled is not None:
        args["enabled"] = enabled
    result = registry.invoke(tool.name, args)
    assert not result.is_error
    dispatch.assert_called_once_with(args)
    if action == "check":
        service.available_changes.assert_called_once_with("0.4.8")
        assert json.loads(result.text) == {
            **state,
            "changelog": service.available_changes.return_value,
        }
    else:
        service.available_changes.assert_not_called()
        assert json.loads(result.text) == state


@pytest.mark.parametrize("action", ["cancel", "resume"])
def test_update_controls_never_borrow_authority_from_a_pending_request(action: str) -> None:
    tool = ManageAppUpdateTool(Mock(spec=ProductInfoService))
    dispatch = Mock()
    tool.handler = dispatch
    result = ToolRegistry([tool]).invoke(tool.name, {"action": action})
    assert result.is_error and result.meta["executed"] is False
    assert json.loads(result.text)["error"] == "app_update_not_authorized"
    dispatch.assert_not_called()


def test_unavailable_and_denied_updates_do_not_escalate_or_leak_host_errors() -> None:
    service = Mock(spec=ProductInfoService)
    tool = ManageAppUpdateTool(service)
    registry = ToolRegistry([tool])
    args = {"action": "install"}
    unavailable = registry.invoke(tool.name, args)
    assert unavailable.is_error
    assert json.loads(unavailable.text)["error"] == "app_update_unavailable"

    dispatch = Mock(side_effect=[ValueError("app_update_result_unknown"), ValueError("secret")])
    tool.handler = dispatch
    denied = registry.invoke(tool.name, args)
    assert denied.is_error
    assert denied.meta["executed"] is False
    assert json.loads(denied.text)["error"] == "app_update_not_authorized"
    dispatch.assert_not_called()
    unknown = registry.invoke(tool.name, {**HUMAN, **args})
    assert unknown.is_error
    assert unknown.meta["executed"] == "unknown"
    assert "status" in json.loads(unknown.text)["message"]
    failed = registry.invoke(tool.name, {**HUMAN, "action": "status"})
    assert failed.is_error
    assert json.loads(failed.text)["error"] == "app_update_failed"
    assert "secret" not in failed.text
    tool.handler = Mock(return_value={"status": "ok", "snapshot": {"targetVersion": None}})
    check = registry.invoke(tool.name, {**HUMAN, "action": "check"})
    assert not check.is_error and "changelog" not in json.loads(check.text)
    service.available_changes.assert_not_called()
