"""Bound read_image recovery at the existing image consumers."""

from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from agent.attachments import AttachmentStore
from agent.command_runtime.image_output import CommandImageOutput
from agent.command_runtime.models import CommandApprovalDetails
from agent.command_runtime.screenshot_output import SCREENSHOT_OUTPUT_ENV, screenshot_output_scope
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


def test_managed_screenshot_delivers_only_existing_readable_images_in_this_turn(
    tmp_path: Path,
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces", tmp_path / "state")
    scope = manager.ensure(manager.plan("image-session"))
    folder = scope.path / "outputs" / ("screenshot-" + "a" * 32)
    folder.mkdir(parents=True)
    png = folder / "screen.png"
    Image.new("RGB", (13, 7), "red").save(png)
    detail = Mock(
        spec=CommandApprovalDetails, environment_overrides={SCREENSHOT_OUTPUT_ENV: str(folder)}
    )
    context = ToolRunContext.create("")
    directory = screenshot_output_scope(detail, context)["output_directory"]
    assert isinstance(directory, dict)
    scope_id = directory["filesystem_scope_id"]
    ledger = context.filesystem_authorizations
    cap = ledger.scope(scope_id)
    assert cap and cap.managed_screenshot and cap.permissions == {"read_image"}
    assets = AttachmentStore(tmp_path / "assets")
    fs = FilesystemService(ProtectedPathPolicy(product_roots=(), personal_skill_roots=()))
    view = ViewImageTool(fs, ImageReadingService(assets))
    args = {
        IMAGE_INPUT_SUPPORTED_ARG: True,
        FILESYSTEM_LEDGER_ARG: ledger,
        "__agent_friend_current_session_id": "image-session",
        "filesystem_scope_id": scope_id,
        "path": png.name,
    }
    result = view.invoke(args)
    assert not result.is_error and len(result.images) == 1
    assert json.loads(result.text)["width"] == 13 and json.loads(result.text)["height"] == 7
    assert assets.verify(result.images[0].asset_id).read_bytes() == png.read_bytes()
    for override, reason in (
        ({"path": "missing.png"}, "not_found"),
        ({"path": "../escape.png"}, "scope_escape"),
        (
            {FILESYSTEM_LEDGER_ARG: ToolRunContext.create("").filesystem_authorizations},
            "permission_denied",
        ),
    ):
        failed = view.invoke({**args, **override})
        assert failed.is_error and not failed.images and failed.meta["error_kind"] == reason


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


@pytest.mark.parametrize("denied_at", ["resolve", "open"])
def test_only_managed_screenshot_permission_failure_guides_read_without_recapture(
    managed_image: Any, monkeypatch: pytest.MonkeyPatch, denied_at: str
) -> None:
    fs, recovery, images, context, ordinary_id, _, png = managed_image
    recovery.available = False
    detail = Mock(
        spec=CommandApprovalDetails, environment_overrides={SCREENSHOT_OUTPUT_ENV: str(png.parent)}
    )
    directory = screenshot_output_scope(detail, context)["output_directory"]
    assert isinstance(directory, dict)
    ledger = context.filesystem_authorizations
    args = {
        IMAGE_INPUT_SUPPORTED_ARG: True,
        FILESYSTEM_LEDGER_ARG: ledger,
        "__agent_friend_current_session_id": "image-session",
        "filesystem_scope_id": directory["filesystem_scope_id"],
        "path": png.name,
    }
    view = ViewImageTool(fs, images)
    if denied_at == "open":
        monkeypatch.setattr(filesystem, "canonical_path", canonical_path)
        real_open = os.open

        def deny(path: Path, flags: int, *args: Any, **kwargs: Any) -> int:
            if path == png:
                raise PermissionError(13, "access denied", str(path))
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", deny)
    denied = view.invoke(args)
    assert denied.is_error and not denied.images
    assert denied.meta["error_kind"] == "screenshot_read_access_denied"
    assert "不要重复截图" in denied.text and str(png) not in denied.text
    ordinary = view.invoke({**args, "filesystem_scope_id": ordinary_id})
    assert ordinary.is_error and "screenshot_read_access_denied" not in ordinary.text
    recovery.repair.assert_not_called()
    recovery.note_workspace_failure.assert_not_called()
    if denied_at == "open":
        monkeypatch.setattr(os, "open", real_open)
    else:
        monkeypatch.setattr(filesystem, "canonical_path", canonical_path)
    success = view.invoke(args)
    assert not success.is_error and len(success.images) == 1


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


@pytest.mark.parametrize("outcome", ["cancelled", "unknown"])
def test_read_waits_for_confirmed_closure_without_releasing_the_writer_itself(
    managed_image: Any, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    fs, recovery, _, _, _, scope, _ = managed_image
    manager = recovery.manager
    manager.use(scope, "writer", "sandbox", (".",))
    snapshot = Mock(
        process_id="writer", phase="finished", execution_result=outcome, resource_state="unverified"
    )
    recovery.runtime.snapshots.return_value = [snapshot]
    deadline = time.monotonic() + 3
    assert not fs._await_image_scope(recovery, scope, "image-session", deadline)
    snapshot.resource_state = "closed"

    def settle(_pause: float) -> None:
        assert manager.store.snapshot(scope.key, scope.binding).uses
        manager.finish_use(scope, "writer", "closed")

    monkeypatch.setattr(filesystem, "time", Mock(monotonic=time.monotonic, sleep=settle))
    assert fs._await_image_scope(recovery, scope, "image-session", deadline)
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
