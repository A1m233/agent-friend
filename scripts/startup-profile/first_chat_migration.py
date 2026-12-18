"""Bind each native migration restart to the same isolated first-chat installation."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from uuid import uuid4


def visible_window_count(pid: int) -> int:
    """Observe the original shell without hiding anything or posting messages."""
    import ctypes
    from ctypes import wintypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback, wintypes.LPARAM]
    user.EnumWindows.restype = wintypes.BOOL
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindowThreadProcessId.restype = wintypes.DWORD
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.IsWindowVisible.restype = wintypes.BOOL
    count = 0

    @callback
    def inspect(hwnd: int, _param: int) -> bool:
        nonlocal count
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user.IsWindowVisible(hwnd):
            count += 1
        return True

    if not user.EnumWindows(inspect, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return count


def restart_evidence(journal: Path, pid: int, session: str, build: str) -> dict[str, Any]:
    """Keep only lifecycle markers from the retiring process, including partial progress."""
    stages = []
    requests = []
    withdrawals = []
    identities = []
    related = sorted(journal.parent.glob(journal.name + ".*"), reverse=True)
    for path in [*related, journal]:
        if not path.is_file():
            continue
        for line in path.read_bytes().splitlines():
            try:
                row = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if (
                not isinstance(row, dict)
                or row.get("processId") != pid
                or row.get("processSessionId") != session
            ):
                continue
            kind = row.get("kind")
            details = row.get("details", {})
            if not isinstance(details, dict):
                continue
            if kind == "identity-resolved" and row.get("source") == "instance-governance":
                identities.append(
                    details.get("runtimeKind") == details.get("profileId") == "installer-smoke"
                    and details.get("buildIdentity", {}).get("buildId") == build
                )
            if row.get("source") != "lifecycle":
                continue
            if kind == "exit-requested":
                requests.append(details.get("code"))
            elif kind == "exit-windows-withdrawn":
                withdrawals.append(details.get("failedOperations"))
            elif kind in (
                "process-exit-started",
                "exit-diagnostics-stopped",
                "exit-service-cleanup-started",
                "exit-service-cleanup-finished",
                "process-exit-completed",
            ):
                stages.append(kind)
    return {
        "candidateMatched": identities == [True],
        "requestCodes": requests,
        "windowFailures": withdrawals,
        "stages": stages,
    }


def require_restart_exit(record: dict[str, Any]) -> None:
    evidence = record["lifecycle"]
    # Tauri's background app.restart() requests i32::MAX before launching its child.
    if (
        record.get("exitCode") != 0
        or not evidence["candidateMatched"]
        or evidence["requestCodes"] != [2**31 - 1]
        or not evidence["windowFailures"]
        or any(n != 0 for n in evidence["windowFailures"])
        or evidence["stages"][-1:] != ["process-exit-completed"]
    ):
        raise ValueError("migration restart exit was not confirmed for the isolated candidate")


def transfer_target(directory: Path) -> Path:
    if (
        directory.resolve(strict=True) != directory
        or directory.is_junction()
        or directory.is_symlink()
    ):
        raise ValueError("untrusted isolated transfer directory")
    target = directory / (uuid4().hex + ".agentfriend-transfer")
    if target.exists() or target.is_symlink():
        raise ValueError("unexpected existing transfer target")
    return target


def remove_transfer(target: Path) -> None:
    # The observer has verified the entire export via a native preflight and
    # released its file handle. Never delete siblings or follow a changed path.
    if (
        target.resolve(strict=True) != target
        or target.suffix != ".agentfriend-transfer"
        or not target.is_file()
        or target.is_symlink()
        or target.stat().st_nlink != 1
        or not target.stat().st_size
    ):
        raise ValueError("unsafe isolated export")
    target.unlink()


def match_restart(process: Any, parent: Any, shell: Path) -> bool:
    # This probe launches the shell with no arguments, which app.restart
    # preserves. Its native crash watcher uses the same executable and parent
    # but always receives a mode and IPC arguments. Do not log those values.
    return (
        process.pid != parent.pid
        and process.ppid() == parent.pid
        and process.create_time() >= parent.create_time()
        and Path(process.exe()).resolve(strict=True) == shell
        and len(process.cmdline()) == 1
    )


class WebViewListener:
    """Pin this sample's WebView2 listener, never either business service."""

    def __init__(self, port: int):
        self.port = port
        self._browser: Any = None
        self.history: list[dict[str, Any]] = []

    def verify(self, pid: int, host: int, owned: bool) -> None:
        import psutil

        # A browser process can stay alive across the shell's app.restart().
        # Only an observed descendant may establish a new pin. psutil also
        # checks creation time in is_running, so PID reuse cannot transfer it.
        if owned:
            process = psutil.Process(pid)
            if process.name().lower() != "msedgewebview2.exe":
                raise ValueError("unexpected desktop browser image")
            self._browser = process
        if self._browser is None or self._browser.pid != pid or not self._browser.is_running():
            raise ValueError("unverified WebView listener")
        observed = {
            "host": host,
            "browser": pid,
            "created": self._browser.create_time(),
            "retained": not owned,
        }
        if not self.history or self.history[-1] != observed:
            self.history.append(observed)


class RestartedShell:
    """The native owner launches its next process itself on Windows."""

    def __init__(self, process: Any):
        self.process = process
        self.pid = process.pid

    def poll(self) -> int | None:
        return None if self.process.is_running() else 1

    def wait(self, timeout: float) -> int | None:
        return self.process.wait(timeout=timeout)


def follow_restart(
    owner: Any, shell: Path, journal: Path, build: str
) -> tuple[RestartedShell, str]:
    import psutil
    from desktop_stress import wait_runtime_identity
    from installer_smoke import _exact_smoke_processes

    limit = time.monotonic() + 30
    while time.monotonic() < limit:
        matches = []
        for p in _exact_smoke_processes(shell.parent):
            try:
                if match_restart(p, owner, shell):
                    matches.append(p)
            except psutil.NoSuchProcess:
                continue
        if len(matches) > 1:
            raise ValueError("ambiguous migration restart")
        if matches:
            child = RestartedShell(matches[0])
            identity = wait_runtime_identity(child, journal, build)
            return child, identity["processSessionId"]
        time.sleep(0.1)
    raise RuntimeError("no matching child of the original migration shell")
