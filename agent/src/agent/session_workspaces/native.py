"""Windows object bindings used inside an authorized workspace maintenance operation.

The coordinator supplies the trusted host identity, holds the workspace lease and
owns the maintenance receipt. This module changes a single pinned object at a time.
"""

from __future__ import annotations

import ctypes
import re
import stat
import struct
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path, PureWindowsPath
from typing import Any, Literal

from .types import RootBinding, relative_location

Access = Literal["identity", "inspect", "list", "attest", "maintain", "remove"]
Capability = Literal["count", "read", "delete"]

_ATTR = 0x80
_READ_CONTROL = 0x20000
_WRITE_DAC = 0x40000
_SYNCHRONIZE = 0x100000
_SYNCHRONOUS_IO_NONALERT = 0x20
_OPEN_FLAGS = 0x02000000 | 0x00200000  # BACKUP_SEMANTICS | OPEN_REPARSE_POINT
_ACCESS = {
    "identity": _ATTR,
    "inspect": _ATTR | _READ_CONTROL,
    "attest": _ATTR | _READ_CONTROL,
    "list": _ATTR | 1,
    "maintain": _ATTR | _READ_CONTROL | _WRITE_DAC,
    "remove": _ATTR | 0x10000,  # DELETE on the bound object
}
_DWORD = wintypes.DWORD
_PTR = ctypes.c_void_p
_HANDLE = wintypes.HANDLE
_ACL_HEADER = struct.Struct("<BBHHH")
_SD_HEADER = struct.Struct("<BBHIIII")
_LOCAL_ACCOUNT = re.compile(r"S-1-5-21-(?:[0-9]+-){3}[0-9]+|S-1-12-1-(?:[0-9]+-){3}[0-9]+")


