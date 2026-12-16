"""Only the object being authorized can prevent dispatch or publication."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from agent.session_workspaces.coordination import WorkspaceConflict
from agent.session_workspaces.manager import WorkspaceManager


def test_reopening_and_writing_never_visit_unrelated_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspaces"
    first = WorkspaceManager(root)
    scope = first.ensure(first.plan("s"))
    old = scope.path / "old"
    old.mkdir()
    denied = old / "unreadable"
    denied.mkdir()
    original_stat = Path.lstat
    original_scan = os.scandir
    visits: list[Path] = []

    def inspect(path: Path) -> os.stat_result:
        if path.is_relative_to(old):
            visits.append(path)
            raise PermissionError("private")
        return original_stat(path)

    def scan(path: Any = ".") -> Any:
        if isinstance(path, (str, Path)) and Path(path).is_relative_to(scope.path):
            visits.append(Path(path))
            raise PermissionError("private")
        return original_scan(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", scan)
        patch.setattr(Path, "lstat", inspect)
        manager = WorkspaceManager(root)
        plan = manager.plan("s")
        manager.preflight(plan)
        assert manager.ensure(plan) == scope
        manager.preflight(scope)
        manager.use(scope, "proc", "sandbox", ["."])
        manager.finish_use(scope, "proc", "closed")
        with manager.materialization(scope):
            (scope.path / "fresh").write_bytes(b"ok")
    assert not visits
    assert denied.is_dir() and (scope.path / "fresh").read_bytes() == b"ok"


def test_replacement_cannot_inherit_approved_scope(tmp_path: Path) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    scope = manager.ensure(manager.plan("s"))
    scope.path.rename(tmp_path / "original")
    scope.path.mkdir()
    with pytest.raises(WorkspaceConflict, match="workspace_root_changed"):
        manager.preflight(scope)
    with pytest.raises(WorkspaceConflict, match="workspace_root_changed"):
        manager.use(scope, "proc", "sandbox", ["."])
    with (
        pytest.raises(WorkspaceConflict, match="workspace_root_changed"),
        manager.materialization(scope),
    ):
        pytest.fail("a replacement directory must not be writable")
    assert not manager.store.snapshot(scope.key, scope.binding).uses
