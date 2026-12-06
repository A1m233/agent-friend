"""Session-scoped managed command workspace paths."""

from __future__ import annotations

import hashlib
import stat
from collections.abc import Callable
from pathlib import Path

MAX_SESSION_WORKSPACE_FILES = 2_000
MAX_SESSION_WORKSPACE_FILE_BYTES = 100 * 1024 * 1024
MAX_SESSION_WORKSPACE_BYTES = 1024 * 1024 * 1024


def remove_readonly_file(function: Callable[..., object], path: str, exc: BaseException) -> None:
    """rmtree onexc callback: only retry an unlinked, read-only regular file."""
    candidate = Path(path)
    reject_linked_path(candidate)
    info = candidate.stat()
    if not isinstance(exc, PermissionError) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise exc
    candidate.chmod(stat.S_IREAD | stat.S_IWRITE)
    function(path)


def reject_linked_path(path: Path) -> None:
    """Reject links/reparse points in an existing path's ancestry, without following them."""
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("session_workspace_unsafe_path")


def check_workspace_budget(
    root: Path,
    *,
    added_bytes: int = 0,
    added_files: int = 0,
    replacing: Path | None = None,
    max_file_bytes: int = MAX_SESSION_WORKSPACE_FILE_BYTES,
    max_bytes: int = MAX_SESSION_WORKSPACE_BYTES,
    max_files: int = MAX_SESSION_WORKSPACE_FILES,
) -> None:
    """Compatibility entry; the public workspace owner performs one usage check."""
    from ..session_workspaces.usage import scan_usage

    usage = scan_usage(
        root,
        added_bytes=added_bytes,
        added_files=added_files,
        replacing=replacing,
        max_file_bytes=max_file_bytes,
        max_bytes=max_bytes,
        max_files=max_files,
    )
    if usage.status == "compliant":
        return
    if usage.status == "exceeded":
        raise ValueError("session_workspace_quota_exceeded")
    failure = usage.failure
    if failure is not None and failure.kind == "unsafe_path":
        raise ValueError("session_workspace_unsafe_path")
    path = str(root / failure.relative_path) if failure and failure.relative_path else str(root)
    if failure is not None and failure.kind == "access_denied":
        raise PermissionError(failure.errno or 13, "workspace usage is incomplete", path)
    if failure is not None and failure.kind == "changed":
        raise FileNotFoundError(failure.errno or 2, "workspace changed during inspection", path)
    raise OSError(failure.errno if failure else 5, "workspace usage is incomplete", path)


def session_workspace_path(root: Path, session_id: str) -> Path:
    """Map an opaque logical session id to one stable, portable child directory."""

    if not session_id:
        raise ValueError("session_id 不能为空")
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return root.resolve() / f"session-{digest}"
