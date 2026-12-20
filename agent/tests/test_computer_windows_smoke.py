"""Opt-in Windows integration. Requires the prepared AF execution environment.

Set AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT to the prepared root, then run
with AGENT_FRIEND_RUN_COMPUTER_SMOKE=1 via scripts/test/run.ps1. No model,
screenshots, foreground input, user applications or interactive desktop switch.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from ctypes import wintypes as w
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from agent.approvals import ApprovalBroker
from agent.command_runtime.lifecycle import process
from agent.command_runtime.lifecycle.windows import _api, _check, _library
from agent.command_runtime.tools import (
    COMMAND_RUN_CONTEXT_ARG,
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_SURFACE_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
)
from agent.computer_use import win32
from agent.computer_use.runtime import ComputerRuntime
from agent.computer_use.transport import CuaTransport, DriverReply
from agent.computer_use.vendor import driver_executable
from agent.tool_runtime.context import ToolRunContext
from agent.tool_runtime.control import TOOL_INVOCATION_CONTROL_ARG, ToolInvocationControl
from agent.tools.builtin.computer_use.tool import ComputerActTool, ComputerObserveTool
from agent.tools.protocol import ToolResult
from agent.tools.registry import ToolRegistry

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or os.getenv("AGENT_FRIEND_RUN_COMPUTER_SMOKE") != "1",
    reason="opt-in Windows private desktop integration",
)

# The app snapshots text at click time, independently of UIA and the driver's effect.
_FORM = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$target = [Windows.Forms.Form]::new()
$target.Text = 'AF Fixture'
$note = [Windows.Forms.TextBox]::new()
$note.Name = 'Note'
$note.Text = 'initial'
$note.SetBounds(10, 10, 220, 32)
$button = [Windows.Forms.Button]::new()
$button.Text = 'Count'
$button.SetBounds(10, 60, 130, 32)
$target.Controls.AddRange(@($note, $button))
$other = [Windows.Forms.Form]::new()
$other.Text = 'AF Decoy'
$dummy = [Windows.Forms.TextBox]::new()
$dummy.Text = 'unchanged'
$other.Controls.Add($dummy)
$script:hits = 0
$script:activation = 0
$timer = [Windows.Forms.Timer]::new()
$timer.Interval = 100
$button.Add_Click({
    $script:hits++
    $script:atClick = $note.Text
    $button.Text = "Count $script:hits"
})
$target.Add_Shown({
    $other.Show()
    $other.Activate()
    [void]$dummy.Focus()
    $target.Add_Activated({ $script:activation++ })
    $timer.Start()
})
$timer.Add_Tick({
    if (![IO.File]::Exists('ready') -and $dummy.Focused) {
        [IO.File]::WriteAllText('ready.tmp', $target.Handle.ToInt64().ToString())
        [IO.File]::Move('ready.tmp', 'ready')
    }
    if ([IO.File]::Exists('finish')) {
        $state = @($script:hits, $script:atClick, $note.Text, $script:activation,
                   $dummy.Text, $dummy.Focused) -join '|'
        [IO.File]::WriteAllText('state', $state)
        $target.Close()
    }
})
[Windows.Forms.Application]::Run($target)
"""


@contextmanager
def _private_desktop(patch: pytest.MonkeyPatch) -> Iterator[None]:
    user = _library("user32")
    name = f"AFTest_{uuid4().hex}"
    create = _api(
        user,
        "CreateDesktopW",
        [w.LPCWSTR, w.HANDLE, w.HANDLE, w.DWORD, w.DWORD, w.HANDLE],
        w.HANDLE,
    )
    assign = _api(user, "SetThreadDesktop", [w.HANDLE], w.BOOL)
    close = _api(user, "CloseDesktop", [w.HANDLE], w.BOOL)
    current = _api(user, "GetThreadDesktop", [w.DWORD], w.HANDLE)
    thread_id = _api(_library("kernel32"), "GetCurrentThreadId", [], w.DWORD)()
    original = _check(current(thread_id))
    desktop = _check(create(name, None, None, 0, 0x01FF, None))
    try:
        _check(assign(desktop))
        assert current(thread_id) == desktop

        class FixtureStartup(process._StartupInfoEx):
            def __init__(self) -> None:
                super().__init__()
                self.startup.desktop = name

        # The job owner explicitly passes only pipe handles to child processes.
        # Pin both the WinForms host and every actual Cua launch to this desktop.
        patch.setattr(process, "_StartupInfoEx", FixtureStartup)
        native = win32._api_set()
        enumerate_private = _api(
            user, "EnumDesktopWindows", [w.HANDLE, native.callback, w.LPARAM], w.BOOL
        )
        patch.setattr(native, "enumerate", lambda cb, param: enumerate_private(desktop, cb, param))
        yield
    finally:
        _check(assign(original))
        _check(close(desktop))


