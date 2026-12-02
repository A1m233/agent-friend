"""Synchronously expose managed runtime files to Codex's sandbox identities."""

from __future__ import annotations

import ctypes
import os
import struct
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from pathlib import Path

from .models import ManagedEnvironmentError

_CACHE_SECONDS = 300.0
_CACHE_LIMIT = 128
_prepared: OrderedDict[str, tuple[tuple[int, int, int, bytes], bytes, float]] = OrderedDict()
_prepare_lock = threading.Lock()
_FILE_RX = 0x1200A9  # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE
_OBJECT_AND_CONTAINER_INHERIT = 0x03
_INHERITED_ACE = 0x10


def _sandbox_group_sid() -> bytes | None:
    """Resolve the local alias by its qualified account name, including after a group recreation."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    computer = ctypes.create_unicode_buffer(16)  # MAX_COMPUTERNAME_LENGTH + 1
    length = wintypes.DWORD(len(computer))
    get_name = ctypes.WinDLL("kernel32", use_last_error=True).GetComputerNameW
    get_name.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    get_name.restype = wintypes.BOOL
    if not get_name(computer, ctypes.byref(length)):
        return None
    lookup = ctypes.WinDLL("advapi32", use_last_error=True).LookupAccountNameW
    lookup.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    lookup.restype = wintypes.BOOL
    sid = ctypes.create_string_buffer(68)  # SECURITY_MAX_SID_SIZE
    sid_size = wintypes.DWORD(len(sid))
    domain = ctypes.create_unicode_buffer(256)
    domain_size = wintypes.DWORD(len(domain))
    sid_type = wintypes.DWORD()
    if (
        not lookup(
            None,
            f"{computer.value}\\CodexSandboxUsers",
            sid,
            ctypes.byref(sid_size),
            domain,
            ctypes.byref(domain_size),
            ctypes.byref(sid_type),
        )
        or sid_type.value != 4
    ):  # SidTypeAlias
        return None
    # A successful LookupAccountNameW can leave cbSid at the input buffer size.
    # The variable-length SID header carries its actual number of subauthorities.
    length_bytes = 8 + 4 * sid.raw[1]
    if sid.raw[0] != 1 or length_bytes > sid_size.value:
        return None
    return sid.raw[:length_bytes]


def _has_inheritable_rx(descriptor: bytes, sid: bytes) -> bool:
    """Recognize the root grant in a self-relative descriptor without writing or walking it."""
    if len(descriptor) < 20:
        return False
    revision, _, control, _, _, _, acl = struct.unpack_from("<BBH4I", descriptor)
    if revision != 1 or control & 0x8004 != 0x8004 or not 20 <= acl <= len(descriptor) - 8:
        return False
    acl_revision, _, size, count, _ = struct.unpack_from("<BB3H", descriptor, acl)
    end = acl + size
    if acl_revision not in (2, 4) or size < 8 or end > len(descriptor):
        return False
    found = False
    offset = acl + 8
    for _ in range(count):
        if offset + 16 > end:
            return False
        ace_type, flags, ace_size, mask = struct.unpack_from("<BBHI", descriptor, offset)
        next_offset = offset + ace_size
        # Only plain allow ACEs are unambiguous. Denies and object/conditional ACEs
        # take the existing grant path without trying to evaluate a sandbox token.
        if ace_type != 0 or next_offset > end or descriptor[offset + 8] != 1:
            return False
        sid_parts = descriptor[offset + 9]
        if sid_parts > 15 or ace_size != 16 + 4 * sid_parts:
            return False
        if (
            flags in (_OBJECT_AND_CONTAINER_INHERIT, _OBJECT_AND_CONTAINER_INHERIT | _INHERITED_ACE)
            and mask & _FILE_RX == _FILE_RX
            and descriptor[offset + 8 : next_offset] == sid
        ):
            found = True
        offset = next_offset
    return found


def _read_dacl(root: Path) -> bytes:
    """Read the root's self-relative DACL descriptor; never request SACL privileges."""
    if sys.platform != "win32":
        raise OSError("DACL inspection requires Windows")
    from ctypes import wintypes

    get_security = ctypes.WinDLL("advapi32", use_last_error=True).GetFileSecurityW
    get_security.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_security.restype = wintypes.BOOL
    needed = wintypes.DWORD()
    get_security(str(root), 4, None, 0, ctypes.byref(needed))  # DACL_SECURITY_INFORMATION
    if ctypes.get_last_error() != 122 or not 0 < needed.value <= 1024 * 1024:
        raise OSError("Cannot size managed environment DACL")
    buffer = ctypes.create_string_buffer(needed.value)
    if not get_security(str(root), 4, buffer, len(buffer), ctypes.byref(needed)):
        raise OSError("Cannot read managed environment DACL")
    return buffer.raw[: needed.value]