class NativeWorkspaceError(ValueError):
    def __init__(self, code: str, *, changed: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.changed = changed


@dataclass(frozen=True)
class ProcessIdentity:
    sid: str
    elevated: bool
    restricted: bool


@dataclass(frozen=True)
class Descriptor:
    owner: str
    group: str
    control: int
    acl_revision: int
    entries: tuple[bytes, ...]


@dataclass
class PinnedObject:
    path: Path
    binding: RootBinding
    directory: bool
    _access: Access
    _handle: int | None

    def _open_handle(self) -> int:
        if self._handle is None:
            raise NativeWorkspaceError("workspace_native_handle_closed")
        return self._handle


class _FileInfo(ctypes.Structure):
    _fields_ = [
        ("attrs", _DWORD),
        ("created", wintypes.FILETIME),
        ("accessed", wintypes.FILETIME),
        ("written", wintypes.FILETIME),
        ("volume", _DWORD),
        ("size_high", _DWORD),
        ("size_low", _DWORD),
        ("links", _DWORD),
        ("index_high", _DWORD),
        ("index_low", _DWORD),
    ]


class _FileId(ctypes.Structure):
    _fields_ = [("volume", ctypes.c_uint64), ("identity", ctypes.c_ubyte * 16)]


class _AbsoluteDescriptor(ctypes.Structure):
    _fields_ = [
        ("revision", ctypes.c_ubyte),
        ("reserved", ctypes.c_ubyte),
        ("control", wintypes.WORD),
        ("owner", _PTR),
        ("group", _PTR),
        ("sacl", _PTR),
        ("dacl", _PTR),
    ]


class _UnicodeString(ctypes.Structure):
    _fields_ = [("length", wintypes.WORD), ("capacity", wintypes.WORD), ("buffer", _PTR)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("length", _DWORD),
        ("directory", _HANDLE),
        ("name", ctypes.POINTER(_UnicodeString)),
        ("flags", _DWORD),
        ("descriptor", _PTR),
        ("quality", _PTR),
    ]


class _IoStatus(ctypes.Structure):
    _fields_ = [("status", _PTR), ("information", ctypes.c_size_t)]


def _bind(library: Any, name: str, result: Any, *arguments: Any) -> Any:
    call = getattr(library, name)
    call.argtypes, call.restype = arguments, result
    return call


class _Windows:
    def __init__(self) -> None:
        if sys.platform != "win32":
            raise NativeWorkspaceError("workspace_native_unsupported")
        kernel, advapi, nt = (
            ctypes.WinDLL(name, use_last_error=True) for name in ("kernel32", "advapi32", "ntdll")
        )
        by_dword = ctypes.POINTER(_DWORD)
        self.open = _bind(
            kernel,
            "CreateFileW",
            _HANDLE,
            wintypes.LPCWSTR,
            _DWORD,
            _DWORD,
            _PTR,
            _DWORD,
            _DWORD,
            _HANDLE,
        )
        self.close = _bind(kernel, "CloseHandle", wintypes.BOOL, _HANDLE)
        self.set_file_info = _bind(
            kernel, "SetFileInformationByHandle", wintypes.BOOL, _HANDLE, ctypes.c_int, _PTR, _DWORD
        )
        self.relative_open = _bind(
            nt,
            "NtOpenFile",
            ctypes.c_int32,
            ctypes.POINTER(_HANDLE),
            _DWORD,
            ctypes.POINTER(_ObjectAttributes),
            ctypes.POINTER(_IoStatus),
            _DWORD,
            _DWORD,
        )
        self.file_type = _bind(kernel, "GetFileType", _DWORD, _HANDLE)
        self.info = _bind(
            kernel, "GetFileInformationByHandle", wintypes.BOOL, _HANDLE, ctypes.POINTER(_FileInfo)
        )
        self.file_id = _bind(
            kernel,
            "GetFileInformationByHandleEx",
            wintypes.BOOL,
            _HANDLE,
            ctypes.c_int,
            _PTR,
            _DWORD,
        )
        self.current_process = _bind(kernel, "GetCurrentProcess", _HANDLE)
        self.open_token = _bind(
            advapi, "OpenProcessToken", wintypes.BOOL, _HANDLE, _DWORD, ctypes.POINTER(_HANDLE)
        )
        self.token_info = _bind(
            advapi,
            "GetTokenInformation",
            wintypes.BOOL,
            _HANDLE,
            ctypes.c_int,
            _PTR,
            _DWORD,
            by_dword,
        )
        self.restricted = _bind(advapi, "IsTokenRestricted", wintypes.BOOL, _HANDLE)
        self.sid_length = _bind(advapi, "GetLengthSid", _DWORD, _PTR)
        self.query = _bind(
            nt, "NtQuerySecurityObject", ctypes.c_int32, _HANDLE, _DWORD, _PTR, _DWORD, by_dword
        )
        self.set = _bind(nt, "NtSetSecurityObject", ctypes.c_int32, _HANDLE, _DWORD, _PTR)
        self.nt_error = _bind(nt, "RtlNtStatusToDosError", _DWORD, ctypes.c_int32)
        self.init_sd = _bind(advapi, "InitializeSecurityDescriptor", wintypes.BOOL, _PTR, _DWORD)
        self.set_dacl = _bind(
            advapi,
            "SetSecurityDescriptorDacl",
            wintypes.BOOL,
            _PTR,
            wintypes.BOOL,
            _PTR,
            wintypes.BOOL,
        )
        self.set_control = _bind(
            advapi,
            "SetSecurityDescriptorControl",
            wintypes.BOOL,
            _PTR,
            wintypes.WORD,
            wintypes.WORD,
        )
        self.valid_acl = _bind(advapi, "IsValidAcl", wintypes.BOOL, _PTR)


@cache
def _win() -> _Windows:
    return _Windows()


def _check(success: Any) -> None:
    if not success:
        if sys.platform != "win32":
            raise NativeWorkspaceError("workspace_native_unsupported")
        raise ctypes.WinError(ctypes.get_last_error())


def _nt_success(status: int) -> None:
    if status < 0:
        if sys.platform != "win32":
            raise NativeWorkspaceError("workspace_native_unsupported")
        raise ctypes.WinError(_win().nt_error(status))


def _sid_text(data: bytes, offset: int = 0) -> str:
    if not 0 <= offset <= len(data) - 8:
        raise NativeWorkspaceError("workspace_invalid_sid")
    revision, count = data[offset : offset + 2]
    if revision != 1 or not 1 <= count <= 15 or offset + 8 + count * 4 > len(data):
        raise NativeWorkspaceError("workspace_invalid_sid")
    authority = int.from_bytes(data[offset + 2 : offset + 8], "big")
    parts = struct.unpack_from(f"<{count}I", data, offset + 8)
    return "-".join(("S", "1", str(authority), *(str(part) for part in parts)))


def _account_bytes(sid: str) -> bytes:
    if not _LOCAL_ACCOUNT.fullmatch(sid):
        raise NativeWorkspaceError("workspace_invalid_host_identity")
    parts = [int(part) for part in sid.split("-")[2:]]
    if any(part > 0xFFFFFFFF for part in parts[1:]):
        raise NativeWorkspaceError("workspace_invalid_host_identity")
    return (
        bytes((1, len(parts) - 1))
        + parts[0].to_bytes(6, "big")
        + struct.pack(f"<{len(parts) - 1}I", *parts[1:])
    )


def current_identity() -> ProcessIdentity:
    win = _win()
    token = _HANDLE()
    _check(win.open_token(win.current_process(), 0x0008, ctypes.byref(token)))  # TOKEN_QUERY
    try:
        # TOKEN_USER has one SID_AND_ATTRIBUTES and a SID of at most 68 bytes.
        buffer = ctypes.create_string_buffer(256)
        used, elevated = _DWORD(), _DWORD()
        _check(win.token_info(token, 1, buffer, len(buffer), ctypes.byref(used)))
        pointer = _PTR.from_buffer(buffer).value
        if pointer is None:
            raise NativeWorkspaceError("workspace_invalid_identity")
        sid = _sid_text(ctypes.string_at(pointer, win.sid_length(pointer)))
        _check(
            win.token_info(
                token, 20, ctypes.byref(elevated), ctypes.sizeof(elevated), ctypes.byref(used)
            )
        )
        return ProcessIdentity(sid, bool(elevated.value), bool(win.restricted(token)))
    finally:
        win.close(token)


def _local_path(path: Path) -> None:
    if not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive):
        raise NativeWorkspaceError("workspace_not_local_path")
    if any(
        part in {".", ".."}
        or part.endswith((" ", "."))
        or ":" in part
        or PureWindowsPath(part).is_reserved()
        or any(ord(char) < 32 for char in part)
        for part in path.parts[1:]
    ):
        raise NativeWorkspaceError("workspace_unsafe_path")


