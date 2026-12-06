from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from agent.session_workspaces.coordination import CleanupObservation, Receipt, WorkspaceConflict
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceScope
from agent.sessions import JsonlSessionStore, Session, SessionManager, SessionNotFoundError

if TYPE_CHECKING:
    from agent.session_workspaces.recovery import WorkspaceRecoveryService


@pytest.fixture
def session_home(tmp_path: Path) -> tuple[JsonlSessionStore, WorkspaceManager, SessionManager]:
    store = JsonlSessionStore(tmp_path / "sessions")
    store.create(Session.new(session_id="s", title="session", persona="default", model="fixture"))
    workspaces = WorkspaceManager(tmp_path / "workspace")
    return store, workspaces, SessionManager(store, workspace_manager=workspaces)


def test_unknown_user_or_replaced_root_refuses_before_logical_delete(
    session_home: tuple[JsonlSessionStore, WorkspaceManager, SessionManager],
) -> None:
    store, workspaces, manager = session_home
    scope = workspaces.ensure(workspaces.plan("s"))
    workspaces.use(scope, "child", "host", ["."])
    workspaces.finish_use(scope, "child", "unverified")
    with pytest.raises(WorkspaceConflict, match="workspace_in_use"):
        manager.delete("s")
    assert store.exists("s") and scope.path.exists()
    assert manager.workspace_cleanup_status("s")["status"] == "not_requested"
    workspaces.finish_use(scope, "child", "closed")
    scope.path.rename(scope.path.with_name("kept-original"))
    scope.path.mkdir()
    (scope.path / "unrelated").touch()
    with pytest.raises(WorkspaceConflict, match="workspace_root_changed"):
        manager.delete("s")
    assert store.exists("s") and (scope.path / "unrelated").is_file()


def test_absent_workspace_never_materialized_and_stale_plan_cannot_recreate_it(
    session_home: tuple[JsonlSessionStore, WorkspaceManager, SessionManager],
) -> None:
    store, workspaces, manager = session_home
    plan = workspaces.plan("s")
    manager.delete("s")
    assert not store.exists("s") and not plan.path.parent.exists()
    reopened = SessionManager(store, command_workspaces_root=workspaces.workspaces_root)
    assert reopened.workspace_cleanup_status("s")["status"] == "absent"
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
        workspaces.ensure(plan)


