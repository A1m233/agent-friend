"""Session-scoped managed command workspace paths."""

from __future__ import annotations

import hashlib
import stat
from collections.abc import Callable
from pathlib import Path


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


def session_workspace_path(root: Path, session_id: str) -> Path:
    """Map an opaque logical session id to one stable, portable child directory."""

    if not session_id:
        raise ValueError("session_id 不能为空")
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return root.resolve() / f"session-{digest}"
