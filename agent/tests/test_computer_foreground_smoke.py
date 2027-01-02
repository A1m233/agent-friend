"""Real input. Run only on an unlocked, idle, dedicated Windows desktop.

Prepare AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT and explicitly set
AGENT_FRIEND_RUN_COMPUTER_FOREGROUND_SMOKE=1 for scripts/test/run.ps1.
The private-desktop smoke flag deliberately does not enable this test.
"""

from __future__ import annotations

import base64
import ctypes
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes as w
from pathlib import Path

import pytest
from agent.command_runtime.lifecycle import process
from agent.command_runtime.lifecycle.windows import _api, _library
from agent.computer_use import win32
from agent.computer_use.transport import CuaTransport, DriverError, DriverRefusal
from agent.computer_use.vendor import driver_executable
from agent.computer_use.windows import WindowsDriver

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or os.getenv("AGENT_FRIEND_RUN_COMPUTER_FOREGROUND_SMOKE") != "1",
    reason="real input requires a dedicated, interactive Windows desktop",
)

# Same title, distinct unowned HWNDs. Record actual deliveries independently
# of Cua receipts. Use quarters of client width so DPI scaling is observable.
_FORM = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$target = [Windows.Forms.Form]::new()
$cover = [Windows.Forms.Form]::new()
$target.Name = 'target'
$cover.Name = 'cover'
function Record-FixtureEvent($window, $eventName) {
    [IO.File]::AppendAllText('events', "$($window.Name)-$eventName ")
    # Make completed input visible to the driver's effect check too.
    if ($eventName -notlike 'down-*') {
        $window.BackColor = if ($window.BackColor.Name -eq 'SkyBlue') { 'White' } else { 'SkyBlue' }
    }
}
foreach ($form in @($target, $cover)) {
    $form.Text = 'AF Foreground Fixture'
    $form.StartPosition = 'CenterScreen'
    $form.FormBorderStyle = 'None'
    $form.Add_MouseDown({ param($s, $e)
        $x = [Math]::Round(4 * $e.X / $s.ClientSize.Width)
        Record-FixtureEvent $s "down-$x"
    })
    $form.Add_MouseUp({ param($s, $e)
        $x = [Math]::Round(4 * $e.X / $s.ClientSize.Width)
        Record-FixtureEvent $s "up-$x"
    })
    $form.Add_MouseWheel({ param($s, $e)
        Record-FixtureEvent $s "wheel-$([Math]::Sign($e.Delta))"
    })
    $form.Add_KeyDown({ param($s, $e)
        # 0.89.0 sends VK 0xE8 to check that the target read the keyboard queue.
        if ($s -eq $target -and ($e.KeyCode -eq 'ShiftKey' -or $e.KeyValue -eq 0xE8)) { return }
        if ($e.KeyCode -ne 'F6') {
            [IO.File]::WriteAllText('stopped', 'unexpected key')
            $target.Enabled = $false
            return
        }
        Record-FixtureEvent $s "F6-$($e.Shift)"
    })
}
$target.SetBounds(0, 0, 560, 320)
$cover.SetBounds(0, 0, 140, 140)
$cover.BackColor = 'Orange'
$cover.TopMost = $true
$timer = [Windows.Forms.Timer]::new()
$timer.Interval = 15
$target.Add_Shown({
    $cover.Show()
    $target.Activate()
    $timer.Start()
})
$timer.Add_Tick({
    if (![IO.File]::Exists('ready') -and $target.Focused) {
        $handles = "$($target.Handle.ToInt64()) $($cover.Handle.ToInt64())"
        [IO.File]::WriteAllText('ready.tmp', $handles)
        [IO.File]::Move('ready.tmp', 'ready')
    }
    if ([IO.File]::Exists('arm') -and ![IO.File]::Exists('armed')) {
        # Once activation has settled, a single loss of focus ends the test.
        $target.Add_Deactivate({
            if (![IO.File]::Exists('finish')) {
                [IO.File]::WriteAllText('stopped', 'lost focus')
                $target.Enabled = $false
            }
        })
        [IO.File]::WriteAllText('armed', '')
    }
    if ($cover.Visible -and [IO.File]::Exists('release')) {
        if (!$script:elapsed) { $script:elapsed = [Diagnostics.Stopwatch]::StartNew() }
        if ($script:elapsed.ElapsedMilliseconds -ge 35) { $cover.Hide() }
    }
    if ([IO.File]::Exists('finish')) {
        $timer.Stop()
        $cover.Close()
        $target.Close()
    }
})
[Windows.Forms.Application]::Run($target)
"""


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


def test_real_foreground_input(tmp_path: Path) -> None:
    executable = driver_executable()
    assert executable is not None, "prepare the pinned execution environment first"
    native = win32._api_set()
    initial = native.foreground()
    assert initial, "an unlocked interactive desktop is required"
    key_state = _api(_library("user32"), "GetAsyncKeyState", [ctypes.c_int], ctypes.c_short)
    with _fixture_app(tmp_path) as app:
        handles = (tmp_path / "ready").read_text(encoding="utf-8").split()
        target, cover = (native.identify(int(hwnd)) for hwnd in handles)
        assert target and cover and target.pid == cover.pid == app.pid
        assert target.window_id != cover.window_id and target.title == cover.title
        bounds = win32.physical_bounds(target)
        x, y, width, height = bounds
        left, middle, right = ((x + width * i // 4, y + height // 2) for i in (1, 2, 3))
        covered, release = True, False
        calls = 0

        def check_activation() -> None:
            stopped = tmp_path / "stopped"
            assert not stopped.exists(), stopped.read_text(encoding="utf-8")
            assert app.poll() is None and win32.physical_bounds(target) == bounds
            win32.verify_window(target, for_input=True)
            assert native.foreground() in (initial, target.window_id, cover.window_id)
            assert not any(key_state(k) & 0x8000 for k in (1, 2, 4, 16, 17, 18, 27, 91, 92))

        def check_target() -> None:
            check_activation()
            win32.verify_foreground(target, (left, right) if covered else (left, middle, right))

        def guard() -> None:
            nonlocal calls
            check_target()
            if covered:
                win32.verify_window(cover, for_input=True)
                set_dpi = native.thread_dpi
                assert set_dpi is not None
                previous = set_dpi(ctypes.c_void_p(-4))
                assert previous
                try:
                    assert native.hit_test(w.POINT(*middle)) == cover.window_id
                finally:
                    assert set_dpi(previous)
                if release:
                    (tmp_path / "release").touch()
            calls += 1

        with CuaTransport(
            executable,
            pid=app.pid,
            window_id=target.window_id,
            actions=frozenset({"click", "drag", "scroll", "press_key"}),
            before_input=guard,
            before_activate=check_activation,
        ) as transport:
            driver = WindowsDriver(transport)
            driver.activate(target)
            (tmp_path / "arm").touch()
            deadline = time.monotonic() + 2
            while not (tmp_path / "armed").exists():
                assert time.monotonic() < deadline
                time.sleep(0.01)
            check_target()
            frame = driver.observe(target, screenshot=True)
            a, b, c = (frame.width * i // 4 for i in (1, 2, 3))
            row = frame.height // 2

            def send(kind: str, **args: object) -> None:
                check_target()
                fresh = driver.observe(target, screenshot=True)
                assert (fresh.width, fresh.height) == (frame.width, frame.height)
                driver.act(fresh, {"type": kind, **args}, foreground=True)

            send("click", x=a, y=row)
            with pytest.raises(DriverRefusal, match=r"^target_occluded$"):
                send("click", x=b, y=row)
            assert calls == 2  # Persistent cover reached Cua, no AF retry.
            assert (tmp_path / "events").read_text(encoding="utf-8").split() == [
                "target-down-1",
                "target-up-1",
            ]
            for kind, args in (
                ("scroll", dict(x=b, y=row, direction="down", amount=1)),
                ("drag", dict(from_x=a, from_y=row, to_x=b, to_y=row)),
            ):
                with pytest.raises(DriverError, match=r"^target_occluded$"):
                    send(kind, **args)
            assert calls == 2  # Wheel point and drag endpoint are protected by AF.
            release = True
            send("click", x=b, y=row)
            assert calls == 3 and not native.visible(cover.window_id)
            covered = False
            send("drag", from_x=a, from_y=row, to_x=c, to_y=row)
            send("scroll", x=b, y=row, direction="down", amount=1)
            send("press_key", key="f6")
            send("hotkey", keys=["shift", "f6"])
            assert calls == 7
            check_target()

    assert (tmp_path / "events").read_text(encoding="utf-8").split() == [
        "target-down-1",
        "target-up-1",
        "target-down-2",
        "target-up-2",
        "target-down-1",
        "target-up-3",
        "target-wheel--1",
        "target-F6-False",
        "target-F6-True",
    ]
