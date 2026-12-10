from __future__ import annotations

import errno
import os
from contextlib import AbstractContextManager
from pathlib import Path

import pytest
from agent.command_runtime.workspace import session_workspace_path
from agent.paths import workspace_state_dir
from agent.session_workspaces import manager as workspace_manager
from agent.session_workspaces.coordination import WorkspaceConflict
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceUnavailable
from agent.session_workspaces.types import RootBinding


def test_missing_root_plan_does_not_create_or_enrol_workspace(tmp_path: Path) -> None:
    root = tmp_path / "data" / "command-workspaces"
    manager = WorkspaceManager(root)
    assert manager.store.directory == workspace_state_dir(tmp_path / "data")
    plan = manager.plan("opaque id / 演示")
    assert plan.path == session_workspace_path(root, "opaque id / 演示")
    assert plan.nearest_existing_parent == root.parent
    assert manager.preflight(plan).status == "compliant"
    assert not root.exists()
    # Repeated preflights do not persist a root-missing binding.
    assert manager.preflight(plan).files == 0
    scope = manager.ensure(plan)
    assert scope.path.is_dir()
    with manager.bound_scope("opaque id / 演示") as existing:
        assert existing == scope
    assert manager.plan("opaque id / 演示").existing_binding == scope.binding


def test_missing_workspace_does_not_reset_registered_root_or_quota(tmp_path: Path) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    scope = manager.ensure(manager.plan("s"))
    scope.path.rename(scope.path.with_name("saved"))
    missing = manager.plan("s")
    with pytest.raises(WorkspaceConflict, match="workspace_root_missing"):
        manager.preflight(missing)
    with pytest.raises(WorkspaceConflict, match="workspace_root_missing"):
        manager.ensure(missing)
    assert not scope.path.exists()
    scope.path.mkdir()
    with pytest.raises(WorkspaceConflict, match="workspace_root_changed"):
        manager.ensure(manager.plan("s"))


def test_materialization_does_not_follow_replaced_parent_after_approval(tmp_path: Path) -> None:
    root = tmp_path / "workspaces"
    manager = WorkspaceManager(root)
    root.mkdir()
    plan = manager.plan("s")
    root.rename(tmp_path / "before")
    root.mkdir()
    for action in (manager.preflight, manager.ensure):
        with pytest.raises(WorkspaceConflict, match="workspace_root_changed"):
            action(plan)
    assert not plan.path.exists()


