"""Enumerate only top-level Windows targets and revalidate process identity."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes as w
from dataclasses import dataclass
from functools import cache
from pathlib import PureWindowsPath
from typing import Any

from ..command_runtime.lifecycle.windows import _api, _library
from .transport import DriverError


@dataclass(frozen=True, slots=True)
class Window:
    pid: int
    window_id: int
    title: str
    app: str
    started: int = 0

    @property
    def identity(self) -> tuple[int, int, int]:
        return self.pid, self.window_id, self.started


class _Win32:
    def __init__(self) -> None:
        self.callback = self._callback_type()
        user = _library("user32")
        kernel = _library("kernel32")
        self.enumerate = _api(user, "EnumWindows", [self.callback, w.LPARAM], w.BOOL)
        self.visible = _api(user, "IsWindowVisible", [w.HWND], w.BOOL)
        self.enabled = _api(user, "IsWindowEnabled", [w.HWND], w.BOOL)
        self.iconic = _api(user, "IsIconic", [w.HWND], w.BOOL)
        self.foreground = _api(user, "GetForegroundWindow", [], w.HWND)
        self.hit_test = _api(user, "WindowFromPhysicalPoint", [w.POINT], w.HWND)
        self.thread_dpi = (
            _api(user, "SetThreadDpiAwarenessContext", [ctypes.c_void_p], ctypes.c_void_p)
            if hasattr(user, "SetThreadDpiAwarenessContext")
            else None
        )
        self.ancestor = _api(user, "GetAncestor", [w.HWND, w.UINT], w.HWND)
        self.dwm_attribute = _api(
            _library("dwmapi"),
            "DwmGetWindowAttribute",
            [w.HWND, w.DWORD, ctypes.POINTER(w.RECT), w.DWORD],
            ctypes.c_long,
        )
        self.title = _api(user, "GetWindowTextW", [w.HWND, w.LPWSTR, ctypes.c_int], ctypes.c_int)
        self.owner = _api(
            user, "GetWindowThreadProcessId", [w.HWND, ctypes.POINTER(w.DWORD)], w.DWORD
        )
        self.open_process = _api(kernel, "OpenProcess", [w.DWORD, w.BOOL, w.DWORD], w.HANDLE)
        self.close = _api(kernel, "CloseHandle", [w.HANDLE], w.BOOL)
        self.process_name = _api(
            kernel,
            "QueryFullProcessImageNameW",
            [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)],
            w.BOOL,
        )
        self.times = _api(
            kernel,
            "GetProcessTimes",
            [w.HANDLE, *([ctypes.POINTER(ctypes.c_uint64)] * 4)],
            w.BOOL,
        )

    @staticmethod
    def _callback_type() -> Any:
        if sys.platform != "win32":
            raise DriverError("driver_unavailable")
        return ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

    def identify(self, hwnd: int) -> Window | None:
        pid = w.DWORD()
        if not self.visible(hwnd) or not self.owner(hwnd, ctypes.byref(pid)):
            return None
        handle = self.open_process(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            times = [ctypes.c_uint64() for _ in range(4)]
            if not self.times(handle, *(ctypes.byref(t) for t in times)) or not times[0].value:
                return None
            size = w.DWORD(32768)
            path = ctypes.create_unicode_buffer(size.value)
            if not self.process_name(handle, 0, path, ctypes.byref(size)):
                return None
            title = ctypes.create_unicode_buffer(1024)
            self.title(hwnd, title, len(title))
            current = w.DWORD()
            if not self.owner(hwnd, ctypes.byref(current)) or current.value != pid.value:
                return None
            return Window(
                pid.value,
                hwnd,
                title.value.encode("utf-8", "replace").decode("utf-8"),
                PureWindowsPath(path.value).name,
                times[0].value,
            )
        finally:
            self.close(handle)


@cache
def _api_set() -> _Win32:
    return _Win32()


def list_windows() -> list[Window]:
    api = _api_set()
    handles: list[int] = []

    def collect(hwnd: int, unused: int) -> bool:
        handles.append(hwnd)
        return True

    if not api.enumerate(api.callback(collect), 0):
        raise DriverError("driver_unavailable")
    # Querying processes inside a ctypes callback would lose Python exceptions.
    return [window for hwnd in handles if (window := api.identify(hwnd)) is not None]


def verify_window(window: Window, *, for_input: bool = False) -> None:
    api = _api_set()
    current = api.identify(window.window_id)
    if current is None or current.identity != window.identity or current.app != window.app:
        raise DriverError("target_changed")
    if for_input and not api.enabled(window.window_id):
        raise DriverError("window_blocked")


def is_foreground(window: Window) -> bool:
    api = _api_set()
    hwnd = window.window_id
    if api.iconic(hwnd):
        raise DriverError("foreground_unavailable")
    return bool(api.foreground() == hwnd)


def verify_foreground(window: Window, points: tuple[tuple[int, int], ...]) -> None:
    """Check physical points in the driver's coordinate space, only on this thread."""
    api = _api_set()
    hwnd = window.window_id
    if not is_foreground(window):
        raise DriverError("foreground_unavailable")
    if not points:
        return
    # WindowFromPhysicalPoint can still resolve to a different HWND on a
    # DPI-virtualized worker. Match the driver for the hit test, then restore.
    set_dpi = api.thread_dpi
    if set_dpi is None:
        raise DriverError("hit_test_unavailable")
    previous = set_dpi(ctypes.c_void_p(-4))  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    if not previous:
        raise DriverError("hit_test_unavailable")
    try:
        for x, y in points:
            hit = api.hit_test(w.POINT(x, y))
            root = api.ancestor(hit, 2) if hit else None  # GA_ROOT, not GA_ROOTOWNER
            if not root:
                raise DriverError("hit_test_unavailable")
            if root != hwnd:
                raise DriverError("target_occluded")
    finally:
        if not set_dpi(previous):
            raise DriverError("hit_test_unavailable")


def physical_bounds(window: Window) -> tuple[int, int, int, int]:
    """DWMWA_EXTENDED_FRAME_BOUNDS is in physical pixels, even for an unaware caller."""
    rect = w.RECT()
    status = _api_set().dwm_attribute(window.window_id, 9, ctypes.byref(rect), ctypes.sizeof(rect))
    if status != 0 or rect.right <= rect.left or rect.bottom <= rect.top:
        raise DriverError("hit_test_unavailable")
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top
