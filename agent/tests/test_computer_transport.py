"""Exercise the synchronous stdio boundary without touching the user's desktop."""

from __future__ import annotations

import io
import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml
from agent.computer_use import transport
from agent.computer_use.transport import (
    CuaTransport,
    DriverError,
    DriverRefusal,
    DriverReply,
    check_driver,
)
from agent.computer_use.vendor import DRIVER_VERSION

_EXE = Path("cua-driver.exe").absolute()
_WINDOW: dict[str, Any] = {"pid": 12, "window_id": 34}
_HELLO = {
    "protocolVersion": "2025-06-18",
    "serverInfo": {"name": "cua-driver", "version": DRIVER_VERSION},
}


def _response(i: int, **result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": i, "result": result}


class _Process:
    def __init__(self) -> None:
        self.stdin = io.BytesIO()
        self.stderr = io.BytesIO(b"private text")
        self.stdout = io.BytesIO()
        self.closed = False
        self.aborted = threading.Event()
        self.frames(_response(1, **_HELLO))

    def frames(self, *frames: dict[str, Any]) -> None:
        self.stdout = io.BytesIO(b"".join(json.dumps(f).encode() + b"\n" for f in frames))

    def start(self, command: list[str], cwd: str, env: dict[str, str]) -> _Process:
        self.command = command
        self.root = Path(cwd)
        self.env = env
        manifest = Path(env["CUA_DRIVER_CAPABILITY_MANIFEST_FILE"])
        self.manifest = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        return self

    def wait_for_owned_exit(self, timeout: float) -> bool:
        return True

    def stop_and_wait(self, timeout: float) -> bool:
        self.aborted.set()
        return True

    def close(self) -> None:
        self.stdout.close()
        self.stderr.close()
        self.closed = True

    def messages(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.stdin.getvalue().splitlines()]


@pytest.fixture
def driver(monkeypatch: pytest.MonkeyPatch) -> _Process:
    process = _Process()
    monkeypatch.setattr(transport, "OwnedWindowsProcess", process.start)
    return process


def test_bounded_handshake_and_ordered_calls(
    driver: _Process, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("API_KEY", "private")
    monkeypatch.setenv("CUA_DRIVER_DANGEROUSLY_BYPASS_APPROVALS", "1")
    driver.frames(
        _response(1, **_HELLO),
        {"jsonrpc": "2.0", "method": "notifications/message", "params": {}},
        _response(
            2,
            structuredContent={**_WINDOW, "elements": []},
            content=[{"type": "image", "mimeType": "image/png", "data": "aW1hZ2U="}],
        ),
        _response(3, content=[{"type": "text", "text": "ok"}]),
        _response(4, structuredContent={"effect": "unverifiable"}, content=[]),
    )
    with CuaTransport(_EXE, **_WINDOW, actions=frozenset({"click", "type_text"})) as client:
        assert driver.command == [str(_EXE), "mcp", "--direct", "--no-overlay", "--legacy-mcp"]
        assert driver.env["CUA_DRIVER_PERMISSION_MODE"] == "bounded"
        assert driver.env["CUA_DRIVER_CAPABILITY_MANIFEST_APPROVED"] == "1"
        assert driver.env["USERPROFILE"] == str(driver.root)
        assert "API_KEY" not in driver.env
        assert "CUA_DRIVER_DANGEROUSLY_BYPASS_APPROVALS" not in driver.env
        assert driver.manifest["resources"]["desktop"] == {"windows": [_WINDOW], "display": False}
        assert driver.manifest["allow"]["tools"] == ["click", "get_window_state", "type_text"]
        assert client.call("get_window_state", {"include_screenshot": True}) == DriverReply(
            {**_WINDOW, "elements": []}, b"image", "image/png"
        )
        assert client.call("type_text", {"text": "春天"}) == DriverReply({})
        assert client.call("click", _WINDOW).data["effect"] == "unverifiable"
        init, notice, *calls = driver.messages()
        assert init["method"] == "initialize" and init["id"] == 1
        assert notice["method"] == "notifications/initialized" and "id" not in notice
        assert [call["id"] for call in calls] == [2, 3, 4]
        assert [call["params"]["arguments"] for call in calls] == [
            {**_WINDOW, "include_screenshot": True},
            {**_WINDOW, "text": "春天"},
            _WINDOW,
        ]
    assert driver.closed and not driver.root.exists()
    with pytest.raises(DriverError, match="driver_disconnected"):
        client.call("click", _WINDOW)


def test_scope_cannot_be_broadened(driver: _Process) -> None:
    with pytest.raises(DriverError, match="driver_scope"):
        CuaTransport(_EXE, **_WINDOW, actions=frozenset({"run_script"}))
    with CuaTransport(_EXE, **_WINDOW) as client:
        assert driver.manifest["allow"]["tools"] == ["get_window_state"]
        with pytest.raises(DriverError, match="driver_scope"):
            client.call("click", {})
        for args in (
            {"window_id": 99},
            {"pid": 25},
            {"target": {"kind": "desktop"}},
            {"session": "other"},
            {"scope": "desktop"},
            {"screenshot_out_file": "file.png"},
        ):
            with pytest.raises(DriverError, match="driver_scope"):
                client.call("get_window_state", args)
        assert len(driver.messages()) == 2


def test_cancelled_before_input_is_not_written(driver: _Process) -> None:
    driver.frames(_response(1, **_HELLO), _response(2, content=[], structuredContent=_WINDOW))

    def stopped() -> None:
        raise InterruptedError("cancelled")

    with CuaTransport(
        _EXE, **_WINDOW, actions=frozenset({"click"}), before_input=stopped
    ) as client:
        assert client.call("get_window_state", {}).data == _WINDOW
        with pytest.raises(InterruptedError, match="cancelled"):
            client.call("click", {})
        assert len(driver.messages()) == 3


@pytest.mark.parametrize(
    ("result", "code"),
    [
        (_response(3), "driver_protocol"),
        ({"jsonrpc": "2.0", "id": 2, "error": {"message": "private"}}, "driver_rpc_error"),
        (_response(2, isError=True, content=[{"text": "private"}]), "driver_rejected"),
        (
            _response(2, content=[], structuredContent={"refusal": {"code": "stale_revision"}}),
            "stale_revision",
        ),
        (
            _response(2, content=[], isError=True, structuredContent={"code": "permission_denied"}),
            "permission_denied",
        ),
        (
            _response(
                2,
                content=[],
                structuredContent={
                    "effect": "refused",
                    "error": {"code": "background_unavailable"},
                },
            ),
            "background_unavailable",
        ),
        (
            _response(2, content=[{"type": "image", "data": "...", "mimeType": "image/png"}]),
            "driver_protocol",
        ),
        (_response(2, content=[]), "driver_protocol"),
        (_response(2, content=[{"type": "text", "text": False}]), "driver_protocol"),
    ],
)
def test_wire_errors_are_sanitized(driver: _Process, result: dict[str, Any], code: str) -> None:
    driver.frames(_response(1, **_HELLO), result)
    with CuaTransport(_EXE, **_WINDOW) as client, pytest.raises(DriverError) as error:
        client.call("get_window_state", {})
    assert str(error.value) == error.value.code == code
    assert driver.closed and not driver.root.exists()


def test_bad_handshake_reaps_child(driver: _Process) -> None:
    driver.frames(_response(1, serverInfo={"name": "cua-driver", "version": "wrong"}))
    with pytest.raises(DriverError, match="driver_incompatible"), CuaTransport(_EXE, **_WINDOW):
        pytest.fail("wrong version accepted")
    assert driver.closed and not driver.root.exists()


def test_disconnected_mid_action_does_not_replay(driver: _Process) -> None:
    with CuaTransport(_EXE, **_WINDOW, actions=frozenset({"click"})) as client:
        with pytest.raises(DriverError, match="driver_disconnected"):
            client.call("click", {"element_token": "first:1"})
        assert [m["method"] for m in driver.messages()].count("tools/call") == 1
    assert driver.closed and not driver.root.exists()


def test_stuck_pipe_aborts_owned_process(driver: _Process, monkeypatch: pytest.MonkeyPatch) -> None:
    class Blocked(io.BytesIO):
        def write(self, data: Any) -> int:
            assert driver.aborted.wait(3)
            raise BrokenPipeError

    driver.stdin = Blocked()
    monkeypatch.setattr(transport, "_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(DriverError, match="driver_timeout"), CuaTransport(_EXE, **_WINDOW):
        pytest.fail("handshake hung")
    assert driver.closed and not driver.root.exists()


def test_doctor_only_discovers(driver: _Process, monkeypatch: pytest.MonkeyPatch) -> None:
    sent = io.BytesIO()
    monkeypatch.setattr(driver.stdin, "write", sent.write)
    tools = [
        "click",
        "type_text",
        "press_key",
        "drag",
        "scroll",
        "get_window_state",
        "bring_to_front",
    ]
    driver.frames(_response(1, **_HELLO), _response(2, tools=[{"name": t} for t in tools]))
    check_driver(_EXE)
    assert driver.manifest["resources"]["desktop"] == {
        "applications": [os.getpid()],
        "display": False,
    }
    assert driver.manifest["allow"]["tools"] == sorted(tools)
    assert [json.loads(line)["method"] for line in sent.getvalue().splitlines()] == [
        "initialize",
        "notifications/initialized",
        "tools/list",
    ]
    assert driver.closed and not driver.root.exists()


def test_discovery_cannot_use_action_tools(driver: _Process) -> None:
    with (
        CuaTransport(_EXE, pid=os.getpid(), window_id=None) as client,
        pytest.raises(DriverError, match="driver_scope"),
    ):
        client.call("click", {"x": 0, "y": 0})


def test_discovery_requires_action_tools(driver: _Process) -> None:
    driver.frames(_response(1, **_HELLO), _response(2, tools=[{"name": "get_window_state"}]))
    with pytest.raises(DriverError, match="driver_incompatible"):
        check_driver(_EXE)


@pytest.mark.parametrize(
    ("changes", "not_sent"),
    [
        ({}, True),
        ({"effect": "unknown"}, False),
        ({"effect": "none"}, False),
        ({"status": "failed"}, False),
        ({"execution_state": "unknown"}, False),
        ({"code": "foreground_unavailable"}, False),
        ({"error": {"code": "background_unavailable"}}, False),
        ({"error": "untrusted text"}, False),
        ({"sent": True}, False),
    ],
)
def test_covered_click_requires_consistent_evidence(
    changes: dict[str, Any], not_sent: bool
) -> None:
    facts = {
        "code": "target_occluded",
        "status": "refused",
        "effect": "refused",
        "refusal": {"code": "target_occluded", "message": "private title"},
        **changes,
    }
    with pytest.raises(DriverError) as caught:
        transport._reply({"isError": True, "content": [], "structuredContent": facts})
    assert isinstance(caught.value, DriverRefusal) is not_sent
    assert str(caught.value) == ("target_occluded" if not_sent else "driver_rejected")


@pytest.mark.parametrize("code", ["window_not_found", "window_pid_mismatch"])
def test_window_lost_during_dispatch_is_an_explicit_refusal(code: str) -> None:
    facts = {"effect": "refused", "status": "refused", "refusal": {"code": code}}
    with pytest.raises(DriverRefusal, match=r"^target_changed$"):
        transport._reply({"isError": True, "content": [], "structuredContent": facts})


def test_background_transport_cannot_activate(driver: _Process) -> None:
    with (
        CuaTransport(_EXE, **_WINDOW, actions=frozenset({"click"})) as client,
        pytest.raises(DriverError, match="driver_scope"),
    ):
        client.call("bring_to_front", {})


def test_activation_does_not_count_as_input(driver: _Process) -> None:
    events: list[str] = []
    driver.frames(_response(1, **_HELLO), _response(2, content=[], structuredContent=_WINDOW))
    with CuaTransport(
        _EXE,
        **_WINDOW,
        actions=frozenset({"click"}),
        before_input=lambda: events.append("click"),
        before_activate=lambda: events.append("activate"),
    ) as client:
        client.call("bring_to_front", {})
        assert events == ["activate"]
    assert driver.closed and not driver.root.exists()
