"""A screenshot grant belongs to the original output directory in the current turn."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent.command_runtime.models import CommandApprovalDetails
from agent.command_runtime.screenshot_output import (
    SCREENSHOT_OUTPUT_ENV,
    create_screenshot_output,
    screenshot_output_scope,
)
from agent.filesystem import FilesystemError, FilesystemService, ProtectedPathPolicy
from agent.session_workspaces.manager import WorkspaceManager
from agent.tool_runtime.context import ToolRunContext


def _grant(folder: Path, context: ToolRunContext) -> str:
    details = Mock(
        spec=CommandApprovalDetails, environment_overrides={SCREENSHOT_OUTPUT_ENV: str(folder)}
    )
    grant = screenshot_output_scope(details, context)["output_directory"]
    assert isinstance(grant, dict)
    return str(grant["filesystem_scope_id"])


def test_approved_output_is_exclusive_and_cannot_be_rebound_before_grant(tmp_path: Path) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces", tmp_path / "state")
    scope = manager.ensure(manager.plan("s"))
    folder = scope.path / "outputs" / ("screenshot-" + "a" * 32)
    with manager.materialization(scope):
        identity = create_screenshot_output(scope, folder)
        with pytest.raises(FileExistsError):
            create_screenshot_output(scope, folder)
        with pytest.raises(ValueError, match="unsafe_path"):
            create_screenshot_output(scope, tmp_path / folder.name)
    details = Mock(
        spec=CommandApprovalDetails, environment_overrides={SCREENSHOT_OUTPUT_ENV: str(folder)}
    )
    context = ToolRunContext.create("")
    assert "output_directory" in screenshot_output_scope(details, context, expected=identity)
    folder.rename(folder.with_name("old"))
    folder.mkdir()
    assert screenshot_output_scope(details, context, expected=identity) == {}


def test_screenshot_grant_does_not_follow_recreated_directory(tmp_path: Path) -> None:
    context = ToolRunContext.create("")
    folder = tmp_path / "output"
    folder.mkdir()
    scope = _grant(folder, context)
    assert context.filesystem_authorizations.scope(scope) is not None
    folder.rename(tmp_path / "old")
    folder.mkdir()
    assert context.filesystem_authorizations.scope(scope) is None


def test_screenshot_read_rejects_hardlink_to_unrelated_image(tmp_path: Path) -> None:
    context = ToolRunContext.create("")
    folder = tmp_path / "output"
    folder.mkdir()
    scope = _grant(folder, context)
    source = tmp_path / "elsewhere.png"
    source.write_bytes(b"private")
    os.link(source, folder / "capture.png")
    service = FilesystemService(ProtectedPathPolicy(product_roots=(), personal_skill_roots=()))
    with pytest.raises(FilesystemError, match="链接"):
        service.read_image_bytes(
            context.filesystem_authorizations,
            scope_id=scope,
            relative_path="capture.png",
            max_bytes=100,
        )


def test_screenshot_rechecks_the_grant_on_the_open_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = ToolRunContext.create("")
    folder = tmp_path / "output"
    folder.mkdir()
    scope = _grant(folder, context)
    capture = folder / "capture.png"
    capture.write_bytes(b"old")
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    (replacement / capture.name).write_bytes(b"new")
    service = FilesystemService(ProtectedPathPolicy(product_roots=(), personal_skill_roots=()))
    stat = Path.lstat
    swapped = False

    def swap_on_leaf(path: Path) -> os.stat_result:
        nonlocal swapped
        if not swapped and path == capture:
            folder.rename(tmp_path / "old")
            replacement.rename(folder)
            swapped = True
        return stat(path)

    monkeypatch.setattr(Path, "lstat", swap_on_leaf)
    with pytest.raises(FilesystemError) as result:
        service.read_image_bytes(
            context.filesystem_authorizations,
            scope_id=scope,
            relative_path=capture.name,
            max_bytes=100,
        )
    assert swapped and result.value.code == "file_changed"
