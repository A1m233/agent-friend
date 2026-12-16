"""Narrow output capability for the bundled screenshot entry."""

from __future__ import annotations

import os
import re
import stat
from contextlib import suppress
from pathlib import Path

from ..session_workspaces.manager import WorkspaceScope, _pin_directory
from ..tool_runtime.context import ToolRunContext
from .models import CommandApprovalDetails
from .runtime import CommandRuntimeError
from .workspace import reject_linked_path

SCREENSHOT_OUTPUT_ENV = "AGENT_FRIEND_SCREENSHOT_OUTPUT_DIR"
DirectoryIdentity = tuple[int, int, int]


def _directory_identity(directory: Path) -> DirectoryIdentity:
    reject_linked_path(directory)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise ValueError("session_workspace_unsafe_path")
    return info.st_dev, info.st_ino, info.st_mode


def create_screenshot_output(scope: WorkspaceScope, directory: Path) -> DirectoryIdentity:
    """Create the dedicated leaf inside an authorized workspace publication."""
    outputs = scope.path / "outputs"
    if directory.parent != outputs or not re.fullmatch(r"screenshot-[0-9a-f]{32}", directory.name):
        raise ValueError("session_workspace_unsafe_path")
    with _pin_directory(scope.path, scope.binding) as root:
        if root.fd is None:
            # On Windows the pins prevent the workspace and output parent from moving.
            outputs.mkdir(exist_ok=True)
            with _pin_directory(outputs):
                directory.mkdir()
                return _directory_identity(directory)
        with suppress(FileExistsError):
            os.mkdir(outputs.name, mode=0o700, dir_fd=root.fd)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW  # type: ignore[attr-defined]
        parent = os.open(outputs.name, flags, dir_fd=root.fd)
        try:
            os.mkdir(directory.name, mode=0o700, dir_fd=parent)
            info = os.stat(directory.name, dir_fd=parent, follow_symlinks=False)
            identity = _directory_identity(directory)
            if identity != (info.st_dev, info.st_ino, info.st_mode):
                raise ValueError("session_workspace_unsafe_path")
            return identity
        finally:
            os.close(parent)


def validate_screenshot_roots(roots: tuple[tuple[Path, bool], ...]) -> None:
    """Reject broad ACL propagation for capture; ordinary commands keep their policy."""
    home = Path.home().resolve()
    for path, writable in roots:
        if writable and (path == Path(path.anchor) or path == home or path in home.parents):
            raise CommandRuntimeError(
                "screenshot_write_scope_too_broad",
                "截图不需要整个 home 或磁盘根可写。移除该 additional_roots 项，"
                "默认保存到宿主提供的会话输出目录；成功后用 output_directory 的 "
                "filesystem_scope_id 和图片文件名调用 view_image。指定外部位置只申请实际目录；"
                "宽根中的单个目标文件通过既有文件操作授权另存，不改用无沙箱执行。",
            )


def screenshot_output_scope(
    details: CommandApprovalDetails,
    context: ToolRunContext,
    *,
    expected: DirectoryIdentity | None = None,
) -> dict[str, object]:
    raw = details.environment_overrides.get(SCREENSHOT_OUTPUT_ENV)
    if raw is None:
        return {}
    root = Path(raw)
    try:
        identity = _directory_identity(root)
    except (OSError, ValueError):
        return {}
    if expected is not None and identity != expected:
        return {}
    capability = context.filesystem_authorizations.grant_scope(
        root=root,
        root_kind="directory",
        permissions=frozenset({"read_image"}),
        allow_protected=True,
        source="skill",
        label="本次截图输出",
        managed_screenshot=True,
    )
    context.filesystem_authorizations.bind_grant_validator(
        capability.scope_id, lambda: _directory_identity(root) == identity
    )
    return {
        "output_directory": {
            "filesystem_scope_id": capability.scope_id,
            "permissions": ["read_image"],
            "lifetime": "current_user_turn",
            "instruction": "默认截图在此目录。view_image.path 填脚本输出的图片文件名；"
            "显式保存到外部位置或 temp 时，此 scope 不适用，须取得对应位置的 read_image 授权。",
        }
    }
