"""Exercise durable workspace fences across owner loss, restart and explicit choices."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from agent.command_runtime import CommandRuntime
from agent.command_runtime.lifecycle import boot
from agent.command_runtime.lifecycle import store as lifecycle
from agent.session_workspaces.coordination import (
    CleanupObservation,
    WorkspaceConflict,
    workspace_owner,
)
from agent.session_workspaces.intent_reconciliation import (
    cleanup_cases,
    recheck_resources,
    resolve_cleanup,
    resource_blockers,
)
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceScope, workspace_name
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.sessions import JsonlSessionStore, Session, SessionManager


class Interrupted(BaseException):
    pass


def _interrupt(
    tmp_path: Path, *, bound: bool = True, deleted: bool = False
) -> tuple[WorkspaceManager, JsonlSessionStore]:
    manager = WorkspaceManager(tmp_path / "workspaces")
    sessions = JsonlSessionStore(tmp_path / "sessions")
    sessions.create(Session.new(session_id="A", title="kept", persona="default", model="fixture"))
    if bound:
        target = manager.ensure(manager.plan("A"))
        (target.path / "keep").write_bytes(b"original")
    with (
        pytest.raises(Interrupted),
        manager.deleting_session("A", session_exists=lambda: sessions.exists("A")),
    ):
        if deleted:
            sessions.delete("A")
        raise Interrupted
    reopened = WorkspaceManager(manager.workspaces_root)
    service = WorkspaceRecoveryService(reopened, None)
    try:
        service.reconcile_cleanup("A")
        service.reconcile_cleanup("A")
    finally:
        service.close()
    return reopened, sessions


@pytest.mark.parametrize("bound", [True, False])
def test_retain_requires_current_session_and_exact_receipt_then_unblocks_original(
    tmp_path: Path,
    bound: bool,
) -> None:
    manager, sessions = _interrupt(tmp_path, bound=bound)
    (case,) = cleanup_cases(manager)
    assert case.session_id == "A" and case.can_retain
    plan = manager.plan("A")
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
        manager.preflight(plan)
    with pytest.raises(WorkspaceConflict, match="workspace_session_changed"):
        resolve_cleanup(
            manager, case.case_id, action="retry_cleanup", session_exists=sessions.exists
        )
    with (
        workspace_owner(manager.store.directory, case.session_key),
        pytest.raises(WorkspaceConflict, match="in_progress"),
    ):
        resolve_cleanup(manager, case.case_id, action="retain", session_exists=sessions.exists)
    manager.store.begin_host_use("busy")
    with pytest.raises(WorkspaceConflict, match="unbounded_host"):
        resolve_cleanup(manager, case.case_id, action="retain", session_exists=sessions.exists)
    manager.store.finish_host_use("busy", resource_state="closed")
    assert cleanup_cases(manager) == (case,)
    result = resolve_cleanup(manager, case.case_id, action="retain", session_exists=sessions.exists)
    assert result["status"] == "retained" and not result["reconciliation_required"]
    reopened = WorkspaceManager(manager.workspaces_root)
    assert not cleanup_cases(reopened)
    assert sessions.exists("A")
    assert reopened.store.cleanup_status(case.session_key) == result
    if bound:
        assert (plan.path / "keep").read_bytes() == b"original"
    else:
        assert not plan.path.exists()
    target = reopened.ensure(reopened.plan("A"))
    with reopened.materialization(target):
        (target.path / "next").write_bytes(b"ok")
    with pytest.raises(WorkspaceConflict, match="maintenance_changed"):
        resolve_cleanup(reopened, case.case_id, action="retain", session_exists=sessions.exists)
    SessionManager(sessions, workspace_manager=reopened).delete("A")
    assert not sessions.exists("A") and not target.path.exists()


@pytest.mark.parametrize("deleted", [True, False])
def test_replacement_cannot_inherit_cleanup_or_retention(tmp_path: Path, deleted: bool) -> None:
    manager, sessions = _interrupt(tmp_path, deleted=deleted)
    (case,) = cleanup_cases(manager)
    path = manager.plan("A").path
    original = tmp_path / "original"
    path.rename(original)
    path.mkdir()
    (path / "unrelated").write_bytes(b"unrelated")
    with pytest.raises(WorkspaceConflict, match="root_changed"):
        resolve_cleanup(
            manager,
            case.case_id,
            action="retry_cleanup" if deleted else "retain",
            session_exists=sessions.exists,
        )
    assert (path / "unrelated").read_bytes() == b"unrelated"
    assert (original / "keep").read_bytes() == b"original"
    assert cleanup_cases(manager) == (case,)


@pytest.mark.parametrize("bound", [True, False])
def test_explicit_retry_only_cleans_original_after_logical_delete(
    tmp_path: Path, bound: bool
) -> None:
    manager, sessions = _interrupt(tmp_path, bound=bound, deleted=True)
    (case,) = cleanup_cases(manager)
    assert case.can_retry_cleanup and not sessions.exists("A")
    with pytest.raises(WorkspaceConflict, match="session_changed"):
        resolve_cleanup(manager, case.case_id, action="retain", session_exists=sessions.exists)
    other = manager.ensure(manager.plan("B"))
    (other.path / "independent").write_bytes(b"other")
    path = manager.plan("A").path
    if bound:
        assert (path / "keep").read_bytes() == b"original"
    result = resolve_cleanup(
        manager, case.case_id, action="retry_cleanup", session_exists=sessions.exists
    )
    assert result["status"] == ("complete" if bound else "absent")
    assert not path.exists() and (other.path / "independent").read_bytes() == b"other"
    assert not cleanup_cases(manager)
    with pytest.raises(WorkspaceConflict, match="maintenance_changed"):
        resolve_cleanup(
            manager, case.case_id, action="retry_cleanup", session_exists=sessions.exists
        )
    with pytest.raises(WorkspaceConflict, match="cleanup_recorded"):
        manager.ensure(manager.plan("A"))


def test_physical_failure_is_rediscoverable_and_old_choice_cannot_repeat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, sessions = _interrupt(tmp_path, deleted=True)
    (case,) = cleanup_cases(manager)
    calls = []

    def fail(scope: WorkspaceScope) -> tuple[CleanupObservation, str]:
        calls.append(scope.key)
        return CleanupObservation("failed", 0, 5), "workspace_cleanup_access_denied"

    with monkeypatch.context() as patch:
        patch.setattr(manager, "_remove_workspace", fail)
        result = resolve_cleanup(
            manager, case.case_id, action="retry_cleanup", session_exists=sessions.exists
        )
        assert result["status"] == "failed" and result["native_error"] == 5
        with pytest.raises(WorkspaceConflict, match="maintenance_changed"):
            resolve_cleanup(
                manager, case.case_id, action="retry_cleanup", session_exists=sessions.exists
            )
    reopened = WorkspaceManager(manager.workspaces_root)
    (new,) = cleanup_cases(reopened)
    assert calls == [workspace_name("A")]
    assert new.case_id != case.case_id and not new.can_retain
    assert (
        resolve_cleanup(
            reopened, new.case_id, action="retry_cleanup", session_exists=sessions.exists
        )["status"]
        == "complete"
    )


def test_legacy_bound_receipt_needs_host_identity_and_never_grants_delete(tmp_path: Path) -> None:
    manager, sessions = _interrupt(tmp_path)
    with manager.store._db() as db:
        db.execute("DELETE FROM cleanup_subjects")
    (unknown,) = cleanup_cases(manager, session_ids=["B"])
    assert not unknown.can_retain and unknown.session_id is None
    (known,) = cleanup_cases(manager, session_ids=["B", "A"])
    assert known.session_id == "A" and known.can_retain and not known.can_retry_cleanup
    with pytest.raises(WorkspaceConflict, match="unverified"):
        resolve_cleanup(
            manager,
            known.case_id,
            action="retain",
            session_exists=sessions.exists,
            session_ids=["B"],
        )
    resolve_cleanup(
        manager, known.case_id, action="retain", session_exists=sessions.exists, session_ids=["A"]
    )
    manager.preflight(manager.plan("A"))
    assert (manager.plan("A").path / "keep").read_bytes() == b"original"


def test_logical_delete_without_worker_can_be_checked_while_runtime_is_unavailable(
    tmp_path: Path,
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    target = manager.ensure(manager.plan("A"))
    with pytest.raises(Interrupted), manager.deleting_session("A", session_exists=lambda: True):
        raise Interrupted
    service = WorkspaceRecoveryService(manager, None)
    try:
        with workspace_owner(manager.store.directory, target.key):
            assert recheck_resources(service)[0].state == "running"
        assert not recheck_resources(service)
        assert cleanup_cases(manager)[0].can_retain
        assert target.path.is_dir()
    finally:
        service.close()


@contextmanager
def _open(
    root: Path, monkeypatch: pytest.MonkeyPatch, instance: str = "new"
) -> Iterator[WorkspaceRecoveryService]:
    monkeypatch.setattr(lifecycle, "capture_boot_observation", lambda: "current")
    monkeypatch.setattr(WorkspaceRecoveryService, "_tracks_owned_jobs", True)
    runtime = CommandRuntime(
        None,
        codex_home=root / "home",
        execution_root=root / "exec",
        lifecycle_dir=root / "life",
        runtime_instance_id=instance,
    )
    recovery = WorkspaceRecoveryService(WorkspaceManager(root / "workspaces"), runtime)
    try:
        runtime._lifecycle.require_available()
        recovery._executor.shutdown(wait=True)
        yield recovery
    finally:
        recovery.close()
        runtime.close()


def test_orphan_host_and_writer_require_two_trusted_boot_observations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    target = manager.ensure(manager.plan("A"))
    other = manager.ensure(manager.plan("B"))
    manager.store.begin_host_use("missing")
    manager.use(target, "missing", "host", ["."])
    manager.store.begin_host_use("current", runtime_instance_id="new")
    with _open(tmp_path, monkeypatch) as service:
        for _ in range(2):
            assert {r.action for r in resource_blockers(manager)} == {"recheck"}
        monkeypatch.setattr(boot, "capture_boot_observation", lambda: None)
        assert {r.action for r in recheck_resources(service)} == {"recheck"}
        monkeypatch.setattr(boot, "capture_boot_observation", lambda: "A")
        blockers = recheck_resources(service)
        assert {r.kind for r in blockers if r.action == "restart_system"} == {"writer", "host"}
        assert [r.operation_id for r in blockers if r.action == "recheck"] == ["current"]
        manager.store.finish_host_use("current", resource_state="not_created")
    with _open(tmp_path, monkeypatch, "reopen") as service:
        for relation in ("same", "unknown", "changed"):
            monkeypatch.setattr(boot, "capture_boot_observation", lambda: "next")

            def compare(old: str, new: str, selected: str = relation) -> str:
                assert old == "A" and new == "next"
                return selected

            monkeypatch.setattr(boot, "compare_boot_observations", compare)
            manager.preflight(other)
            if relation != "changed":
                assert len(recheck_resources(service)) == 2
                with pytest.raises(WorkspaceConflict, match="unbounded_host"):
                    manager.begin_cleanup(other, "other")
        assert not recheck_resources(service)
        assert not manager.store.snapshot(target.key, target.binding).uses
        assert manager.begin_cleanup(other, "other").status == "running"


def test_reused_reservation_does_not_inherit_old_boot_witness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    manager.store.begin_host_use("reused", runtime_instance_id="old")
    with _open(tmp_path, monkeypatch) as service:
        monkeypatch.setattr(boot, "capture_boot_observation", lambda: "A")
        assert recheck_resources(service)[0].action == "restart_system"
        manager.store.finish_host_use("reused", resource_state="closed")
        manager.store.begin_host_use("reused", runtime_instance_id="different")
        monkeypatch.setattr(boot, "capture_boot_observation", lambda: "B")
        monkeypatch.setattr(boot, "compare_boot_observations", lambda old, new: "changed")
        assert resource_blockers(manager)[0].action == "recheck"
        assert recheck_resources(service)[0].action == "restart_system"
        assert len(manager.store.unbounded_host_uses()) == 1


def test_orphan_count_requires_owner_release_and_restart_before_settlement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    target = manager.ensure(manager.plan("A"))
    manager.store.begin_maintenance(
        target.key, target.binding, "count", kind="maintenance", count_runtime="old"
    )
    manager.store.mark_count_dispatch(target.key, target.binding, "count", "old", "worker")
    monkeypatch.setattr(boot, "capture_boot_observation", lambda: "A")
    with _open(tmp_path, monkeypatch) as service:
        with workspace_owner(manager.store.directory, target.key):
            assert recheck_resources(service)[0].action == "recheck"
        assert recheck_resources(service)[0].action == "restart_system"
        with pytest.raises(WorkspaceConflict, match="maintenance_in_progress"):
            manager.store.begin_host_use("external")
    with _open(tmp_path, monkeypatch, "restarted") as service:
        monkeypatch.setattr(boot, "capture_boot_observation", lambda: "B")
        monkeypatch.setattr(boot, "compare_boot_observations", lambda old, new: "changed")
        with workspace_owner(manager.store.directory, target.key):
            assert recheck_resources(service)
        assert not recheck_resources(service)
        receipt = manager.store.snapshot(target.key, target.binding).receipt
        assert receipt and receipt.status == "partial"
        assert receipt.last_error == "workspace_recovery_outcome_unknown"
        manager.store.begin_host_use("external")
        manager.store.finish_host_use("external", resource_state="not_created")


@pytest.mark.parametrize("bound", [True, False])
def test_v7_interrupted_intent_survives_upgrade_before_first_reconciliation(
    tmp_path: Path,
    bound: bool,
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    if bound:
        target = manager.ensure(manager.plan("A"))
        (target.path / "asset").write_bytes(b"original")
    with pytest.raises(Interrupted), manager.deleting_session("A", session_exists=lambda: True):
        raise Interrupted
    # Restore the exact pre-migration SQLite columns with the real interrupted
    # receipt still present. Neither the old intent nor binding is reconstructed.
    with manager.store._db() as db:
        db.execute("DROP TABLE cleanup_subjects")
        for table in ("uses", "unbounded_host_uses", "count_attempts", "operation_intents"):
            db.execute(f"ALTER TABLE {table} DROP COLUMN boot_observation")
        for table in ("operation_intents", "count_attempts"):
            db.execute(f"ALTER TABLE {table} DROP COLUMN workers_restarted")
        db.execute("ALTER TABLE empty_cleanups DROP COLUMN retained")
        db.execute("PRAGMA user_version=7")
    upgraded = WorkspaceManager(manager.workspaces_root)
    (pending,) = cleanup_cases(upgraded)
    assert not pending.can_retain and pending.session_id == "A"
    service = WorkspaceRecoveryService(upgraded, None)
    try:
        service.reconcile_cleanup("A")
    finally:
        service.close()
    reopened = WorkspaceManager(manager.workspaces_root)
    (case,) = cleanup_cases(reopened)
    assert case.can_retain and case.case_id == pending.case_id
    resolve_cleanup(reopened, case.case_id, action="retain", session_exists=lambda sid: sid == "A")
    reopened.preflight(reopened.plan("A"))
    if bound:
        assert (reopened.plan("A").path / "asset").read_bytes() == b"original"


def test_unverified_session_or_corrupt_subject_never_authorizes_cleanup(tmp_path: Path) -> None:
    manager, _ = _interrupt(tmp_path, deleted=True)
    (case,) = cleanup_cases(manager)

    def unavailable(sid: str) -> bool:
        assert sid == "A"
        raise OSError("session store unavailable")

    with pytest.raises(OSError, match="unavailable"):
        resolve_cleanup(manager, case.case_id, action="retry_cleanup", session_exists=unavailable)
    with manager.store._db() as db:
        subject = json.loads(db.execute("SELECT subject FROM cleanup_subjects").fetchone()[0])
        subject["session_id"] = "B"
        db.execute("UPDATE cleanup_subjects SET subject=?", (json.dumps(subject),))
    with pytest.raises(WorkspaceConflict, match="scope_mismatch"):
        resolve_cleanup(
            manager, case.case_id, action="retry_cleanup", session_exists=lambda sid: False
        )
    assert (manager.plan("A").path / "keep").read_bytes() == b"original"


def test_public_count_without_index_waits_for_owner_then_only_releases_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    target = manager.ensure(manager.plan("A"))
    op = "wrec_" + "a" * 32
    manager.store.begin_maintenance(
        target.key, target.binding, op, kind="maintenance", count_runtime="old", public_count=True
    )
    monkeypatch.setattr(boot, "capture_boot_observation", lambda: None)
    with _open(tmp_path, monkeypatch) as service:
        with service._index().owner(op):
            assert recheck_resources(service)
        assert not recheck_resources(service)
        (attempt,) = manager.store.count_attempts()
        assert attempt.projection and attempt.projection["phase"] == "count_not_dispatched"
        assert "usage_status" not in attempt.projection
        assert not service._index().path.exists()
        manager.store.begin_host_use("external")
        manager.store.finish_host_use("external", resource_state="not_created")


@pytest.mark.skipif(os.name != "nt", reason="Windows private cleanup grant")
def test_missing_cleanup_grant_worker_does_not_replay_deletion_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.session_workspaces.coordination import Receipt

    manager = WorkspaceManager(tmp_path / "workspaces")
    scope = manager.ensure(manager.plan("A"))
    (scope.path / "asset").write_bytes(b"preserve")

    def unknown(target: WorkspaceScope, receipt: Receipt) -> dict[str, object]:
        seed = json.dumps(
            (target.key, receipt.operation_id, str(receipt.attempt)), separators=(",", ":")
        )
        op = f"clean_{hashlib.sha256(seed.encode()).hexdigest()[:32]}_delete"
        manager.store.mark_intent_dispatch(target.key, "delete", op, "previous", "lost-worker")
        return {"worker_execution": "unknown"}

    monkeypatch.setattr(
        manager,
        "_remove_workspace",
        lambda target: (CleanupObservation("failed", 0, 5), "workspace_cleanup_access_denied"),
    )
    with manager.deleting_session("A", session_exists=lambda: False, grant_for_cleanup=unknown):
        pass
    monkeypatch.setattr(boot, "capture_boot_observation", lambda: "A")
    with _open(tmp_path, monkeypatch) as service:
        assert recheck_resources(service)[0].action == "restart_system"
        assert not cleanup_cases(manager)[0].can_retry_cleanup
    with _open(tmp_path, monkeypatch, "rebooted") as service:
        monkeypatch.setattr(boot, "capture_boot_observation", lambda: "B")
        monkeypatch.setattr(boot, "compare_boot_observations", lambda old, new: "changed")
        assert not recheck_resources(service)
        assert not manager.store.pending_intents(scope.key)
        assert (scope.path / "asset").read_bytes() == b"preserve"
        assert cleanup_cases(manager)[0].can_retry_cleanup
        manager.store.begin_host_use("released")
        manager.store.finish_host_use("released", resource_state="closed")
