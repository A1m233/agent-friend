"""Bound read_image recovery at the existing image consumers."""

from __future__ import annotations

import io
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from agent.attachments import AttachmentStore
from agent.command_runtime.image_output import CommandImageOutput
from agent.filesystem import FilesystemService, ProtectedPathPolicy
from agent.filesystem import service as filesystem
from agent.filesystem.policy import canonical_path
from agent.filesystem.tools import FILESYSTEM_LEDGER_ARG
from agent.image_reading import ImageReadingService
from agent.session_workspaces import native
from agent.session_workspaces.manager import WorkspaceManager
from agent.tool_runtime.context import ToolRunContext
from agent.tools.builtin.view_image import ViewImageTool
from agent.tools.protocol import IMAGE_INPUT_SUPPORTED_ARG
from PIL import Image


@pytest.fixture
def managed_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    manager = WorkspaceManager(tmp_path / "command-workspaces", tmp_path / "state")
    scope = manager.ensure(manager.plan("image-session"))
    folder = scope.path / "image-output"
    folder.mkdir()
    png = folder / "screen.png"
    picture = io.BytesIO()
    Image.new("RGB", (4, 4)).save(picture, format="PNG")
    png.write_bytes(picture.getvalue())
    (folder / "sibling.png").write_bytes(picture.getvalue())
    recovery = Mock(manager=manager, available=True)
    policy = ProtectedPathPolicy(product_roots=(), personal_skill_roots=())
    fs = FilesystemService(policy, workspace_recovery=recovery)
    images = ImageReadingService(AttachmentStore(tmp_path / "assets"))
    context = ToolRunContext.create("")
    cap = context.filesystem_authorizations.grant_scope(
        root=folder, root_kind="directory", permissions=frozenset({"read_image"})
    )
    normal = canonical_path

    def canonical(path: Path, *, allow_missing: bool = True) -> Path:
        if path == png and not allow_missing and not recovery.repair.called:
            raise PermissionError("fixture denies final path on this leaf")
        return normal(path, allow_missing=allow_missing)

    monkeypatch.setattr(filesystem, "canonical_path", canonical)
    return fs, recovery, images, context, cap.scope_id, scope, png


@pytest.mark.skipif(sys.platform != "win32", reason="repair pins Windows file identities")
@pytest.mark.parametrize("consumer", ["view_image", "command_output"])
def test_only_selected_image_is_recovered(consumer: str, managed_image: Any) -> None:
    fs, recovery, images, context, cap_id, scope, png = managed_image
    with native.pin_root(png.parent) as parent:
        binding = native.named_binding(parent, png.name, directory=False)
    recovery.repair.return_value = {"status": "verified"}
    if consumer == "view_image":
        result = ViewImageTool(fs, images).invoke(
            {
                IMAGE_INPUT_SUPPORTED_ARG: True,
                FILESYSTEM_LEDGER_ARG: context.filesystem_authorizations,
                "__agent_friend_current_session_id": "image-session",
                "filesystem_scope_id": cap_id,
                "path": png.name,
            }
        )
        assert not result.is_error and len(result.images) == 1, result.text
    else:
        refs = CommandImageOutput(fs, images).collect(
            {"stdout": '{"image_paths":["screen.png"]}'},
            context,
            cap_id,
            session_id="image-session",
        )
        assert len(refs) == 1
    location = "image-output/screen.png"
    recovery.repair.assert_called_once_with(
        scope, capability="read", selected=(location,), expected_selected={location: binding}
    )


@pytest.mark.parametrize(
    "denied", ["other_session", "no_session", "expired_scope", "wrong_permission", "traversal"]
)
def test_unauthorized_path_never_requests_maintenance(denied: str, managed_image: Any) -> None:
    fs, recovery, images, context, cap_id, _, png = managed_image
    sid: str | None = "image-session"
    relative = png.name
    if denied == "other_session":
        sid = "other-session"
    elif denied == "no_session":
        sid = None
    elif denied == "expired_scope":
        cap_id = "absent"
    elif denied == "wrong_permission":
        cap_id = context.filesystem_authorizations.grant_scope(
            root=png.parent, root_kind="directory", permissions=frozenset({"read_text"})
        ).scope_id
    else:
        relative = "../" + relative
    result = ViewImageTool(fs, images).invoke(
        {
            IMAGE_INPUT_SUPPORTED_ARG: True,
            FILESYSTEM_LEDGER_ARG: context.filesystem_authorizations,
            "__agent_friend_current_session_id": sid,
            "filesystem_scope_id": cap_id,
            "path": relative,
        }
    )
    assert result.is_error
    recovery.repair.assert_not_called()


@pytest.mark.skipif(sys.platform != "win32", reason="repair pins Windows file identities")
def test_a_replaced_selected_image_is_never_delivered(managed_image: Any) -> None:
    fs, recovery, images, context, cap_id, _, png = managed_image

    def swapped(*args: Any, **kwargs: Any) -> dict[str, object]:
        twin = png.with_name("sibling.png")
        twin.replace(png)
        return {"status": "verified"}

    recovery.repair.side_effect = swapped
    result = ViewImageTool(fs, images).invoke(
        {
            IMAGE_INPUT_SUPPORTED_ARG: True,
            FILESYSTEM_LEDGER_ARG: context.filesystem_authorizations,
            "__agent_friend_current_session_id": "image-session",
            "filesystem_scope_id": cap_id,
            "path": png.name,
        }
    )
    assert result.is_error and not result.images and result.meta["error_kind"] == "file_changed"


def test_existing_writer_is_never_released_by_an_image_read(managed_image: Any) -> None:
    fs, recovery, _, _, _, scope, _ = managed_image
    recovery.manager.use(scope, "writer", "sandbox", (".",))
    recovery.runtime.snapshots.return_value = []
    assert not fs._await_image_scope(recovery, scope, "image-session", time.monotonic() + 1)
    assert [
        use.operation_id for use in recovery.manager.store.snapshot(scope.key, scope.binding).uses
    ] == ["writer"]
    recovery.repair.assert_not_called()


def test_temporary_external_image_cannot_trigger_workspace_repair(
    tmp_path: Path,
    managed_image: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fs, recovery, _, context, _, _, _ = managed_image
    path = tmp_path / "external.png"
    path.write_bytes(b"external")
    cap = context.filesystem_authorizations.grant_scope(
        root=path, root_kind="file", permissions=frozenset({"read_image"})
    )
    real = canonical_path

    def denied(target: Path, *, allow_missing: bool = True) -> Path:
        if target == path and not allow_missing:
            raise PermissionError("fixture read failure")
        return real(target, allow_missing=allow_missing)

    monkeypatch.setattr(filesystem, "canonical_path", denied)
    with pytest.raises(PermissionError):
        fs.read_image_bytes(
            context.filesystem_authorizations,
            scope_id=cap.scope_id,
            relative_path=".",
            max_bytes=1024,
            session_id="image-session",
        )
    recovery.repair.assert_not_called()
