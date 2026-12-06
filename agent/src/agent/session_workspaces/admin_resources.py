"""Observe the fixed desktop broker and its single worker by Windows process identity."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

from ..command_runtime.lifecycle.windows import _api, _library, uptime_ms

Identity = tuple[int, int]


def _created(handle: int) -> int | None:
    stamp = ctypes.c_uint64
    get_times = _api(
        _library("kernel32"),
        "GetProcessTimes",
        [wintypes.HANDLE, *([ctypes.POINTER(stamp)] * 4)],
        wintypes.BOOL,
    )
    times = [stamp() for _ in range(4)]
    if get_times(handle, *(ctypes.byref(t) for t in times)):
        return times[0].value
    return None


def current_host() -> dict[str, int]:
    kernel = _library("kernel32")
    current = _api(kernel, "GetCurrentProcess", [], wintypes.HANDLE)
    creation = _created(current())
    uptime = uptime_ms()
    if not creation or uptime is None:
        raise OSError("workspace_admin_host_identity_unverified")
    return {"host_pid": os.getpid(), "host_creation": creation, "uptime_ms": uptime}


def exited(identity: Identity) -> bool:
    """Access denial is unknown. A recycled PID identifies a different process."""
    pid, creation = identity
    kernel = _library("kernel32")
    open_process = _api(
        kernel, "OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
    )
    handle = open_process(
        0x100000 | 0x1000, False, pid
    )  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER for a recorded, nonzero PID.
    try:
        actual = _created(handle)
        if actual is None:
            return False
        if actual != creation:
            return True
        wait = _api(
            kernel, "WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD
        )
        return bool(wait(handle, 0) == 0)
    finally:
        _api(kernel, "CloseHandle", [wintypes.HANDLE], wintypes.BOOL)(handle)