def _binding(handle: int, directory: bool) -> RootBinding:
    win = _win()
    info, identity = _FileInfo(), _FileId()
    _check(win.info(handle, ctypes.byref(info)))
    if (
        win.file_type(handle) != 1
        or info.attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or bool(info.attrs & stat.FILE_ATTRIBUTE_DIRECTORY) != directory
        or (not directory and info.links != 1)
    ):
        raise NativeWorkspaceError("workspace_unsafe_object")
    _check(win.file_id(handle, 18, ctypes.byref(identity), ctypes.sizeof(identity)))
    return RootBinding(identity.volume, bytes(identity.identity).hex())


def directory_entries(
    directory: PinnedObject, check_time: Callable[[], None]
) -> Iterator[tuple[str, bool, RootBinding]]:
    """Enumerate names, attributes and 128-bit file IDs from this directory handle."""
    if sys.platform != "win32":
        raise NativeWorkspaceError("workspace_native_unsupported")
    win = _win()
    buffer = ctypes.create_string_buffer(64 * 1024)
    info_class = 20  # FileIdExtdDirectoryRestartInfo; subsequent reads continue at the cursor.
    while True:
        check_time()
        if not win.file_id(directory._open_handle(), info_class, buffer, len(buffer)):
            error = ctypes.get_last_error()
            if error == 18:  # ERROR_NO_MORE_FILES
                return
            raise ctypes.WinError(error)
        info_class = 19  # FileIdExtdDirectoryInfo
        raw = buffer.raw
        pos = 0
        while True:
            if pos + 88 > len(raw):
                raise NativeWorkspaceError("workspace_directory_record_invalid")
            next_offset = struct.unpack_from("<I", raw, pos)[0]
            attributes, name_size = struct.unpack_from("<II", raw, pos + 56)
            end = pos + next_offset if next_offset else len(raw)
            if (
                end > len(raw)
                or end < pos + 88
                or name_size == 0
                or name_size % 2
                or pos + 88 + name_size > end
            ):
                raise NativeWorkspaceError("workspace_directory_record_invalid")
            file_id = raw[pos + 72 : pos + 88].hex()
            name = raw[pos + 88 : pos + 88 + name_size].decode("utf-16-le")
            if name not in {".", ".."}:
                # NT enumeration returns one component. Refuse ambiguous names
                # before they enter either the receipt or another file open.
                if "/" in name or "\\" in name:
                    raise NativeWorkspaceError("workspace_unsafe_path")
                relative_location(name)
                if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise NativeWorkspaceError("workspace_unsafe_object")
                yield (
                    name,
                    bool(attributes & stat.FILE_ATTRIBUTE_DIRECTORY),
                    RootBinding(directory.binding.volume, file_id),
                )
            if not next_offset:
                break
            pos = end


