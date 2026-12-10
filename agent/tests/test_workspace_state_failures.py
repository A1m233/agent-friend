"""Fail closed at the workspace database, upgrade and individual receipt boundaries."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agent.command_runtime import CommandRuntime
from agent.command_runtime.lifecycle import store as lifecycle
from agent.session_workspaces.coordination import (
    CleanupObservation,
    WorkspaceConflict,
    WorkspaceStore,
)
from agent.session_workspaces.intent_reconciliation import cleanup_cases, recheck_resources
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceScope
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.sessions import JsonlSessionStore, Session


class LostOwner(BaseException):
    pass


def _interrupted(tmp_path: Path) -> tuple[WorkspaceManager, WorkspaceScope]:
    manager = WorkspaceManager(tmp_path / "workspaces", tmp_path / "private")
    target = manager.ensure(manager.plan("A"))
    (target.path / "asset").write_bytes(b"keep")
    with pytest.raises(LostOwner), manager.deleting_session("A", session_exists=lambda: True):
        raise LostOwner
    return manager, target


def _reopen(manager: WorkspaceManager) -> WorkspaceManager:
    return WorkspaceManager(manager.workspaces_root, manager.state_directory)


def _observe(manager: WorkspaceManager) -> None:
    service = WorkspaceRecoveryService(manager, None)
    try:
        service.reconcile_cleanup("A")
    finally:
        service.close()


def test_damaged_workspace_database_preserves_bytes_and_never_grants_a_fresh_root(
    tmp_path: Path,
) -> None:
    manager, target = _interrupted(tmp_path)
    old = manager.store.pending_intents()
    database = manager.state_directory / "workspaces.db"
    original = database.read_bytes()
    damaged = b"invalid header!!" + original[16:]
    database.write_bytes(damaged)
    for _ in range(2):
        unavailable = _reopen(manager)
        assert not unavailable.state_available
        with pytest.raises(WorkspaceConflict, match="workspace_state_unavailable"):
            unavailable.preflight(target)
        new = unavailable.plan("B")
        with pytest.raises(WorkspaceConflict, match="workspace_state_unavailable"):
            unavailable.ensure(new)
        with unavailable.verified_read_scope(unavailable.plan("A")):
            assert (target.path / "asset").read_bytes() == b"keep"
        assert not new.path.exists() and database.read_bytes() == damaged

    # Only the fixture restores its own exact prior copy. A successful reopen
    # must still honor the original fence rather than treating this as a new DB.
    database.write_bytes(original)
    recovered = _reopen(manager)
    assert recovered.store.pending_intents() == old
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
        recovered.preflight(target)
    assert recovered.preflight(recovered.plan("B")).status == "compliant"


def test_v8_write_failure_rolls_back_ddl_and_receipt_then_reopens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, target = _interrupted(tmp_path)
    database = manager.state_directory / "workspaces.db"
    with manager.store._db() as db:
        db.execute("DROP TABLE cleanup_subjects")
        for table in ("uses", "unbounded_host_uses", "count_attempts", "operation_intents"):
            db.execute(f"ALTER TABLE {table} DROP COLUMN boot_observation")
        for table in ("operation_intents", "count_attempts"):
            db.execute(f"ALTER TABLE {table} DROP COLUMN workers_restarted")
        db.execute("ALTER TABLE empty_cleanups DROP COLUMN retained")
        db.execute("PRAGMA user_version=7")
        schema = [tuple(r) for r in db.execute("SELECT name,sql FROM sqlite_schema ORDER BY name")]
        old = [tuple(r) for r in db.execute("SELECT * FROM operation_intents")]
        receipts = [tuple(r) for r in db.execute("SELECT * FROM receipts")]
    save = WorkspaceStore._remember_cleanup
    injected: list[bool] = []

    def fail_after_insert(
        db: sqlite3.Connection, key: str, op: str, attempt: int, data: dict[str, Any]
    ) -> None:
        save(db, key, op, attempt, data)
        assert (
            db.in_transaction
            and db.execute("SELECT count(*) FROM cleanup_subjects").fetchone()[0] == 1
        )
        injected.append(True)
        raise sqlite3.OperationalError("interrupted during migration")

    with monkeypatch.context() as patch:
        patch.setattr(WorkspaceStore, "_remember_cleanup", staticmethod(fail_after_insert))
        failed = _reopen(manager)
        assert injected == [True] and not failed.state_available
        with pytest.raises(WorkspaceConflict, match="workspace_state_unavailable"):
            failed.preflight(target)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 7
        assert db.execute("SELECT name,sql FROM sqlite_schema ORDER BY name").fetchall() == schema
        assert db.execute("SELECT * FROM operation_intents").fetchall() == old
        assert db.execute("SELECT * FROM receipts").fetchall() == receipts
    recovered = _reopen(manager)
    _observe(recovered)
    (case,) = cleanup_cases(recovered)
    assert case.session_id == "A" and case.can_retain
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
        recovered.preflight(target)
    assert (target.path / "asset").read_bytes() == b"keep"


@contextmanager
def _maintenance_client(tmp_path: Path, manager: WorkspaceManager) -> Iterator[Any]:
    from agent_bridge.routes.workspace_maintenance import register_maintenance_routes
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    sessions = JsonlSessionStore(tmp_path / "sessions")
    sessions.create(Session.new("fixture", "fixture", "offline/model", session_id="A"))
    service = WorkspaceRecoveryService(manager, None)
    runtime = SimpleNamespace(persistent_store=sessions, workspace_recovery=service)
    router = APIRouter(prefix="/v1")
    register_maintenance_routes(router, cast(Any, runtime))
    app = FastAPI()
    app.include_router(router)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client
    finally:
        service.close()


@pytest.mark.parametrize("invalid", ['{"session_id":', "[]"], ids=["truncated", "wrong-type"])
def test_corrupt_cleanup_subject_returns_a_bounded_error_without_discarding_the_fence(
    tmp_path: Path,
    invalid: str,
) -> None:
    manager, target = _interrupted(tmp_path)
    _observe(manager)
    (case,) = cleanup_cases(manager)
    before = manager.store.cleanup_status(target.key)
    with manager.store._db() as db:
        original = db.execute("SELECT subject FROM cleanup_subjects").fetchone()[0]
        db.execute("UPDATE cleanup_subjects SET subject=?", (invalid,))
    with _maintenance_client(tmp_path, manager) as client:
        base = "/v1/workspace-maintenance"
        responses = [
            client.get(base),
            client.post(base + "/cleanups/" + case.case_id, json={"action": "retain"}),
        ]
    assert (target.path / "asset").read_bytes() == b"keep"
    assert manager.store.cleanup_status(target.key) == before
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
        manager.preflight(target)
    # No mutation is running and it is the subject association, not the
    # disposition/owner facts, that is unavailable. B only needs local admission.
    assert manager.preflight(manager.plan("B")).status == "compliant"
    for response in responses:
        assert response.status_code >= 400 and response.headers["content-type"].startswith(
            "application/json"
        ), [(r.status_code, r.text[:120]) for r in responses]
        assert response.json()["detail"]["error"] == "workspace_state_unavailable"
    with manager.store._db() as db:
        assert db.execute("SELECT subject FROM cleanup_subjects").fetchone()[0] == invalid
        db.execute("UPDATE cleanup_subjects SET subject=?", (original,))
    assert cleanup_cases(_reopen(manager)) == (case,)


@pytest.mark.parametrize("invalid", ["{", "[]", "null", "missing", "0", "1", '"false"', '"true"'])
def test_unknown_cleanup_disposition_cannot_authorize_an_unrestricted_host(
    tmp_path: Path,
    invalid: str,
) -> None:
    manager, target = _interrupted(tmp_path)
    _observe(manager)
    with manager.store._db() as db:
        original = db.execute("SELECT cleanup_result FROM receipts").fetchone()[0]
        facts = json.loads(original)
        assert facts["pending"] is False
        if invalid not in ("{", "[]"):
            if invalid == "missing":
                del facts["pending"]
            else:
                facts["pending"] = json.loads(invalid)
            invalid = json.dumps(facts)
        db.execute("UPDATE receipts SET cleanup_result=? WHERE kind='cleanup'", (invalid,))
    # A global host can mutate A even if it advertises B as its cwd.
    with pytest.raises(
        WorkspaceConflict, match=r"workspace_(state_unavailable|cleanup_unverified)"
    ):
        manager.store.begin_host_use("external")
    assert not manager.store.unbounded_host_uses()
    assert (target.path / "asset").read_bytes() == b"keep"
    with manager.store._db() as db:
        assert db.execute("SELECT cleanup_result FROM receipts").fetchone()[0] == invalid
        db.execute("UPDATE receipts SET cleanup_result=?", (original,))
    # A settled logical failure has no outstanding disposition. Do not annex
    # unrelated host commands into that session's remaining write restriction.
    reopened = _reopen(manager)
    reopened.store.begin_host_use("healthy")
    reopened.store.finish_host_use("healthy", resource_state="not_created")
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
        reopened.preflight(target)


@pytest.mark.parametrize("invalid", ["{", "[]", "{}"])
def test_bad_intent_json_preserves_owner_fence_without_breaking_runtime_assembly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid: str,
) -> None:
    manager, target = _interrupted(tmp_path)
    with manager.store._db() as db:
        original = db.execute("SELECT data FROM operation_intents").fetchone()[0]
        db.execute("UPDATE operation_intents SET data=?", (invalid,))
    monkeypatch.setattr(lifecycle, "capture_boot_observation", lambda: None)
    monkeypatch.setattr(WorkspaceRecoveryService, "_tracks_owned_jobs", True)
    runtime = CommandRuntime(
        None,
        codex_home=tmp_path / "home",
        execution_root=tmp_path / "exec",
        lifecycle_dir=tmp_path / "life",
    )
    try:
        service = WorkspaceRecoveryService(_reopen(manager), runtime)
        try:
            with pytest.raises(WorkspaceConflict, match="workspace_state_unavailable"):
                service.maintenance_failures({})
            with pytest.raises(WorkspaceConflict, match="workspace_state_unavailable"):
                recheck_resources(service)
            with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
                manager.store.begin_host_use("external")
            with manager.store._db() as db:
                assert db.execute("SELECT data FROM operation_intents").fetchone()[0] == invalid
                db.execute("UPDATE operation_intents SET data=?", (original,))
            assert not recheck_resources(service)
            assert service.maintenance_failures({}) == []
            assert cleanup_cases(service.manager)[0].can_retain
        finally:
            service.close()
    finally:
        runtime.close()
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
        manager.preflight(target)
    assert (target.path / "asset").read_bytes() == b"keep"


@pytest.mark.parametrize("replacement", [None, False])
def test_damaged_pending_flag_cannot_release_a_live_cross_session_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: bool | None
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces", tmp_path / "private")
    target = manager.ensure(manager.plan("A"))
    (target.path / "asset").write_bytes(b"keep")
    monkeypatch.setattr(
        manager,
        "_remove_workspace",
        lambda _: (CleanupObservation("partial", 1, 5, True), "workspace_cleanup_access_denied"),
    )
    with manager.deleting_session("A", session_exists=lambda: False):
        pass
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_unverified"):
        manager.store.begin_host_use("before")
    with manager.store._db() as db:
        facts = json.loads(db.execute("SELECT cleanup_result FROM receipts").fetchone()[0])
        assert facts["pending"] is True
        facts["pending"] = replacement
        db.execute("UPDATE receipts SET cleanup_result=?", (json.dumps(facts),))
    reopened = _reopen(manager)
    assert reopened.store.pending_intents(target.key)
    with pytest.raises(
        WorkspaceConflict, match=r"workspace_(state_unavailable|cleanup_unverified)"
    ):
        reopened.store.begin_host_use("after")
    assert not reopened.store.unbounded_host_uses()
    assert (target.path / "asset").read_bytes() == b"keep"