def test_explicit_descendant_and_extra_root_use_same_session_for_maintenance(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    manager = WorkspaceManager(root)
    scope = manager.ensure(manager.plan("s"))
    sub = scope.path / "out"
    sub.mkdir()
    independent = manager.ensure(manager.plan("independent"))
    assert manager.scope_for_path(sub) == manager.scope_for_path(sub / "planned") == scope
    assert manager.scope_for_path(tmp_path / "outside") is None
    with pytest.raises(WorkspaceConflict, match="workspace_scope_ambiguous"):
        manager.scope_for_path(tmp_path)
    manager.use(scope, "proc", "host", ["out"])
    manager.finish_use(scope, "proc", "unverified")
    reopened = WorkspaceManager(root)
    assert reopened.store.snapshot(scope.key, scope.binding).uses[0].roots == ("out",)
    with pytest.raises(WorkspaceConflict, match="workspace_in_use"):
        reopened.begin_cleanup(scope, "delete")
    with reopened.materialization(independent):
        (independent.path / "ok").touch()
    reopened.finish_use(scope, "proc", "closed")
    receipt = manager.begin_cleanup(scope, "delete")
    assert receipt.status == "running" and sub.exists()
    (pending,) = reopened.store.pending_cleanups()
    assert (pending.session_id, pending.binding) == (scope.key, scope.binding)
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
        reopened.preflight(scope)


def test_unsafe_workspace_does_not_admit_a_command_or_publish_a_copy(tmp_path: Path) -> None:
    manager = WorkspaceManager(tmp_path / "ws")
    scope = manager.ensure(manager.plan("s"))
    external = tmp_path / "foreign"
    external.write_bytes(b"asset")
    try:
        os.link(external, scope.path / "linked")
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    observed = manager.inspect(scope)
    assert observed.status == "unknown"
    assert observed.failure and observed.failure.relative_path == "linked"
    with pytest.raises(WorkspaceUnavailable, match="session_workspace_unsafe_path"):
        manager.use(scope, "p", "sandbox", ["."])
    assert not manager.store.snapshot(scope.key, scope.binding).uses
    with pytest.raises(WorkspaceUnavailable), manager.materialization(scope):
        pytest.fail("unsafe workspace was admitted")


def test_alias_from_outside_into_managed_root_cannot_be_misidentified_as_independent(
    tmp_path: Path,
) -> None:
    manager = WorkspaceManager(tmp_path / "ws")
    scope = manager.ensure(manager.plan("s"))
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(scope.path, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    with pytest.raises(WorkspaceConflict, match="workspace_scope_ambiguous"):
        manager.scope_for_path(alias / "relative")


@pytest.mark.parametrize("stage", ["plan", "materialization", "registration"])
def test_failed_scan_identifies_only_the_rejected_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    healthy = manager.ensure(manager.plan("healthy"))
    blocked = manager.ensure(manager.plan("blocked"))
    private = blocked.path / "private"
    private.mkdir()
    lstat = Path.lstat

    def deny(path: Path) -> os.stat_result:
        if path == private:
            raise PermissionError(13, "injected denial", str(path))
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", deny)
    assert manager.preflight(healthy).status == "compliant"
    with pytest.raises(WorkspaceUnavailable) as rejected:
        if stage == "plan":
            manager.preflight(manager.plan("blocked"))
        elif stage == "materialization":
            with manager.materialization(blocked):
                pytest.fail("denied materialization reached its writer")
        else:
            manager.use(blocked, "writer", "sandbox", ["."])
    assert rejected.value.scope == blocked
    failure = rejected.value.usage.failure
    assert failure and (failure.kind, failure.relative_path) == ("access_denied", "private")
    assert not manager.store.snapshot(blocked.key, blocked.binding).uses
    assert manager.preflight(healthy).status == "compliant"


@pytest.mark.parametrize("entry", ["plan", "scope_for_path", "ensure", "preflight"])
@pytest.mark.parametrize(
    "code,kind",
    [
        (errno.EACCES, "access_denied"),
        (errno.ENOENT, "changed"),
        (errno.ENOTDIR, "changed"),
        (errno.ELOOP, "unsafe_path"),
        (errno.EIO, "io_error"),
    ],
)
def test_binding_failure_never_creates_a_repair_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, code: int, kind: str
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces", tmp_path / "state")
    scope = manager.ensure(manager.plan("session"))
    plan = manager.plan("session")
    pin = workspace_manager._pin_directory

    def failed_pin(
        path: Path, expected: RootBinding | None = None
    ) -> AbstractContextManager[object]:
        if path == (plan.nearest_existing_parent if entry == "preflight" else scope.path):
            raise OSError(code, "cannot bind", str(path))
        return pin(path, expected)

    monkeypatch.setattr(workspace_manager, "_pin_directory", failed_pin)
    with pytest.raises(WorkspaceUnavailable) as blocked:
        if entry == "plan":
            manager.plan("session")
        elif entry == "ensure":
            manager.ensure(plan)
        elif entry == "preflight":
            manager.preflight(plan)
        else:
            manager.scope_for_path(scope.path)
    failure = blocked.value.usage.failure
    assert failure and failure.kind == kind and failure.errno == code
    assert blocked.value.scope is None and failure.relative_path is None
    assert str(scope.path) not in str(blocked.value)
    assert not manager.store.snapshot(scope.key, scope.binding).uses


def test_failed_workspace_creation_does_not_enrol_or_offer_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspaces"
    root.mkdir()
    manager = WorkspaceManager(root, tmp_path / "state")
    plan = manager.plan("session")
    mkdir = os.mkdir

    def denied(
        path: str | os.PathLike[str], mode: int = 0o777, *, dir_fd: int | None = None
    ) -> None:
        if Path(path).name == plan.path.name:
            raise PermissionError(errno.EACCES, "cannot create", str(plan.path))
        mkdir(path, mode, dir_fd=dir_fd)

    with monkeypatch.context() as injected:
        injected.setattr(os, "mkdir", denied)
        with pytest.raises(WorkspaceUnavailable) as blocked:
            manager.ensure(plan)
    failure = blocked.value.usage.failure
    assert failure and failure.kind == "access_denied" and failure.relative_path is None
    assert blocked.value.scope is None and not plan.path.exists()
    assert manager.preflight(plan).status == "compliant"
    assert manager.ensure(plan).path == plan.path


def test_lost_pin_never_inherits_the_planned_repair_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces", tmp_path / "state")
    scope = manager.ensure(manager.plan("session"))

    def denied(path: Path, expected: RootBinding | None = None) -> AbstractContextManager[object]:
        assert path == scope.path and expected == scope.binding
        raise PermissionError(errno.EACCES, "cannot rebind", str(path))

    with monkeypatch.context() as injected:
        injected.setattr(workspace_manager, "_pin_directory", denied)
        observed = manager.inspect(scope)
        assert observed.failure and observed.failure.kind == "access_denied"
        with pytest.raises(WorkspaceUnavailable) as preflight:
            manager.preflight(scope)
        with pytest.raises(WorkspaceUnavailable) as registration:
            manager.use(scope, "proc", "host", ["."])
        with pytest.raises(WorkspaceUnavailable) as publish, manager.materialization(scope):
            pytest.fail("lost binding must prevent publication")
        for rejected in (preflight, registration, publish):
            assert rejected.value.scope is None
            assert rejected.value.usage == observed
    assert not manager.store.snapshot(scope.key, scope.binding).uses
    with pytest.raises(PermissionError, match="writer failure"), manager.materialization(scope):
        raise PermissionError(errno.EACCES, "writer failure")