def named_binding(parent: PinnedObject, name: str, *, directory: bool) -> RootBinding:
    """Observe one direct child from its pinned parent without opening the child's data."""
    if relative_location(name) == "." or "/" in name:
        raise NativeWorkspaceError("workspace_unsafe_path")
    deadline = time.monotonic() + 5

    def check_time() -> None:
        if time.monotonic() >= deadline:
            raise NativeWorkspaceError("workspace_maintenance_limit")

    with pin_relative(parent, ".", directory=True, access="list") as listing:
        for count, (child, is_dir, identity) in enumerate(directory_entries(listing, check_time)):
            if count >= 4096:
                raise NativeWorkspaceError("workspace_maintenance_limit")
            if child == name:
                if directory != is_dir:
                    raise NativeWorkspaceError("workspace_object_changed")
                return identity
    raise FileNotFoundError(name)


def verify_file_attributes(parent: PinnedObject, name: str, expected: RootBinding) -> None:
    """Probe only the attribute right needed before cleanup of a listed file.

    A metadata-only open does not exclude replacement. Do not return this as
    a pin. The caller must open and validate a fresh DELETE handle for removal.
    """
    if not parent.directory or relative_location(name) == "." or "/" in name:
        raise NativeWorkspaceError("workspace_unsafe_path")
    handle = _open_child(parent, name, _ATTR, 3, synchronous=False)
    try:
        if _binding(handle, False) != expected:
            raise NativeWorkspaceError("workspace_object_changed")
    finally:
        _win().close(handle)


def _open_child(
    parent: PinnedObject, name: str, rights: int, share: int, *, synchronous: bool
) -> int:
    # Name is a single already validated component relative to the bound
    # directory handle. Do not resolve the full ancestor chain a second time.
    encoded = name.encode("utf-16-le")
    if len(encoded) > 0xFFFC:
        raise NativeWorkspaceError("workspace_unsafe_path")
    buffer = ctypes.create_string_buffer(encoded + b"\0\0")
    text = _UnicodeString(len(encoded), len(encoded) + 2, ctypes.addressof(buffer))
    attributes = _ObjectAttributes(
        ctypes.sizeof(_ObjectAttributes),
        parent._open_handle(),
        ctypes.pointer(text),
        0x1040,
        None,
        None,  # OBJ_DONT_REPARSE | OBJ_CASE_INSENSITIVE
    )
    handle, io = _HANDLE(), _IoStatus()
    options = 0x00200000 | (_SYNCHRONOUS_IO_NONALERT if synchronous else 0)
    status = _win().relative_open(
        ctypes.byref(handle), rights, ctypes.byref(attributes), ctypes.byref(io), share, options
    )
    if status & 0xFFFFFFFF == 0xC000050B:  # STATUS_REPARSE_POINT_ENCOUNTERED
        raise NativeWorkspaceError("workspace_unsafe_object")
    _nt_success(status)
    if handle.value is None:
        raise NativeWorkspaceError("workspace_native_invalid_handle")
    return int(handle.value)


