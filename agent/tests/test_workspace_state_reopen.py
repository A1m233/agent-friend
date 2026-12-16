"""A transient lock at startup must not strand a live workspace service."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Barrier
from typing import Any, cast
from unittest.mock import Mock

import pytest
from agent.command_runtime import CommandRuntime
from agent.command_runtime.lifecycle.store import LifecycleRecord
from agent.session_workspaces.coordination import WorkspaceConflict, WorkspaceStore
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService


@contextmanager
def _busy(database: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # Keep the real SQLite writer. Shorten just the fixture's wait before SQLITE_BUSY.
    connect = sqlite3.connect

    def quick_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        kwargs["timeout"] = 0.03
        return cast(sqlite3.Connection, connect(*args, **kwargs))

    with closing(connect(database)) as writer, monkeypatch.context() as patch:
        writer.execute("BEGIN IMMEDIATE")
        patch.setattr(sqlite3, "connect", quick_connect)
        yield


@pytest.mark.parametrize("opened", [False, True], ids=["open", "startup-reconciliation"])
def test_same_manager_and_service_resume_after_startup_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, opened: bool
) -> None:
    monkeypatch.setattr(WorkspaceRecoveryService, "_tracks_owned_jobs", True)
    root = tmp_path / "workspaces"
    original = WorkspaceManager(root)
    scope = original.ensure(original.plan("A"))
    database = original.state_directory / "workspaces.db"
    for operation in ("closed", "uncertain"):
        original.use(scope, operation, "sandbox", (".",), runtime_instance_id="old")
    runtime = Mock(spec=CommandRuntime, available=True, windows_sandbox_ready=True)
    runtime.prior_command_records.return_value = (
        LifecycleRecord("closed", "old", phase="finished", resource_state="closed"),
    )
    caplog.set_level(logging.INFO, logger="agent.session_workspaces")
    with _busy(database, monkeypatch):
        manager = original if opened else WorkspaceManager(root)
        assert manager.state_available is opened
        recovery = WorkspaceRecoveryService(manager, cast(CommandRuntime, runtime))
        with pytest.raises(WorkspaceConflict, match="workspace_state_unavailable") as busy:
            manager.preflight(scope)
        assert busy.value.state_reason == "busy"
        with pytest.raises(WorkspaceConflict, match="workspace_state_unavailable") as catalog:
            recovery.require_reconciled_store()
        assert catalog.value.state_reason == "busy"
        assert not manager.state_available
        assert runtime.prior_command_records.call_count == int(opened)
    with closing(recovery):
        barrier = Barrier(6)

        def resume(i: int) -> None:
            barrier.wait(timeout=5)
            if i % 2:
                manager.preflight(scope)
            else:
                recovery.require_reconciled_store()
            uses = manager.store.snapshot(scope.key, scope.binding).uses
            assert [use.operation_id for use in uses] == ["uncertain"]

        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(resume, range(6)))
        assert manager.state_available and recovery.available
        assert manager.state_failure is None
        assert runtime.prior_command_records.call_count == 1 + int(opened)
        runtime.start_process.assert_not_called()
        assert "busy" in caplog.text and "reopened" in caplog.text
        assert str(database) not in caplog.text


def test_reopened_manager_preserves_unsettled_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = WorkspaceManager(tmp_path / "workspaces")
    scope = original.ensure(original.plan("A"))
    receipt = original.store.begin_maintenance(
        scope.key, scope.binding, "interrupted", kind="maintenance"
    )
    with _busy(original.state_directory / "workspaces.db", monkeypatch):
        manager = WorkspaceManager(original.workspaces_root)
        assert not manager.state_available
        recovery = WorkspaceRecoveryService(manager, None)
    with closing(recovery):
        recovery.require_reconciled_store()
        with pytest.raises(WorkspaceConflict, match="workspace_maintenance_pending"):
            manager.preflight(scope)
        with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
            manager.store.begin_host_use("host")
        assert manager.store.snapshot(scope.key, scope.binding).receipt == receipt
        manager.preflight(manager.plan("B"))


@pytest.mark.parametrize("stage", ["reconcile_command_uses", "count_attempts", "pending_intents"])
def test_transient_error_after_database_open_rechecks_startup_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    monkeypatch.setattr(WorkspaceRecoveryService, "_tracks_owned_jobs", True)
    manager = WorkspaceManager(tmp_path / "workspaces")
    scope = manager.ensure(manager.plan("A"))
    manager.use(scope, "uncertain", "sandbox", (".",), runtime_instance_id="old")
    original = manager.store
    runtime = Mock(spec=CommandRuntime, available=True, windows_sandbox_ready=True)
    runtime.prior_command_records.return_value = ()
    observed = 0
    check = getattr(WorkspaceStore, stage)

    def fail_once(store: WorkspaceStore, *args: Any, **kwargs: Any) -> Any:
        nonlocal observed
        observed += 1
        if observed == 1:
            raise WorkspaceConflict("workspace_state_unavailable", state_reason="busy")
        return check(store, *args, **kwargs)

    monkeypatch.setattr(WorkspaceStore, stage, fail_once)
    with closing(WorkspaceRecoveryService(manager, cast(CommandRuntime, runtime))) as recovery:
        assert observed == 1
        old = original.snapshot(scope.key, scope.binding).uses
        assert [u.operation_id for u in old] == ["uncertain"]
        recovery.require_reconciled_store()
        recovery.require_reconciled_store()
        assert observed == 2
        assert manager.store.snapshot(scope.key, scope.binding).uses == old
        runtime.start_process.assert_not_called()


@pytest.mark.parametrize("kind", ["incompatible", "corrupt"])
def test_classify_unreadable_state_without_overwriting_it(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "workspaces"
    original = WorkspaceManager(root)
    database = original.state_directory / "workspaces.db"
    if kind == "incompatible":
        with closing(sqlite3.connect(database)) as db:
            db.execute("PRAGMA user_version=999")
    else:
        database.write_bytes(b"not a workspace database" * 64)
    before = database.read_bytes()
    manager = WorkspaceManager(root)
    with pytest.raises(WorkspaceConflict, match=r"^workspace_state_unavailable$") as failure:
        manager.ensure(manager.plan("B"))
    assert not root.exists() and database.read_bytes() == before
    assert failure.value.state_reason == manager.state_failure == kind


@pytest.mark.parametrize("replacement", ["missing", "other", "truncated"])
def test_busy_state_must_not_be_replaced_during_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    root = tmp_path / "workspaces"
    first = WorkspaceManager(root)
    target = first.ensure(first.plan("A"))
    database = first.state_directory / "workspaces.db"
    with _busy(database, monkeypatch):
        manager = WorkspaceManager(root)
        assert not manager.state_available
    if replacement == "truncated":
        database.write_bytes(b"")
    else:
        database.rename(tmp_path / "original.db")
        if replacement == "other":
            other = WorkspaceManager(tmp_path / "other", tmp_path / "other-state")
            database.write_bytes((other.state_directory / "workspaces.db").read_bytes())
    before = database.read_bytes() if database.exists() else None
    with pytest.raises(WorkspaceConflict, match="workspace_state_unavailable"):
        manager.preflight(target)
    assert (database.read_bytes() if database.exists() else None) == before
    assert manager.state_failure in ("identity_changed", "corrupt")
