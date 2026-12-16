"""Exercise public maintenance routes with real private journals, leases and receipts."""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from agent.session_workspaces.coordination import WorkspaceConflict
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.sessions.manager import SessionManager
from agent.sessions.store import session_cleanup_guard
from agent_bridge.routes.workspace_recovery import register_workspace_routes
from agent_bridge.session_turns import SessionTurnCoordinator
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agent import JsonlSessionStore, Session

BASE = "/v1/workspace-maintenance"


class Recovery(WorkspaceRecoveryService):
    _tracks_owned_jobs = True

    @property
    def available(self) -> bool:
        return self.manager.state_available and not self._closed


def _session(sid: str) -> Session:
    return Session.new(
        "fixture",
        "fixture",
        "offline/model",
        session_id=sid,
        origin_kind="inner_world" if sid == "inner" else None,
    )


@pytest.fixture
def fixture(tmp_path: Path) -> Iterator[tuple[TestClient, SimpleNamespace, Recovery]]:
    store = JsonlSessionStore(tmp_path / "sessions")
    for sid in ("normal", "inner"):
        store.create(_session(sid))
    manager = WorkspaceManager(tmp_path / "workspaces")
    service = Recovery(manager, None)
    sessions = SessionManager(store, workspace_manager=manager, workspace_recovery=service)
    runtime = SimpleNamespace(
        persistent_store=store,
        workspace_recovery=service,
        command_runtime=object(),
        persistent_session_manager=sessions,
        turn_coordinator=SessionTurnCoordinator(),
        agent_runtime=None,
    )
    router = APIRouter(prefix="/v1")
    register_workspace_routes(router, cast(Any, runtime))
    app = FastAPI()
    app.include_router(router)
    try:
        with TestClient(app) as client:
            yield client, runtime, service
    finally:
        sessions.close()
        service.close()


def test_maintenance_reports_incompatible_store_without_changing_it(fixture: Any) -> None:
    client, runtime, service = fixture
    database = service.manager.state_directory / "workspaces.db"
    with closing(sqlite3.connect(database)) as db:
        db.execute("PRAGMA user_version=999")
    before = database.read_bytes()
    runtime.workspace_recovery = Recovery(WorkspaceManager(service.manager.workspaces_root), None)
    try:
        response = client.get(BASE)
        assert response.status_code == 503
        assert response.json()["detail"] == {
            "error": "workspace_state_unavailable",
            "state_reason": "incompatible",
            "message": "当前版本的 AF 无法识别工作区管理数据。请保留原文件，使用兼容版本的 AF 打开。",
        }
        assert database.read_bytes() == before
    finally:
        runtime.workspace_recovery.close()


@pytest.mark.parametrize(
    ("reason", "action"),
    [
        ("busy", "稍后刷新"),
        ("corrupt", "导出诊断包"),
        ("access_denied", "权限"),
        ("identity_changed", "核对应用数据目录"),
        ("unavailable", None),
        ("private/path", None),
        (None, None),
    ],
)
def test_only_catalog_reports_known_state_reasons(
    fixture: Any, monkeypatch: pytest.MonkeyPatch, reason: str | None, action: str | None
) -> None:
    client, _, _ = fixture

    def unavailable(_manager: object) -> None:
        raise WorkspaceConflict(
            "workspace_state_unavailable",
            state_reason=cast(Any, reason),
            database_identity=(1, 2, 3, 4),
        )

    monkeypatch.setattr("agent_bridge.routes.workspace_maintenance.resource_blockers", unavailable)
    monkeypatch.setattr("agent_bridge.routes.workspace_maintenance.recheck_resources", unavailable)
    response = client.get(BASE)
    assert response.status_code == 503
    expected = {"error": "workspace_state_unavailable"}
    detail = response.json()["detail"]
    if reason and action:
        assert action in detail.pop("message")
        expected["state_reason"] = reason
    assert detail == expected
    reply = client.post(BASE + "/recheck", json={})
    assert reply.status_code == 503
    assert reply.json()["detail"] == {"error": "workspace_state_unavailable"}


def test_retired_maintenance_actions_leave_old_receipts_readable(fixture: Any) -> None:
    client, runtime, service = fixture
    manager = service.manager
    scope = manager.ensure(manager.plan("inner"))
    fault, operation = "a" * 64, "wrec_" + uuid4().hex
    bound = {"scope_key": scope.key, "binding": asdict(scope.binding), "created": 1.0}
    with service._index().record() as journal:
        journal["faults"][fault] = {
            **bound,
            "first_failure": {"kind": "access_denied", "relative_path": "private/dir"},
            "source": "post_exit",
            "episode_id": fault,
        }
        journal["operations"][operation] = {
            **bound,
            "session_id": "inner",
            "fault_key": fault,
            "operation_id": operation,
            "status": "failed",
            "phase": "complete",
            "version": 2,
            "error_code": "workspace_count_retry_exhausted",
        }
    service.close()
    reopened = Recovery(WorkspaceManager(manager.workspaces_root), None)
    runtime.workspace_recovery = reopened
    try:
        before = reopened._index().path.read_bytes()
        snapshot = client.get(BASE)
        assert snapshot.status_code == 200 and "private/dir" not in snapshot.text
        data = snapshot.json()
        assert data["failures"] == []
        assert {s["session_id"] for s in data["sessions"]} == {"inner", "normal"}
        url = BASE + "/operations/" + operation
        assert client.get(url + "0").status_code == 404
        old = client.get(url)
        assert old.status_code == 200 and "private/dir" not in old.text
        assert old.json()["status"] == "failed"
        assert old.json()["operation_id"] == operation
        assert not old.json().get("admin_recovery_available")
        for path in (BASE + "/failures/" + fault + "/recoveries", url + "/admin-request"):
            key = {"request_key": str(uuid4())}
            assert client.post(path, json={**key, "path": "arbitrary"}).status_code == 422
            for _ in range(2):
                reply = client.post(path, json=key)
                assert reply.status_code == 410
                assert reply.json()["detail"] == {"error": "workspace_count_retired"}
        assert reopened._index().path.read_bytes() == before
    finally:
        reopened.close()