def _identity(root: Path) -> tuple[int, int, int, bytes]:
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        raise ValueError("managed environment root must be a real directory")
    state = root.stat(follow_symlinks=False)
    descriptor = _read_dacl(root)
    if not os.path.samestat(state, root.stat(follow_symlinks=False)):
        raise ValueError("managed environment root replaced during permission inspection")
    return state.st_dev, state.st_ino, state.st_mtime_ns, descriptor


def prepare_read_access(
    roots: Iterable[Path], *, check_cancelled: Callable[[], None] = lambda: None
) -> None:
    """Grant only RX on host-selected environment roots, after command approval.

    Codex 0.147.0 delegates read ACL propagation to a background helper. A cold
    Python/PowerShell launch can therefore precede access to its DLLs. Use the
    same sandbox group and inheritable RX grant, but await propagation first.
    Do not reset ACLs, grant write, elevate, or recursively follow linked roots.
    """
    if sys.platform != "win32":
        return
    from ..command_runtime.lifecycle.helpers import run_windows_helper

    system_root = os.environ.get("SYSTEMROOT")
    if not system_root:
        raise ManagedEnvironmentError(
            "managed_environment_read_access_failed",
            "Windows 系统目录不可用，无法准备执行环境读取权限。",
            provider="execution_environment",
        )
    icacls = Path(system_root) / "System32" / "icacls.exe"
    roots = tuple(dict.fromkeys(roots))
    if not roots:
        return
    check_cancelled()
    try:
        sandbox_sid = _sandbox_group_sid()
    except OSError:
        sandbox_sid = None
    for root in roots:
        try:
            while not _prepare_lock.acquire(timeout=0.05):
                check_cancelled()
            try:
                check_cancelled()
                key = os.path.normcase(os.path.abspath(root))
                before = _identity(root)
                cached = _prepared.get(key)
                if (
                    cached
                    and cached[0] == before
                    and cached[1] == sandbox_sid
                    and time.monotonic() - cached[2] < _CACHE_SECONDS
                ):
                    _prepared.move_to_end(key)
                    continue
                _prepared.pop(key, None)
                if sandbox_sid is not None and _has_inheritable_rx(before[3], sandbox_sid):
                    continue
                completed = run_windows_helper(
                    [str(icacls), str(root), "/grant", "CodexSandboxUsers:(OI)(CI)(RX)", "/Q"],
                    timeout=60,
                    check_cancelled=check_cancelled,
                )
                completed.check_returncode()
                after = _identity(root)
                if before[:2] != after[:2]:
                    raise ValueError(
                        "managed environment root replaced during permission preparation"
                    )
                if sandbox_sid is not None:
                    _prepared[key] = (after, sandbox_sid, time.monotonic())
                while len(_prepared) > _CACHE_LIMIT:
                    _prepared.popitem(last=False)
            finally:
                _prepare_lock.release()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ManagedEnvironmentError(
                "managed_environment_read_access_failed",
                "产品执行环境的沙箱读取权限准备失败；命令未启动。请检查沙箱设置与执行环境。",
                provider="execution_environment",
            ) from exc
