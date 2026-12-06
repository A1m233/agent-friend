"""An interrupted physical operation is observed, never dispatched a second time."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent.session_workspaces import native, safe_cleanup
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService


class _Crash(BaseException):
    pass


@pytest.mark.skipif(os.name != "nt", reason="Windows file disposition")
@pytest.mark.parametrize("child", [False, True])
def test_crash_after_disposition_before_confirmation_observes_absence_without_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child: bool
) -> None:
    manager = WorkspaceManager(tmp_path / "command-workspaces")
    scope = manager.ensure(manager.plan("history"))
    if child:
        (scope.path / "file").touch()
    real_dispose = safe_cleanup._dispose

    def interrupted(item: native.PinnedObject) -> None:
        real_dispose(item)
        raise _Crash

    monkeypatch.setattr(safe_cleanup, "_dispose", interrupted)
    with pytest.raises(_Crash), manager.deleting_session("history", session_exists=lambda: False):
        pass
    (intent,) = manager.store.pending_intents(scope.key)
    assert intent.data["pending"]["path"] == ("file" if child else ".")
    assert intent.data["removed_count"] == 0
    reopened = WorkspaceManager(tmp_path / "command-workspaces")
    service = WorkspaceRecoveryService(reopened, None)
    forbidden = Mock(side_effect=AssertionError("replayed deletion"))
    monkeypatch.setattr(safe_cleanup, "_dispose", forbidden)
    try:
        service.reconcile_cleanup("history")
        first = reopened.store.cleanup_status(scope.key)
        service.reconcile_cleanup("history")
        assert reopened.store.cleanup_status(scope.key) == first
        assert first and first["status"] == ("partial" if child else "absent")
        assert first["removed_count"] is None and first["resources_settled"] is True
        assert scope.path.exists() == child
        assert not reopened.store.pending_intents(scope.key)
        reopened.store.begin_host_use("fresh")
        forbidden.assert_not_called()
    finally:
        service.close()


@pytest.mark.parametrize("replace", [False, True])
def test_renamed_or_replaced_root_preserves_failed_deletion_and_releases_idle_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace: bool
) -> None:
    manager = WorkspaceManager(tmp_path / "command-workspaces")
    scope = manager.ensure(manager.plan("session"))

    def crash(_: object) -> None:
        raise _Crash

    monkeypatch.setattr(manager, "_observe_removal", crash)
    with pytest.raises(_Crash), manager.deleting_session("session", session_exists=lambda: False):
        pass
    scope.path.rename(scope.path.with_name("renamed"))
    if replace:
        scope.path.mkdir()
    service = WorkspaceRecoveryService(manager, None)
    try:
        service.reconcile_cleanup("session")
        assert not manager.store.pending_intents(scope.key)
        status = manager.store.cleanup_status(scope.key)
        assert (
            status
            and status["status"] == "failed"
            and status["error"] == "workspace_object_changed"
        )
        assert (scope.path.parent / "renamed").is_dir() and scope.path.exists() == replace
        manager.store.begin_host_use("other")
    finally:
        service.close()