def test_recheck_only_observes_resources_and_does_not_walk_the_selected_root(
    fixture: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _, service = fixture
    manager = service.manager
    scope = manager.ensure(manager.plan("normal"))
    manager.store.begin_use(scope.key, scope.binding, "proc1", domain="sandbox", roots=["."])
    original = os.scandir

    def deny(path: Any = ".") -> Any:
        if not isinstance(path, int) and Path(path) == scope.path:
            pytest.fail("maintenance must not scan unrelated workspace contents")
        return original(path)

    monkeypatch.setattr(os, "scandir", deny)
    check = BASE + "/recheck"
    assert client.post(check, json={"session_id": "other"}).status_code == 404
    (blocker,) = client.get(BASE).json()["blockers"]
    assert blocker["kind"] == "writer" and blocker["session_id"] == "normal"
    for body in ({}, {"session_id": "inner"}, {"session_id": "normal"}):
        reply = client.post(check, json=body)
        assert reply.status_code == 200
        assert reply.json() == {"blockers": [blocker]}
    assert not manager.plan("inner").path.exists()
    manager.store.finish_use(scope.key, scope.binding, "proc1", resource_state="closed")
    assert client.post(check, json={}).json() == {"blockers": []}


@pytest.mark.parametrize("deleted", [False, True])
def test_retained_cleanup_requires_the_matching_decision_and_an_idle_session(
    fixture: Any, deleted: bool
) -> None:
    client, runtime, service = fixture
    store = runtime.persistent_store
    manager = service.manager
    scope = manager.ensure(manager.plan("normal"))
    asset = scope.path / "original"
    asset.write_bytes(b"keep")

    class Crash(BaseException):
        pass

    with (
        pytest.raises(Crash),
        manager.deleting_session("normal", session_exists=lambda: store.exists("normal")),
    ):
        if deleted:
            store.delete("normal")
        raise Crash
    service.reconcile_cleanup("normal")
    (case,) = client.get(BASE).json()["cleanups"]
    assert case["can_retain"] is not deleted and case["can_retry_cleanup"] is deleted
    url = BASE + "/cleanups/" + case["case_id"]
    chosen, other = ("retry_cleanup", "retain") if deleted else ("retain", "retry_cleanup")
    assert client.post(url, json={"action": other}).status_code in (404, 409)
    assert client.post(url, json={"action": chosen, "session_id": "inner"}).status_code == 422
    with runtime.turn_coordinator.try_hold("normal"):
        assert client.post(url, json={"action": chosen}).status_code == 409
    assert asset.read_bytes() == b"keep"
    result = client.post(url, json={"action": chosen})
    assert result.status_code == 200, result.text
    assert result.json()["status"] == ("complete" if deleted else "retained")
    assert store.exists("normal") is not deleted and asset.exists() is not deleted
    if not deleted:
        manager.preflight(scope)
        assert manager.ensure(manager.plan("normal")) == scope
    assert client.post(url, json={"action": chosen}).status_code == 409
    assert client.get(BASE).json()["cleanups"] == []


def test_cleanup_guard_prevents_same_id_recreation_across_store_instances(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    peer = JsonlSessionStore(store.base_dir)
    done = threading.Event()
    entered = threading.Event()

    def recreate() -> None:
        entered.set()
        peer.create(_session("normal"))
        done.set()

    with session_cleanup_guard(store, "normal"):
        thread = threading.Thread(target=recreate)
        thread.start()
        assert entered.wait(2) and not done.wait(0.35)
        assert not store.exists("normal")
    thread.join(5)
    assert done.is_set() and store.exists("normal")


def test_recheck_does_not_claim_replaced_or_missing_roots_are_compliant(fixture: Any) -> None:
    client, _, service = fixture
    manager = service.manager
    scope = manager.ensure(manager.plan("normal"))
    original = scope.path.with_name("preserved")
    scope.path.rename(original)
    for exists in (False, True):
        if exists:
            scope.path.mkdir()
        response = client.post(BASE + "/recheck", json={"session_id": "normal"})
        assert response.status_code == 200 and response.json() == {"blockers": []}
        assert scope.path.exists() is exists and original.exists()
