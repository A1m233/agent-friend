"""Machine-bound observations of the Windows kernel lifetime for the private journal."""

from __future__ import annotations

import base64
import ctypes
import os
import re
import struct
import subprocess
import sys
from ctypes import wintypes
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from .windows import _api, _check, _library

_PREFIX = "dpapi-v1:"
_MAGIC = b"AF-kernel-boot\x01"
_FIELDS = struct.Struct("<IQ")
_MAX_BLOB = 4096
MAX_BOOT_OBSERVATION_LENGTH = len(_PREFIX) + 4 * ((_MAX_BLOB + 2) // 3)
_EVIDENCE_ERRORS = (OSError, ValueError, AttributeError, OverflowError, subprocess.SubprocessError)


class _TelemetryPrefix(ctypes.Structure):
    # PROCESS_TELEMETRY_ID_INFORMATION through BootId. The remainder is variable-sized.
    _fields_ = [
        ("header_size", wintypes.ULONG),
        ("pid", wintypes.ULONG),
        ("timing_and_sequence", ctypes.c_uint64 * 6),
        ("session_id", wintypes.ULONG),
        ("boot_id", wintypes.ULONG),
    ]


def _loader_boot_id() -> int:
    query = _api(
        _library("ntdll"),
        "NtQueryInformationProcess",
        [
            wintypes.HANDLE,
            wintypes.ULONG,
            ctypes.c_void_p,
            wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG),
        ],
        wintypes.LONG,
    )
    data = ctypes.create_string_buffer(128 * 1024)
    returned = wintypes.ULONG()
    status = query(wintypes.HANDLE(-1), 64, data, len(data), ctypes.byref(returned))
    prefix = _TelemetryPrefix.from_buffer(data)
    if (
        status != 0
        or not ctypes.sizeof(prefix) <= prefix.header_size <= returned.value <= len(data)
        or prefix.pid != os.getpid()
    ):
        raise ValueError("process boot information unavailable")
    return int(prefix.boot_id)


_SYSTEM_PROCESS_QUERY = (
    "$ErrorActionPreference='Stop';"
    """$p=[System.Management.ManagementObject]::new('\\\\.\\root\\cimv2:Win32_Process.Handle="4"');"""
    "$p.Get();"
    "if (($p['ProcessId'] -ne 4) -or ($p['Name'] -cne 'System')) {exit 2};"
    "[Console]::Write([string]$p['CreationDate'])"
)


def _creation_microseconds(dmtf: bytes) -> int:
    # WMI returns an explicit UTC offset. Avoid local time-zone or DST assumptions.
    if not re.fullmatch(rb"[0-9]{14}\.[0-9]{6}[+-][0-9]{3}", dmtf):
        raise ValueError("missing or invalid System process creation date")
    local = datetime.strptime(dmtf[:21].decode("ascii"), "%Y%m%d%H%M%S.%f")
    utc = local - timedelta(minutes=int(dmtf[21:]))
    return (utc - datetime(1601, 1, 1)) // timedelta(microseconds=1)


def _system_creation_time() -> int:
    get_directory = _api(
        _library("kernel32"),
        "GetSystemDirectoryW",
        [wintypes.LPWSTR, wintypes.UINT],
        wintypes.UINT,
    )
    directory = ctypes.create_unicode_buffer(32768)
    if not 0 < get_directory(directory, len(directory)) < len(directory):
        raise ValueError("Windows system directory unavailable")
    shell = Path(directory.value) / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    result = subprocess.run(
        [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _SYSTEM_PROCESS_QUERY],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=5,
        check=True,
    )
    return _creation_microseconds(result.stdout)


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _machine_dpapi(data: bytes, *, protect: bool) -> bytes:
    crypt = _api(
        _library("crypt32"),
        "CryptProtectData" if protect else "CryptUnprotectData",
        [
            ctypes.POINTER(_Blob),
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(_Blob),
        ],
        wintypes.BOOL,
    )
    free = _api(_library("kernel32"), "LocalFree", [ctypes.c_void_p], ctypes.c_void_p)
    buffer = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p))
    output = _Blob()
    # UI_FORBIDDEN; seal to this machine instead of the roaming user profile.
    flags = 0x1 | 0x4 if protect else 0x1
    _check(crypt(ctypes.byref(source), None, None, None, None, flags, ctypes.byref(output)))
    try:
        if not output.data or not 0 < output.size <= _MAX_BLOB:
            raise ValueError("invalid machine-bound boot observation")
        return ctypes.string_at(output.data, output.size)
    finally:
        free(output.data)


def capture_boot_observation() -> str | None:
    """Return an opaque machine-local observation, or None when proof is unavailable."""
    if sys.platform != "win32":
        return None
    try:
        boot_id = _loader_boot_id()
        creation = _system_creation_time()
        if not 0 < boot_id <= 0xFFFFFFFF or not 0 < creation <= 0x7FFFFFFFFFFFFFFF:
            return None
        sealed = _machine_dpapi(_MAGIC + _FIELDS.pack(boot_id, creation), protect=True)
        return _PREFIX + base64.b64encode(sealed).decode("ascii")
    except _EVIDENCE_ERRORS:
        return None


def _decode(value: str) -> tuple[int, int]:
    if (
        not isinstance(value, str)
        or len(value) > MAX_BOOT_OBSERVATION_LENGTH
        or not value.startswith(_PREFIX)
    ):
        raise ValueError("invalid boot observation")
    encoded = value[len(_PREFIX) :]
    blob = base64.b64decode(encoded, validate=True)
    if not 0 < len(blob) <= _MAX_BLOB or base64.b64encode(blob).decode("ascii") != encoded:
        raise ValueError("invalid boot observation encoding")
    plain = _machine_dpapi(blob, protect=False)
    if len(plain) != len(_MAGIC) + _FIELDS.size or not plain.startswith(_MAGIC):
        raise ValueError("invalid boot observation payload")
    boot_id, creation = _FIELDS.unpack_from(plain, len(_MAGIC))
    if not boot_id or not 0 < creation <= 0x7FFFFFFFFFFFFFFF:
        raise ValueError("incomplete boot observation")
    return int(boot_id), int(creation)


def compare_boot_observations(previous: str, current: str) -> Literal["same", "changed", "unknown"]:
    """A boot attempt alone does not establish that the prior kernel lifetime ended."""
    if sys.platform != "win32":
        return "unknown"
    try:
        old_boot, old_creation = _decode(previous)
        new_boot, new_creation = _decode(current)
    except _EVIDENCE_ERRORS:
        return "unknown"
    if old_boot == new_boot and old_creation == new_creation:
        return "same"
    if old_boot != new_boot and old_creation != new_creation:
        return "changed"
    return "unknown"