def test_logical_failure_keeps_original_and_releases_fence_only_if_session_still_exists(
    session_home: tuple[JsonlSessionStore, WorkspaceManager, SessionManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, workspaces, manager = session_home
    scope = workspaces.ensure(workspaces.plan("s"))
    asset = scope.path / "asset"
    asset.write_text("unchanged")
    delete = store.delete

    def rejected(sid: str) -> None:
        assert manager.workspace_cleanup_status(sid)["status"] == "running"
        raise OSError("injected logical failure")

    monkeypatch.setattr(store, "delete", rejected)
    with pytest.raises(OSError, match="injected"):
        manager.delete("s")
    assert store.exists("s") and asset.read_text() == "unchanged"
    assert manager.workspace_cleanup_status("s")["status"] == "logical_delete_failed"
    workspaces.use(scope, "after", "host", ["."])
    workspaces.finish_use(scope, "after", "closed")
    monkeypatch.setattr(store, "delete", delete)
    manager.delete("s")
    assert not scope.path.exists() and manager.workspace_cleanup_status("s")["status"] == "complete"


def test_partial_physical_result_survives_restart_without_deleting_again(
    session_home: tuple[JsonlSessionStore, WorkspaceManager, SessionManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, workspaces, manager = session_home
    scope = workspaces.ensure(workspaces.plan("s"))
    survivor = scope.path / "retained"
    survivor.touch()
    (scope.path / "reclaimed").touch()
    calls = []

    def partial(target: WorkspaceScope) -> tuple[CleanupObservation, str]:
        calls.append(target)
        assert not store.exists("s")
        assert manager.workspace_cleanup_status("s")["status"] == "running"
        (target.path / "reclaimed").unlink()
        return CleanupObservation("partial", 1, 5, True), "workspace_cleanup_access_denied"

    monkeypatch.setattr(workspaces, "_remove_workspace", partial)
    manager.delete("s")
    assert calls == [scope] and survivor.exists()
    reopened = SessionManager(store, command_workspaces_root=workspaces.workspaces_root)
    status = reopened.workspace_cleanup_status("s")
    assert status == {
        "status": "partial",
        "error": "workspace_cleanup_access_denied",
        "removed_count": 1,
        "native_error": 5,
        "pending_object": True,
        "reconciliation_required": True,
    }
    with pytest.raises(SessionNotFoundError):
        reopened.delete("s")
    assert reopened.workspace_cleanup_status("s") == status and survivor.is_file()
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_unverified"):
        workspaces.store.begin_host_use("unbounded")


def test_root_appearing_during_logical_delete_is_never_adopted(
    session_home: tuple[JsonlSessionStore, WorkspaceManager, SessionManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, workspaces, manager = session_home
    scope_path = workspaces.plan("s").path
    original = store.delete

    def replaced(sid: str) -> None:
        scope_path.mkdir(parents=True)
        (scope_path / "foreign").touch()
        original(sid)

    monkeypatch.setattr(store, "delete", replaced)
    manager.delete("s")
    assert (scope_path / "foreign").is_file()
    status = manager.workspace_cleanup_status("s")
    assert status["status"] == "unverified" and status["reconciliation_required"]
    assert status["error"] == "workspace_root_changed"


def test_real_bound_cleanup_keeps_other_session_and_reports_physical_outcome(
    session_home: tuple[JsonlSessionStore, WorkspaceManager, SessionManager],
) -> None:
    store, workspaces, manager = session_home
    first = workspaces.ensure(workspaces.plan("s"))
    second = workspaces.ensure(workspaces.plan("other"))
    (first.path / "sub").mkdir()
    (first.path / "sub/data").touch()
    (second.path / "leave").touch()
    manager.delete("s")
    assert not store.exists("s") and not first.path.exists()
    assert (second.path / "leave").exists()
    observed = manager.workspace_cleanup_status("s")
    assert observed["status"] == "complete" and not observed["reconciliation_required"]
    if os.name == "nt":
        assert observed["removed_count"] == 3


@pytest.mark.skipif(os.name != "nt", reason="Win32 access-denied cleanup grant")
@pytest.mark.parametrize(
    ("grant_result", "physical_outcome", "expected", "count", "fenced"),
    [
        ({"status": "verified"}, "complete", "complete", 3, False),
        ({"status": "verified"}, "failed", "partial", 1, False),
        ({"status": "failed", "error_code": "workspace_owner_mismatch"}, None, "partial", 1, False),
        (
            {
                "status": "blocked",
                "phase": "requires_reconciliation",
                "error_code": "workspace_worker_outcome_unknown",
            },
            None,
            "partial",
            1,
            True,
        ),
        (None, None, "partial", 1, True),
    ],
)
def test_cleanup_grant_uses_existing_receipt_and_only_verified_grant_allows_one_retry(
    session_home: tuple[JsonlSessionStore, WorkspaceManager, SessionManager],
    monkeypatch: pytest.MonkeyPatch,
    grant_result: dict[str, object] | None,
    physical_outcome: str | None,
    expected: str,
    count: int,
    fenced: bool,
) -> None:
    store, workspaces, _ = session_home
    scope = workspaces.ensure(workspaces.plan("s"))
    (scope.path / "reclaimed").touch()
    (scope.path / "remains").touch()
    original_remove = workspaces._remove_workspace
    observed: list[WorkspaceScope] = []
    grants: list[Receipt] = []

    def remove(target: WorkspaceScope) -> tuple[CleanupObservation, str | None]:
        assert not store.exists("s")
        observed.append(target)
        if len(observed) == 1:
            (target.path / "reclaimed").unlink()
            return CleanupObservation("partial", 1, 5), "workspace_cleanup_access_denied"
        assert len(observed) == 2 and physical_outcome is not None
        if physical_outcome == "complete":
            return original_remove(target)
        return CleanupObservation("failed", 0, 5), "workspace_cleanup_access_denied"

    class Recovery:
        def reconcile_cleanup(self, session_id: str) -> None:
            assert session_id == "s"

        def grant_for_cleanup(self, target: WorkspaceScope, receipt: Receipt) -> dict[str, object]:
            grants.append(receipt)
            assert target == scope
            workspaces.store.validate_running_cleanup(target.key, target.binding, receipt)
            for changed in (replace(receipt, attempt=2), replace(receipt, kind="maintenance")):
                with pytest.raises(WorkspaceConflict, match="workspace_maintenance_changed"):
                    workspaces.store.validate_running_cleanup(target.key, target.binding, changed)
            assert manager.workspace_cleanup_status("s")["grant_status"] == "requested"
            if grant_result is None:
                raise OSError("injected lost response")
            return grant_result

    monkeypatch.setattr(workspaces, "_remove_workspace", remove)
    manager = SessionManager(
        store,
        workspace_manager=workspaces,
        workspace_recovery=cast("WorkspaceRecoveryService", Recovery()),
    )
    manager.delete("s")
    assert observed == [scope] * (2 if physical_outcome else 1) and len(grants) == 1
    reopened = SessionManager(store, command_workspaces_root=workspaces.workspaces_root)
    status = reopened.workspace_cleanup_status("s")
    assert (status["status"], status["removed_count"]) == (expected, count)
    assert (status["first_error"], status["first_native_error"]) == (
        "workspace_cleanup_access_denied",
        5,
    )
    assert status["reconciliation_required"] == (expected != "complete")
    if fenced:
        assert status["grant_status"] == "unverified"
        assert workspaces.store.pending_cleanups()[0].receipt == replace(
            grants[0],
            first_error="workspace_cleanup_access_denied",
            last_error="workspace_cleanup_access_denied",
        )
        with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
            workspaces.store.begin_host_use("global")
    else:
        assert status["grant_status"] == ("verified" if physical_outcome else "rejected")
        workspaces.store.begin_host_use("global")
        workspaces.store.finish_host_use("global", resource_state="closed")
    assert scope.path.exists() == (expected != "complete")
    with pytest.raises(SessionNotFoundError):
        reopened.delete("s")
    assert len(grants) == 1


@pytest.mark.parametrize(
    ("failure", "native_error", "pending"),
    [
        ("workspace_cleanup_access_denied", 5, True),
        ("workspace_object_changed", 5, False),
        ("workspace_cleanup_io_error", 32, False),
    ],
)
def test_cleanup_only_requests_grant_for_proven_nonpending_permission_failures(
    session_home: tuple[JsonlSessionStore, WorkspaceManager, SessionManager],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    native_error: int,
    pending: bool,
) -> None:
    store, workspaces, _ = session_home
    scope = workspaces.ensure(workspaces.plan("s"))
    calls: list[WorkspaceScope] = []

    class Recovery:
        def reconcile_cleanup(self, session_id: str) -> None:
            assert session_id == "s"

        def grant_for_cleanup(self, target: WorkspaceScope, receipt: Receipt) -> dict[str, object]:
            pytest.fail("unrelated or pending failure requested workspace permissions")

    def remove(target: WorkspaceScope) -> tuple[CleanupObservation, str]:
        calls.append(target)
        return CleanupObservation("failed", 0, native_error, pending), failure

    monkeypatch.setattr(workspaces, "_remove_workspace", remove)
    manager = SessionManager(
        store,
        workspace_manager=workspaces,
        workspace_recovery=cast("WorkspaceRecoveryService", Recovery()),
    )
    manager.delete("s")
    status = manager.workspace_cleanup_status("s")
    assert calls == [scope] and not store.exists("s")
    assert (status["status"], status["error"], status["pending_object"]) == (
        "failed",
        failure,
        pending,
    )
    assert "grant_status" not in status