@contextmanager
def _fixture_app(root: Path) -> Iterator[process.OwnedWindowsProcess]:
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC")}
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        env[key] = str(root)
    shell = Path(env["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    encoded = base64.b64encode(_FORM.encode("utf-16-le")).decode("ascii")
    app = process.OwnedWindowsProcess(
        [str(shell), "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand", encoded],
        cwd=str(root),
        env=env,
    )
    try:
        deadline = time.monotonic() + 15
        while not (root / "ready").exists():
            assert app.poll() is None, "WinForms fixture exited before displaying both windows"
            assert time.monotonic() < deadline, "WinForms fixture did not become ready"
            time.sleep(0.05)
        yield app
    finally:
        try:
            (root / "finish").touch()
            if not app.wait_for_owned_exit(timeout=3):
                assert app.stop_and_wait()
            app.wait(timeout=5)
        finally:
            app.close()


def _run_task(
    tools: ToolRegistry,
    broker: ApprovalBroker,
    *,
    resume: bool,
    interrupt: ToolInvocationControl | None = None,
) -> None:
    context = ToolRunContext.create("fixture")

    def invoke(name: str, **params: Any) -> dict[str, Any]:
        cancel = interrupt if name == "computer_act" else None
        result = tools.invoke(
            name,
            {
                COMMAND_SESSION_ID_ARG: "fixture",
                COMMAND_RUN_ID_ARG: context.run_id,
                COMMAND_TOOL_CALL_ID_ARG: uuid4().hex,
                COMMAND_SURFACE_ARG: "desktop_chat",
                COMMAND_RUN_CONTEXT_ARG: context,
                TOOL_INVOCATION_CONTROL_ARG: cancel or ToolInvocationControl(),
                "reason": "Check the isolated test form",
                **params,
            },
        )
        assert not result.images and result.is_error == (cancel is not None), result.text
        payload = json.loads(result.text)
        assert isinstance(payload, dict)
        return payload

    try:
        with broker.run_mode("fixture", context.run_id, "session_auto"):
            windows = invoke("computer_observe")["windows"]
            (ref,) = (item["window_ref"] for item in windows if item["title"] == "AF Fixture")
            before = invoke("computer_observe", window_ref=ref)
            rows = before["elements"]
            expected = "initial春天 AF 206" if resume else "initial"
            (edit,) = (row["element_id"] for row in rows if row.get("value") == expected)
            (button,) = (row["element_id"] for row in rows if row.get("label") == "Count")
            actions = [{"type": "click", "element_id": button}]
            if not resume:
                actions.insert(0, {"type": "type_text", "element_id": edit, "text": "春天 AF 206"})
            after = invoke("computer_act", observation_id=before["observation_id"], actions=actions)
            if interrupt is not None:
                assert after["code"] == "run_cancelled" and after["status"] == "interrupted"
                assert after["sent_count"] == 1 and after["unattempted_count"] == 1
                return
            assert after["sent_count"] == len(actions)
            assert after["observation_id"] != before["observation_id"]
            assert any(row.get("label") == "Count 1" for row in after["elements"])
            assert any(row.get("value") == "initial春天 AF 206" for row in after["elements"])
    finally:
        context.close_commands()


def _batch(root: Path, stop: bool) -> None:
    with (
        pytest.MonkeyPatch.context() as patch,
        _private_desktop(patch),
        _fixture_app(root) as app,
    ):
        hwnd = int((root / "ready").read_text(encoding="utf-8"))
        owned = {w.title: w for w in win32.list_windows() if w.pid == app.pid}
        target = owned["AF Fixture"]
        assert target.window_id == hwnd and owned["AF Decoy"].window_id != hwnd
        calls: list[str] = []
        send = CuaTransport.call
        interrupt = ToolInvocationControl() if stop else None
        snapshot: ToolResult | None = None

        def guarded_call(client: CuaTransport, name: str, arguments: dict[str, Any]) -> DriverReply:
            nonlocal snapshot
            assert app.poll() is None and target in win32.list_windows()
            assert client.pid == app.pid and client.window_id == hwnd
            if name == "get_window_state":
                assert arguments["include_screenshot"] is False
            else:
                assert arguments["delivery_mode"] == "background" and arguments["element_token"]
                assert name == ("type_text", "click")[len(calls)]
                calls.append(name)
            reply = send(client, name, arguments)
            assert reply.image is None
            if interrupt is not None and name == "type_text":
                # Interrupt after the real write but before its receipt reaches AF.
                snapshot = interrupt.cancel_and_snapshot("run_cancelled")
            return reply

        patch.setattr(CuaTransport, "call", guarded_call)
        broker = ApprovalBroker()
        runtime = ComputerRuntime(broker, None)
        tools = ToolRegistry([ComputerObserveTool(runtime), ComputerActTool(runtime)])
        _run_task(tools, broker, resume=False, interrupt=interrupt)
        if stop:
            assert calls == ["type_text"]
            assert snapshot is not None and snapshot.is_error
            data = json.loads(snapshot.text)
            assert data["unknown_index"] == 1 and data["unattempted_count"] == 1
            # New run, new observation. Verify the text, then only click.
            _run_task(tools, broker, resume=True)
        assert calls == ["type_text", "click"]
        (root / "finish").touch()
        assert app.wait(timeout=5) == 0
        state = (root / "state").read_text(encoding="utf-8")
        assert state == "1|initial春天 AF 206|initial春天 AF 206|0|unchanged|True"


@pytest.mark.parametrize("stop", [False, True], ids=("ordered", "interrupt-and-resume"))
def test_background_batch_on_private_windows_desktop(tmp_path: Path, stop: bool) -> None:
    assert driver_executable() is not None, "prepare the pinned execution environment first"
    # A fresh worker owns the private desktop. Never change pytest's main thread desktop.
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(_batch, tmp_path, stop).result()