@contextmanager
def _pin(
    path: Path, *, directory: bool, access: Access, parent: PinnedObject | None = None
) -> Iterator[PinnedObject]:
    win = _win()
    _local_path(path)
    # Windows excludes metadata-only opens from share checking. File data read
    # or directory traverse makes withholding FILE_SHARE_DELETE effective.
    if access == "remove":
        # DELETE participates in share checking. Removing a file needs no read
        # of its contents. Directories require enumeration and descent.
        rights = _ACCESS[access] | (0x21 if directory else 0)
        share = 0
    else:
        rights = _ACCESS[access] | (0x20 if directory else 0x01)
        share = 1 if access in {"maintain", "attest"} else 3
    # GetFileInformationByHandleEx directory enumeration expects completion before
    # its caller returns. Relative opens do not inherit CreateFileW's synchronous
    # default; give only handles used for enumeration the matching mode and access.
    synchronous = directory and access in {"list", "remove"}
    if synchronous:
        rights |= _SYNCHRONIZE
    if parent is None or parent.path == path:
        # The root's ancestor handles remain live. Opening the root with
        # different access is followed by a full binding comparison before use.
        handle = win.open(str(path), rights, share, None, 3, _OPEN_FLAGS, None)
    else:
        handle = _open_child(parent, path.name, rights, share, synchronous=synchronous)
    if handle == _PTR(-1).value:
        _check(False)
    pinned = None
    try:
        pinned = PinnedObject(path, _binding(handle, directory), directory, access, handle)
        yield pinned
    finally:
        if pinned is not None:
            pinned._handle = None
        win.close(handle)


@contextmanager
def pin_root(path: Path, *, expected: RootBinding | None = None) -> Iterator[PinnedObject]:
    """Hold every existing directory from the local volume to the trusted root."""
    _win()
    _local_path(path)
    with ExitStack() as stack:
        root = stack.enter_context(_pin(Path(path.anchor), directory=True, access="identity"))
        for component in path.parts[1:]:
            root = stack.enter_context(
                _pin(root.path / component, directory=True, access="identity", parent=root)
            )
        if expected is not None and expected != root.binding:
            raise NativeWorkspaceError("workspace_object_changed")
        yield root


@contextmanager
def open_bound_root(path: Path, expected: RootBinding) -> Iterator[PinnedObject]:
    """Worker side: the host must retain pin_root for the entire worker lifetime."""
    with _pin(path, directory=True, access="identity") as root:
        if expected != root.binding:
            raise NativeWorkspaceError("workspace_object_changed")
        yield root


@contextmanager
def pin_relative(
    root: PinnedObject, relative: str, *, directory: bool, access: Access = "identity"
) -> Iterator[PinnedObject]:
    """Open the target and keep its previously validated ancestor handles live."""
    root._open_handle()
    if not root.directory:
        raise NativeWorkspaceError("workspace_root_not_directory")
    path = root.path / relative_location(relative)
    with ExitStack() as stack:
        parent = root
        for part in path.relative_to(root.path).parts[:-1]:
            parent = stack.enter_context(
                _pin(parent.path / part, directory=True, access="identity", parent=parent)
            )
        target = stack.enter_context(_pin(path, directory=directory, access=access, parent=parent))
        if relative == "." and target.binding != root.binding:
            raise NativeWorkspaceError("workspace_object_changed")
        yield target


def read_descriptor(obj: PinnedObject) -> Descriptor:
    """Read raw owner, group and DACL in one native query of the held object."""
    buffer, used = ctypes.create_string_buffer(128 * 1024), _DWORD()
    _nt_success(_win().query(obj._open_handle(), 7, buffer, len(buffer), ctypes.byref(used)))
    if not _SD_HEADER.size <= used.value <= len(buffer):
        raise NativeWorkspaceError("workspace_invalid_descriptor")
    raw = buffer.raw[: used.value]
    rev, _, control, owner, group, _, dacl = _SD_HEADER.unpack_from(raw)
    if (
        rev != 1
        or not control & 0x8000
        or not control & 4
        or not _SD_HEADER.size <= dacl <= len(raw) - 8
    ):
        raise NativeWorkspaceError("workspace_unsupported_descriptor")
    acl_rev, _, size, count, _ = _ACL_HEADER.unpack_from(raw, dacl)
    end = dacl + size
    if size < 8 or end > len(raw):
        raise NativeWorkspaceError("workspace_invalid_acl")
    entries = []
    pos = dacl + 8
    for _ in range(count):
        if pos + 4 > end:
            raise NativeWorkspaceError("workspace_invalid_ace")
        length = struct.unpack_from("<H", raw, pos + 2)[0]
        if length < 4 or pos + length > end:
            raise NativeWorkspaceError("workspace_invalid_ace")
        entries.append(raw[pos : pos + length])
        pos += length
    return Descriptor(
        _sid_text(raw, owner), _sid_text(raw, group), control, acl_rev, tuple(entries)
    )


