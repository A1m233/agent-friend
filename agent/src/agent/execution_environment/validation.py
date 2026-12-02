"""Reuse verified payload digests across provider instances in the same installation."""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import hmac
import json
import os
import secrets
import stat
import struct
import sys
import tempfile
from collections.abc import Mapping
from functools import cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import BinaryIO

from .filesystem import filesystem_path
from .models import ManagedEnvironmentError


def _invalid() -> ManagedEnvironmentError:
    return ManagedEnvironmentError(
        "managed_environment_unavailable", "受管 Python payload 缺失或完整性校验失败。"
    )


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _cache_paths_are_local(directory: Path) -> bool:
    # data_root was canonicalized at provider construction. Reject redirected
    # cache paths before reading the key, creating a temporary, or publishing.
    return not any(
        path.is_symlink() or path.is_junction()
        for path in (directory, directory / "receipt.key", directory / "verified.json")
    )


def _key(directory: Path) -> bytes:
    if not _cache_paths_are_local(directory):
        raise ValueError("redirected validation receipt")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "receipt.key"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        with path.open("rb") as stream:
            key = stream.read(33)
        if len(key) != 32:
            raise ValueError("invalid local receipt key") from None
        return key
    with os.fdopen(fd, "wb") as stream:
        key = secrets.token_bytes(32)
        stream.write(key)
    return key


def _previous(directory: Path, identity: str) -> tuple[bytes, dict[str, object]]:
    # Receipts and their key are outside all roots granted to command processes.
    try:
        key = _key(directory)
    except (OSError, ValueError):
        return b"", {}
    try:
        with (directory / "verified.json").open("rb") as stream:
            encoded = stream.read(8 * 1024 * 1024 + 1)
        tag, body = encoded.split(b"\n", 1)
        if len(encoded) <= 8 * 1024 * 1024 and hmac.compare_digest(
            tag, hmac.digest(key, body, "sha256").hex().encode("ascii")
        ):
            record = json.loads(body)
            if record["identity"] == identity and isinstance(record["files"], dict):
                return key, record["files"]
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return key, {}


def _save(directory: Path, key: bytes, identity: str, files: dict[str, object]) -> None:
    if not _cache_paths_are_local(directory):
        return
    body = _json_bytes({"identity": identity, "files": files})
    encoded = hmac.digest(key, body, "sha256").hex().encode("ascii") + b"\n" + body
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(encoded)
            stream.close()
            os.replace(temporary, directory / "verified.json")
        finally:
            temporary.unlink(missing_ok=True)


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


def _fingerprint(stream: BinaryIO) -> list[int] | None:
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


def _hashed(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def _payload_path(root: Path, relative: str, checked_dirs: set[Path]) -> Path:
    # The signed inventory always uses portable forward-slash relative paths.
    parts = PurePosixPath(relative).parts
    if (
        not parts
        or parts[0] == "/"
        or "\\" in relative
        or ":" in relative
        or ".." in parts
        or PureWindowsPath(relative).drive
    ):
        raise _invalid()
    directory = root
    for component in parts[:-1]:
        directory = directory / component
        if directory not in checked_dirs:
            if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
                raise _invalid()
            checked_dirs.add(directory)
    path = directory / parts[-1]
    state = path.lstat()
    if not stat.S_ISREG(state.st_mode) or getattr(state, "st_file_attributes", 0) & 0x400:
        raise _invalid()
    return path


def _validate_identity(root: Path, manifest: Mapping[str, object], expected: str) -> None:
    """Check the package inventory's identity before consulting a local verification receipt."""
    try:
        lock = json.loads(_payload_path(root, "vendor-lock.json", set()).read_bytes())
        identity = {
            "provider": lock["provider"],
            "runtimeVersion": lock["runtime_version"],
            "platform": lock["platform"],
            "architecture": lock["architecture"],
            "pythonArchiveSha256": lock["python"]["sha256"],
            "uvArchiveSha256": lock["uv"]["sha256"],
            "files": manifest["files"],
        }
        if "baselineInBase" in manifest:
            if manifest["baselineInBase"] is not True:
                raise _invalid()
            identity["baselineInBase"] = True
        fields = ("provider", "runtimeVersion", "platform", "architecture")
        if any(identity[name] != manifest.get(name) for name in fields):
            raise _invalid()
        if manifest.get("baselineRequirements", []) != lock.get("baseline_requirements", []):
            raise _invalid()
        # Canonical inventory serialization used by the packaged vendor lock.
        body = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if hashlib.sha256((body + "\n").encode("utf-8")).hexdigest() != expected:
            raise _invalid()
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise _invalid() from exc


def _check_inventory(root: Path, files: set[str]) -> None:
    pending = [(root, "")]
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as contents:
            for item in contents:
                name = prefix + item.name
                if item.is_symlink() or (sys.platform == "win32" and item.is_junction()):
                    raise _invalid()
                if item.is_dir(follow_symlinks=False):
                    pending.append((directory / item.name, name + "/"))
                elif name not in files and name != "identity.json":
                    # Extra modules and .pth files must never enter an immutable base.
                    raise _invalid()


def verify_files(
    root: Path,
    manifest: Mapping[str, object],
    provider_identity: str,
    cache_directory: Path,
) -> tuple[int, int]:
    """Check all members. Hash newly observed bytes before publishing a complete receipt."""
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries:
        raise _invalid()
    # Providers opened via from_runtime always carry a packaged identity. Direct
    # construction also supports a minimal file inventory (e.g. source fixtures).
    if "identity" in manifest:
        if manifest["identity"] != provider_identity:
            raise _invalid()
        if (
            manifest.get("baseExecutable") != "base/python.exe"
            or manifest.get("uvExecutable") != "bin/uv.exe"
        ):
            raise _invalid()
        _validate_identity(root, manifest, provider_identity)
    identity = hashlib.sha256(
        _json_bytes([1, str(root.resolve()), provider_identity, manifest])
    ).hexdigest()
    key, previous = _previous(cache_directory, identity)
    files: dict[str, object] = {}
    checked_dirs: set[Path] = set()
    hashed = 0
    for entry in entries:
        if not isinstance(entry, dict):
            raise _invalid()
        relative, expected = entry.get("path"), entry.get("sha256")
        if not isinstance(relative, str) or not isinstance(expected, str) or relative in files:
            raise _invalid()
        try:
            path = _payload_path(filesystem_path(root), relative, checked_dirs)
            with path.open("rb") as stream:
                before = _fingerprint(stream)
                if before is None or before != previous.get(relative):
                    initial = os.fstat(stream.fileno())
                    if _hashed(stream) != expected:
                        raise _invalid()
                    final = os.fstat(stream.fileno())
                    if (
                        initial.st_size != final.st_size
                        or initial.st_mtime_ns != final.st_mtime_ns
                        or initial.st_ctime_ns != final.st_ctime_ns
                        or not os.path.samestat(initial, final)
                    ):
                        raise _invalid()
                    hashed += 1
                if before != _fingerprint(stream):
                    raise _invalid()
                files[relative] = before
        except OSError as exc:
            raise _invalid() from exc
    if "identity" in manifest:
        try:
            _check_inventory(filesystem_path(root), set(files))
        except OSError as exc:
            raise _invalid() from exc
    if key and files != previous:
        # Read-only stores can still validate every byte without a receipt.
        with contextlib.suppress(OSError):
            _save(cache_directory, key, identity, files)
    return hashed, len(entries) - hashed
