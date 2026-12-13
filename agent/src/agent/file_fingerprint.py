"""Content change evidence for a regular file opened by its consumer."""

from __future__ import annotations

import ctypes
import os
import stat
import struct
import sys
from functools import cache
from typing import IO, Any


class _FileBasicInfo(ctypes.Structure):
    _fields_ = [
        ("creation", ctypes.c_int64),
        ("access", ctypes.c_int64),
        ("modified", ctypes.c_int64),
        ("changed", ctypes.c_int64),
        ("attributes", ctypes.c_uint32),
    ]


@cache
def _windows_file_functions() -> tuple[ctypes._CFuncPtr, ctypes._CFuncPtr]:  # type: ignore[name-defined]
    if sys.platform != "win32":
        raise OSError("FileBasicInfo requires Windows")
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    info = kernel.GetFileInformationByHandleEx
    info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    info.restype = wintypes.BOOL
    control = kernel.DeviceIoControl
    control.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    )
    control.restype = wintypes.BOOL
    return info, control


def file_fingerprint(stream: IO[Any]) -> list[int] | None:
    state = os.fstat(stream.fileno())
    if not stat.S_ISREG(state.st_mode) or not state.st_ino:
        return None
    changed = state.st_ctime_ns
    sequence = 0
    if sys.platform == "win32":
        import msvcrt

        # Windows st_ctime is creation time. FileBasicInfo supplies the NT change time.
        info = _FileBasicInfo()
        handle = msvcrt.get_osfhandle(stream.fileno())
        get_info, device_control = _windows_file_functions()
        if not get_info(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
            return None
        changed = info.changed
        # The update sequence is maintained by the filesystem journal independently
        # of application-settable times. Hash on filesystems without a journal.
        record = ctypes.create_string_buffer(1024)
        length = ctypes.c_ulong()
        if not device_control(
            handle, 0x000900EB, None, 0, record, len(record), ctypes.byref(length), None
        ):
            return None
        major = struct.unpack_from("<H", record, 4)[0]
        offset = {2: 24, 3: 40}.get(major)  # USN_RECORD_V2 / V3
        if offset is None or length.value < offset + 8:
            return None
        sequence = struct.unpack_from("<q", record, offset)[0]
        if sequence <= 0:
            return None
    if changed <= 0:
        return None
    return [state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, changed, sequence]