def _mask(capability: Capability, directory: bool) -> int:
    if capability == "delete":
        return 0x10000  # DELETE on the bound object only
    if capability in {"read", "count"} and directory:
        return 0x100000 | _ATTR | 0x20 | 0x01  # sync, attributes, traverse and list
    if capability == "count":
        return _ATTR
    if capability == "read":
        return 0x120089  # mapped FILE_GENERIC_READ
    raise NativeWorkspaceError("workspace_unknown_capability")


def _entries_with_grant(entries: tuple[bytes, ...], sid: bytes, mask: int) -> tuple[bytes, ...]:
    # Unsupported and conditional ACEs require a separately qualified policy.
    # In particular, never insert an allow that would supersede an existing deny.
    if any(entry[0] != 0 or len(entry) < 16 for entry in entries):
        raise NativeWorkspaceError("workspace_unsupported_acl")
    if any(
        not entry[1] & 0x08
        and entry[8:] == sid
        and struct.unpack_from("<I", entry, 4)[0] & mask == mask
        for entry in entries
    ):
        return entries
    index = next((i for i, entry in enumerate(entries) if entry[1] & 0x10), len(entries))
    allow = struct.pack("<BBHI", 0, 0, 8 + len(sid), mask) + sid
    return (*entries[:index], allow, *entries[index:])


def grant_host_access(
    obj: PinnedObject,
    *,
    expected: RootBinding,
    original_actor_sid: str,
    host_sid: str,
    capability: Capability,
) -> bool:
    """Apply one verified, object-only grant while the caller owns exclusive maintenance."""
    if obj._access != "maintain":
        raise NativeWorkspaceError("workspace_maintenance_handle_required")
    actor = current_identity()
    if actor.elevated or actor.sid != original_actor_sid:
        raise NativeWorkspaceError("workspace_actor_mismatch")
    handle = obj._open_handle()
    if obj.binding != expected or _binding(handle, obj.directory) != expected:
        raise NativeWorkspaceError("workspace_object_changed")
    before = read_descriptor(obj)
    if before.owner != original_actor_sid:
        raise NativeWorkspaceError("workspace_owner_mismatch")
    entries = _entries_with_grant(
        before.entries, _account_bytes(host_sid), _mask(capability, obj.directory)
    )
    if entries == before.entries:
        return False
    size = 8 + sum(map(len, entries))
    if size > 0xFFFF:
        raise NativeWorkspaceError("workspace_acl_too_large")
    if before.control & 0x0100:
        # This request bit is consumed by the Windows security manager; an
        # existing pending inheritance request cannot be reproduced exactly.
        raise NativeWorkspaceError("workspace_unsupported_descriptor")
    win = _win()
    acl = ctypes.create_string_buffer(
        _ACL_HEADER.pack(before.acl_revision, 0, size, len(entries), 0) + b"".join(entries)
    )
    _check(win.valid_acl(acl))
    descriptor = _AbsoluteDescriptor()
    _check(win.init_sd(ctypes.byref(descriptor), 1))
    _check(win.set_dacl(ctypes.byref(descriptor), True, acl, bool(before.control & 8)))
    inheritance_bits = 0x1500  # PROTECTED, AUTO_INHERITED, AUTO_INHERIT_REQ
    control = before.control & inheritance_bits
    if control & 0x0400:
        # NtSetSecurityObject retains SE_DACL_AUTO_INHERITED only when the
        # incoming descriptor also requests it; the request bit is consumed.
        control |= 0x0100
    _check(win.set_control(ctypes.byref(descriptor), inheritance_bits, control))
    if _binding(handle, obj.directory) != expected or read_descriptor(obj) != before:
        raise NativeWorkspaceError("workspace_object_changed")
    _nt_success(win.set(handle, 4, ctypes.byref(descriptor)))  # DACL_SECURITY_INFORMATION only
    try:
        if _binding(handle, obj.directory) != expected or read_descriptor(obj) != replace(
            before, entries=entries
        ):
            raise NativeWorkspaceError("workspace_grant_verification_failed", changed=True)
    except (OSError, ValueError) as error:
        raise NativeWorkspaceError("workspace_grant_verification_failed", changed=True) from error
    return True
