"""Ordinary subprocess lifecycle fixture; no detached/breakaway creation flags.

The fixed child waits for a release marker for at most 15 seconds. All writes are
synthetic and confined to a fresh probe workspace. It never changes containment.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any


def fixture(mode: str, root: Path) -> None:
    if root.name != "workspace" or not root.parent.name.startswith("af-workspace-qualification-"):
        raise ValueError("fresh probe workspace required")
    if mode == "child":
        (root / "ready").write_text(str(os.getpid()), encoding="ascii")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not (root / "release").is_file():
            time.sleep(0.05)
        return
    if mode != "parent":
        raise ValueError("unknown fixture mode")
    child = subprocess.Popen(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "child", str(root)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    deadline = time.monotonic() + 5
    while not (root / "ready").is_file():
        if child.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError("normal child did not become ready")
        time.sleep(0.02)
    print(json.dumps({"parent_pid": os.getpid(), "child_pid": child.pid}), flush=True)


def run(
    runtime: Any, python: Path, root: Path, context: dict[str, Any], env: dict[str, str]
) -> dict[str, Any]:
    """Observe the actual child without killing it or requesting extra privilege."""
    child_handle = None
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    result: dict[str, Any] = {"status": "unverified", "observations": []}
    try:
        parent = runtime.start_process(
            argv=(str(python), "-I", "-B", str(Path(__file__).resolve()), "parent", str(root)),
            workdir=root,
            env=env,
            mode="buffered",
            session_id="workspace-qualification",
            run_id="descendant",
            tool_call_id="descendant",
            sandbox=context,
        )
        parent = runtime.wait(
            parent.process_id,
            session_id="workspace-qualification",
            run_id="descendant",
            timeout_seconds=10,
        )
        result["parent"] = parent.to_dict()
        if parent.exit_code != 0 or parent.sandbox_type != "windowsRestrictedToken":
            return result
        child = json.loads(parent.stdout_tail)["child_pid"]
        result["child_pid"] = child
        # SYNCHRONIZE only: process-handle wait observes actual process lifetime.
        # If ordinary host access is unavailable, do not infer that it has exited.
        child_handle = k.OpenProcess(0x00100000, False, child)
        if not child_handle:
            result["open_error"] = ctypes.get_last_error()
            return result
        deadline = time.monotonic() + 2
        while True:
            native_wait = k.WaitForSingleObject(child_handle, 0)
            snapshots = runtime.snapshots(session_id="workspace-qualification")
            observed = next(
                item for item in snapshots if item.process_id == parent.process_id
            ).to_dict(include_output=False)
            result["observations"].append({"child_wait": native_wait, "parent": observed})
            if native_wait == 258 and observed["resource_state"] == "closed":
                result["status"] = "contradiction"
                return result
            if native_wait == 0:
                result["status"] = "child_already_exited"
                return result
            if native_wait != 258:
                result["wait_error"] = ctypes.get_last_error()
                return result
            if time.monotonic() >= deadline:
                result["status"] = "active_descendant_retains_resources"
                return result
            time.sleep(0.1)
    finally:
        (root / "release").write_text("release", encoding="ascii")
        if child_handle:
            result["released_child_wait"] = k.WaitForSingleObject(child_handle, 16000)
            k.CloseHandle(child_handle)


if __name__ == "__main__":
    fixture(sys.argv[1], Path(sys.argv[2]))
