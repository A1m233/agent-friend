"""Bounded, metadata-only accounting; never uses a partial scan to admit a write."""

from __future__ import annotations

import errno
import os
import stat
import time
from pathlib import Path

from .types import AccessFailure, FailureKind, Usage, relative_location

MAX_SESSION_WORKSPACE_FILES = 2_000
MAX_SESSION_WORKSPACE_FILE_BYTES = 100 * 1024 * 1024
MAX_SESSION_WORKSPACE_BYTES = 1024 * 1024 * 1024


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns)


def scan_usage(
    root: Path,
    *,
    added_bytes: int = 0,
    added_files: int = 0,
    replacing: Path | None = None,
    max_file_bytes: int = MAX_SESSION_WORKSPACE_FILE_BYTES,
    max_bytes: int = MAX_SESSION_WORKSPACE_BYTES,
    max_files: int = MAX_SESSION_WORKSPACE_FILES,
    max_entries: int = 8192,
    max_depth: int = 96,
    timeout_seconds: float = 10.0,
) -> Usage:
    """Inspect an existing root. No symlink resolution, file reads or directory creation.

    A stable, complete observation is still a preflight, not a running OS quota.
    Callers coordinate writes and use pinned handles for any subsequent mutation.
    """
    if min(added_bytes, added_files, max_file_bytes, max_bytes, max_files) < 0:
        raise ValueError("negative workspace usage")
    if max_entries < 1 or max_depth < 1 or not 0 < timeout_seconds < float("inf"):
        raise ValueError("invalid workspace scan budget")
    root = root.absolute()
    if ".." in root.parts:
        raise ValueError("noncanonical workspace root")
    if replacing is not None:
        replacing = replacing.absolute()
        if replacing == root or not replacing.is_relative_to(root) or ".." in replacing.parts:
            raise ValueError("replacement must be inside the workspace")
    files, total = added_files, added_bytes
    limit_exceeded = added_bytes > min(max_file_bytes, max_bytes) or files > max_files

    deadline = time.monotonic() + timeout_seconds
    stamps: dict[Path, tuple[int, ...]] = {}
    path = root

    def unknown(kind: FailureKind, exc: OSError | None = None) -> Usage:
        try:
            relative = relative_location(path.relative_to(root).as_posix())
        except ValueError:
            relative = None
        return Usage(
            "unknown",
            files,
            total,
            AccessFailure(
                kind, relative, getattr(exc, "winerror", None), exc.errno if exc else None
            ),
            limit_exceeded=limit_exceeded,
        )

    try:
        for path in reversed(root.parents):
            if _is_link(path.lstat()):
                return unknown("unsafe_path")
        path = root
        root_stat = root.lstat()
        if _is_link(root_stat) or not stat.S_ISDIR(root_stat.st_mode):
            return unknown("unsafe_path")
        stamps[root] = _stamp(root_stat)
        pending = [(root, 0)]
        while pending:
            path, depth = pending.pop()
            if depth > max_depth or time.monotonic() >= deadline:
                return unknown("scan_limit")
            directory = path
            if stamps[path] != _stamp(path.lstat()):
                return unknown("changed")
            with os.scandir(directory) as entries:
                for entry in entries:
                    path = directory / entry.name
                    if len(stamps) > max_entries or time.monotonic() >= deadline:
                        return unknown("scan_limit")
                    info = path.lstat()
                    if _is_link(info):
                        return unknown("unsafe_path")
                    stamps[path] = _stamp(info)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append((path, depth + 1))
                    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        return unknown("unsafe_path")
                    elif path != replacing:
                        files += 1
                        total += info.st_size
                        if info.st_size > max_file_bytes or files > max_files or total > max_bytes:
                            limit_exceeded = True
                    # scandir itself can fail on the next item.
                    path = directory
        for path, stamp in stamps.items():
            if time.monotonic() >= deadline:
                return unknown("scan_limit")
            if stamp != _stamp(path.lstat()):
                return unknown("changed")
    except OSError as exc:
        if isinstance(exc, PermissionError) or exc.errno in {errno.EACCES, errno.EPERM}:
            return unknown("access_denied", exc)
        if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            return unknown("changed", exc)
        return unknown("io_error", exc)
    return Usage(
        "exceeded" if limit_exceeded else "compliant", files, total, limit_exceeded=limit_exceeded
    )
