"""Tool contract, target freshness and partial effects without touching a real desktop."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from agent.approvals import ApprovalBroker
from agent.attachments import AttachmentStore
from agent.command_runtime.tools import (
    COMMAND_RUN_CONTEXT_ARG,
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_SURFACE_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
)
from agent.computer_use import runtime
from agent.computer_use.transport import DriverError, DriverRefusal
from agent.computer_use.windows import Element, Frame, Window
from agent.tool_runtime.context import ToolRunContext
from agent.tool_runtime.control import TOOL_INVOCATION_CONTROL_ARG, ToolInvocationControl
from agent.tools.builtin.computer_use.tool import ComputerActTool, ComputerObserveTool
from agent.tools.protocol import IMAGE_INPUT_SUPPORTED_ARG, ToolResult
from agent.tools.registry import ToolRegistry
from PIL import Image

EDITOR = Window(19, 65, "Note", "Editor.exe", started=101)
FIELD = Element("native-edit", "Edit", "Note", "before", "name")
BUTTON = Element("native-click", "Button", "Save", "", "save")
WRITE = {"type": "type_text", "element_id": "e1", "text": "窗外"}
CLICK = {"type": "click", "element_id": "e2"}


def _png(color: str = "red") -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (90, 55), color).save(output, "PNG")
    return output.getvalue()


class Desktop:
    def __init__(self, root: Path, patch: pytest.MonkeyPatch) -> None:
        self.broker = ApprovalBroker()
        self.context = ToolRunContext.create("test")
        self.inputs: list[dict[str, Any]] = []
        self.allowed: frozenset[str] = frozenset()
        self.refuse_at: int | None = None
        self.approvals: list[dict[str, Any]] = []
        self.frame = Frame(EDITOR, (FIELD, BUTTON), 1)
        self.requests = 0
        self.screens = 0
        self.before_input: Callable[[], None] = lambda: None
        self.after_input: Callable[[], None] = lambda: None
        self.control = ToolInvocationControl()
        self.png = _png()
        self.images = True
        self.fail_read = False
        self.activations = 0
        self.broker.add_listener(self.approvals.append)
        self.host = runtime.ComputerRuntime(
            self.broker, AttachmentStore(root / "attachments"), lambda: root / "driver"
        )
        self.registry = ToolRegistry([ComputerObserveTool(self.host), ComputerActTool(self.host)])
        patch.setattr(runtime, "list_windows", lambda: [EDITOR, replace(EDITOR, window_id=99)])
        patch.setattr(runtime, "CuaTransport", self.connect)
        patch.setattr(runtime, "WindowsDriver", lambda client: client)

    def connect(
        self, path: Path, *, before_input: Callable[[], None], **options: Any
    ) -> AbstractContextManager[Desktop]:
        from contextlib import nullcontext

        assert (options["pid"], options["window_id"]) == (19, 65)
        self.allowed = options["actions"]
        self.before_input = before_input
        return nullcontext(self)

    def activate(self, window: Window) -> None:
        assert window == EDITOR
        self.activations += 1

    def observe(self, window: Window, *, screenshot: bool) -> Frame:
        if self.fail_read:
            raise DriverError("driver_disconnected")
        self.screens += int(screenshot)
        self.frame = replace(
            self.frame,
            revision=self.frame.revision + 1,
            elements=tuple(
                replace(row, token=f"token-{self.frame.revision}-{i}")
                for i, row in enumerate(self.frame.elements)
            ),
        )
        return (
            replace(self.frame, image=self.png, width=90, height=55) if screenshot else self.frame
        )

    def act(self, frame: Frame, action: dict[str, Any], *, foreground: bool) -> str:
        if "element_token" in action:
            assert action["element_token"] in {e.token for e in self.frame.elements}
        self.before_input()
        if self.refuse_at == len(self.inputs):
            raise DriverRefusal("target_occluded")
        self.inputs.append(action)
        self.after_input()
        return "unverifiable"

    def call(self, **kwargs: Any) -> ToolResult:
        self.requests += 1
        name = "computer_act" if "actions" in kwargs else "computer_observe"
        self.control = ToolInvocationControl()
        args = {
            COMMAND_SESSION_ID_ARG: "session",
            COMMAND_RUN_ID_ARG: self.context.run_id,
            COMMAND_TOOL_CALL_ID_ARG: f"tool-{self.requests}",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: self.context,
            IMAGE_INPUT_SUPPORTED_ARG: self.images,
            TOOL_INVOCATION_CONTROL_ARG: self.control,
            "reason": "编辑测试窗口",
            **kwargs,
        }
        with self.broker.run_mode("session", self.context.run_id, "session_auto"):
            return self.registry.invoke(name, args)

    def discover(self) -> str:
        windows = json.loads(self.call().text)["windows"]
        assert windows[0]["window_ref"] != windows[1]["window_ref"]
        return str(windows[0]["window_ref"])

    def start(self, *, image: bool = False) -> str:
        response = self.call(window_ref=self.discover(), screenshot=image)
        assert not response.is_error and bool(response.images) is image
        assert "native-" not in response.text and "token-" not in response.text
        return str(json.loads(response.text)["observation_id"])


@pytest.fixture
def desktop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Desktop:
    return Desktop(tmp_path, monkeypatch)


def test_batch_rebinds_controls_and_consumes_current_observation(desktop: Desktop) -> None:
    obs = desktop.start()
    response = desktop.call(observation_id=obs, actions=[WRITE, CLICK])
    body = json.loads(response.text)
    assert not response.is_error
    assert [action["type"] for action in desktop.inputs] == ["type_text", "click"]
    assert body["sent_count"] == 2 and body["effects"] == ["unverifiable"] * 2
    assert body["observation_id"] != obs and not desktop.screens
    assert desktop.call(observation_id=obs, actions=[CLICK]).is_error
    assert len(desktop.inputs) == 2
    assert not desktop.call(observation_id=body["observation_id"], actions=[CLICK]).is_error


@pytest.mark.parametrize(
    "invalid",
    [
        [],
        [CLICK, {"type": "click", "window_ref": "a", "element_id": "e2"}],
        [WRITE, {"type": "type_text", "text": "hi", "x": 1}],
        [CLICK, {"type": "press_key", "key": "not_a_real_key"}],
        [WRITE, {"type": "click", "x": 20, "y": 55}],
        [CLICK, {"type": "click", "element_id": "e8"}],
        [CLICK, {"type": "scroll", "direction": "up", "x": 1, "y": 2, "amount": 1}],
    ],
)
def test_entire_batch_is_validated_before_approval(desktop: Desktop, invalid: list[Any]) -> None:
    obs = desktop.start(image=True)
    desktop.approvals.clear()
    assert desktop.call(observation_id=obs, actions=invalid).is_error
    assert not desktop.approvals and not desktop.inputs


def test_context_capability_and_lifetime(desktop: Desktop) -> None:
    desktop.images = False
    ref = desktop.discover()
    assert desktop.call(window_ref=ref, screenshot=True).is_error
    assert desktop.screens == 0
    old = desktop.start()
    desktop.context.close_commands()
    assert desktop.call(observation_id=old, actions=[CLICK]).is_error
    assert desktop.call(window_ref=ref).is_error
    assert not desktop.inputs


def test_visual_recheck_and_post_action_attachment(desktop: Desktop) -> None:
    obs = desktop.start(image=True)
    point = {"type": "click", "x": 7, "y": 8}
    desktop.png = _png("blue")
    assert (
        json.loads(desktop.call(observation_id=obs, actions=[point]).text)["code"] == "stale_pixels"
    )
    assert not desktop.inputs
    response = desktop.call(observation_id=desktop.start(image=True), actions=[point])
    assert not response.is_error and len(response.images) == 1
    assert json.loads(response.text)["width"] == 90
    assert desktop.inputs == [point]


@pytest.mark.parametrize("reason", ["disconnect", "cancel", "dialog", "moved", "read_failed"])
def test_stop_or_change_never_replays_prefix(desktop: Desktop, reason: str) -> None:
    obs = desktop.start()

    def change() -> None:
        if reason == "disconnect":
            raise DriverError("driver_timeout")
        if reason == "cancel":
            desktop.control.cancel("run_cancelled")
        elif reason == "dialog":
            desktop.frame = replace(desktop.frame, owned_windows=(100,))
        elif reason == "moved":
            desktop.frame = replace(
                desktop.frame, elements=(FIELD, replace(BUTTON, label="Delete"))
            )
        elif reason == "read_failed":
            desktop.fail_read = True

    desktop.after_input = change
    response = desktop.call(observation_id=obs, actions=[WRITE, CLICK])
    body = json.loads(response.text)
    assert response.is_error and not response.images and body["status"] == "interrupted"
    assert body["sent_count"] == int(reason != "disconnect")
    assert body["unknown_index"] == (1 if reason == "disconnect" else None)
    assert body["unattempted_count"] == 1 and response.meta["executed"] == "unknown"
    assert desktop.call(observation_id=obs, actions=[WRITE]).is_error
    assert len(desktop.inputs) == 1


@pytest.mark.parametrize("prefix", [0, 1])
def test_explicit_refusal_clears_only_current_pending_input(desktop: Desktop, prefix: int) -> None:
    obs = desktop.start()
    desktop.refuse_at = prefix
    reply = desktop.call(observation_id=obs, actions=[CLICK, CLICK, WRITE], foreground=True)
    body = json.loads(reply.text)
    assert reply.is_error and body["code"] == "target_occluded"
    assert body["status"] == ("interrupted" if prefix else "failed")
    assert reply.meta["executed"] == ("unknown" if prefix else False)
    assert body["unknown_index"] is None and body["unattempted_count"] == 3 - prefix
    assert body["sent_count"] == prefix and body["effects"] == ["unverifiable"] * prefix
    assert "本次动作未执行" in body["message"]
    assert desktop.call(observation_id=obs, actions=[CLICK]).is_error
    assert len(desktop.inputs) == prefix


def test_hotkey_only_grants_press_key_to_driver(desktop: Desktop) -> None:
    obs = desktop.start()
    action = {"type": "hotkey", "keys": ["ctrl", "s"]}
    reply = desktop.call(observation_id=obs, actions=[action])
    assert not reply.is_error and desktop.inputs == [action]
    assert desktop.allowed == {"press_key"}


def test_qq_unbound_between_inputs_stops_remaining_actions(desktop: Desktop) -> None:
    obs = desktop.start()
    bound = True
    desktop.broker.register_surface_run(
        "session", desktop.context.run_id, "im:qq", binding_current=lambda: bound
    )

    def unbind() -> None:
        nonlocal bound
        bound = False

    desktop.after_input = unbind
    response = desktop.call(
        observation_id=obs, actions=[WRITE, CLICK], **{COMMAND_SURFACE_ARG: "im:qq"}
    )
    body = json.loads(response.text)
    assert response.is_error and body["status"] == "interrupted"
    assert body["sent_count"] == 1 and body["unattempted_count"] == 1
    assert len(desktop.inputs) == 1


def test_failed_final_read_does_not_erase_sent_count(desktop: Desktop) -> None:
    obs = desktop.start()
    desktop.after_input = lambda: setattr(desktop, "fail_read", True)
    body = json.loads(desktop.call(observation_id=obs, actions=[CLICK]).text)
    assert body["status"] == "interrupted"
    assert body["sent_count"] == 1 and body["unattempted_count"] == 0


def test_foreground_exclusion_and_cleanup(desktop: Desktop) -> None:
    obs = desktop.start()
    with runtime._FOREGROUND:
        busy = desktop.call(observation_id=obs, actions=[CLICK], foreground=True)
        assert busy.meta["error_kind"] == "foreground_busy"
    assert not desktop.inputs
    assert not desktop.call(observation_id=obs, actions=[CLICK], foreground=True).is_error
    assert desktop.activations == 1
    assert not runtime._FOREGROUND.locked()


def test_computer_tools_follow_host_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.computer_use import vendor
    from agent.sessions.tool_execution_evidence import ToolExecutionEvidenceStore
    from agent.tools.factory import make_default_registry

    def registered() -> list[str]:
        registry = make_default_registry(
            approval_broker=ApprovalBroker(),
            tool_execution_evidence_store=ToolExecutionEvidenceStore(tmp_path / "evidence"),
            stderr_warn=False,
        )
        return [
            tool.name
            for tool in registry.all_tools()
            if registry.identity(tool.name).namespace == "computer_use"
        ]

    monkeypatch.setattr(vendor, "driver_available", lambda: False)
    assert registered() == []
    monkeypatch.setattr(vendor, "driver_available", lambda: True)
    assert registered() == ["computer_observe", "computer_act"]


def test_control_is_rechecked_after_activation_and_before_sending(
    desktop: Desktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    obs = desktop.start()

    def redirect(window: Window) -> None:
        desktop.frame = replace(desktop.frame, window=replace(window, title="Other"))

    monkeypatch.setattr(desktop, "activate", redirect)
    reply = desktop.call(observation_id=obs, actions=[CLICK], foreground=True)
    assert reply.meta["error_kind"] == "target_changed" and not desktop.inputs
    assert not runtime._FOREGROUND.locked()
