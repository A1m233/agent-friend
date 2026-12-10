"""Exercise public maintenance routes with real private journals, leases and receipts."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.session_workspaces.types import AccessFailure, Usage
from agent.sessions.manager import SessionManager
from agent.sessions.store import session_cleanup_guard
from agent_bridge.routes.workspace_recovery import register_workspace_routes
from agent_bridge.session_turns import SessionTurnCoordinator
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agent import JsonlSessionStore, Session

BASE = "/v1/workspace-maintenance"
DENIED = Usage("unknown", 0, 0, AccessFailure("access_denied", "private/dir", 5, 13))
OK = Usage("compliant", 1, 4)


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


def test_background_failure_survives_restart_without_conversation_write_authority(
    fixture: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, runtime, service = fixture
    manager = service.manager
    scope = manager.ensure(manager.plan("inner"))
    notifications = []
    service.set_failure_listener(lambda sid, episode: notifications.append((sid, episode)))
    assert service.note_failure("inner", "c1", scope, failure=DENIED.failure)
    assert service.note_workspace_failure(
        "inner", source="attachment", binding=scope.binding, failure=DENIED.failure
    )
    assert service.note_failure("inner", "c2", scope, source="screenshot", failure=DENIED.failure)
    assert len(set(notifications)) == 1
    episode = notifications[0][1]
    assert service.unresolved_episodes() == {episode: "inner"}
    snapshot = client.get(BASE)
    assert snapshot.status_code == 200 and "private/dir" not in snapshot.text
    data = snapshot.json()
    assert {f["source"] for f in data["failures"]} == {"command", "attachment", "screenshot"}
    assert all(f["origin_kind"] == "inner_world" for f in data["failures"])
    assert {s["session_id"] for s in data["sessions"]} == {"inner", "normal"}
    key = {"request_key": str(uuid4())}
    assert (
        client.post(
            "/v1/sessions/inner/workspace-recoveries", json={**key, "tool_call_id": "c1"}
        ).status_code
        == 409
    )
    paths = [BASE + "/failures/" + f["fault_id"] + "/recoveries" for f in data["failures"]]
    assert client.post(paths[0], json={**key, "path": "arbitrary"}).status_code == 422
    assert client.post(BASE + "/failures/forged/recoveries", json=key).status_code == 404
    monkeypatch.setattr(manager, "inspect", lambda *a, **kw: OK)
    response = client.post(paths[0], json=key)
    assert response.status_code == 202, response.text
    oid = response.json()["operation_id"]
    url = BASE + "/operations/" + oid
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if client.get(url).json()["status"] == "verified":
            break
        time.sleep(0.02)
    assert client.get(url).json()["status"] == "verified"
    assert client.post(paths[1], json={"request_key": str(uuid4())}).json()["operation_id"] == oid
    assert client.post(url + "/admin-request", json={**key, "selected": ["x"]}).status_code == 422
    service.close()
    reopened = Recovery(WorkspaceManager(manager.workspaces_root), None)
    runtime.workspace_recovery = reopened
    try:
        restored = client.get(BASE).json()["failures"]
        assert len(restored) == 3 and all(f["resolved"] for f in restored)
        assert all(f["operation"]["operation_id"] == oid for f in restored)
        assert not reopened.unresolved_episodes()
        assert client.post(paths[0], json=key).json()["operation_id"] == oid
        assert client.get(url).json()["status"] == "verified"
        assert reopened.note_failure("inner", "c3", scope, failure=DENIED.failure)
        episodes = reopened.unresolved_episodes()
        assert len(episodes) == 1 and episode not in episodes
    finally:
        reopened.close()


def test_legacy_observations_use_catalog_and_recheck_only_the_selected_root(
    fixture: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, runtime, service = fixture
    manager = service.manager
    scope = manager.ensure(manager.plan("normal"))
    assert service.note_failure("normal", "old", scope, failure=DENIED.failure)
    with service._index().record() as state:
        record = next(iter(state["faults"].values()))
        for field in ("source", "session_id", "episode_id", "tool_call_id"):
            record.pop(field)
    result = client.get(BASE).json()["failures"]
    assert len(result) == 1 and result[0]["source"] == "legacy"
    assert result[0]["session_id"] == "normal" and "tool_call_id" not in result[0]
    check = BASE + "/recheck"
    assert client.post(check, json={"session_id": "other"}).status_code == 404
    assert (
        client.post(check, json={"session_id": "inner"}).json()["inspection"]["status"] == "absent"
    )
    assert not manager.plan("inner").path.exists()
    assert (
        client.post(check, json={"session_id": "normal"}).json()["inspection"]["status"]
        == "compliant"
    )
    assert client.get(BASE).json()["failures"][0]["resolved"]
    monkeypatch.setattr(manager, "inspect", lambda *a, **kw: DENIED)
    assert (
        client.post(check, json={"session_id": "normal"}).json()["inspection"]["reason"]
        == "access_denied"
    )
    assert len(service.unresolved_episodes()) == 1
    runtime.persistent_store.delete("normal")
    assert client.get(BASE).json()["failures"] == []
    assert (
        client.post(
            BASE + "/failures/" + result[0]["fault_id"] + "/recoveries",
            json={"request_key": str(uuid4())},
        ).status_code
        == 404
    )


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
        assert manager.preflight(scope).status == "compliant"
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


def test_lost_or_replaced_root_never_becomes_an_empty_healthy_workspace(fixture: Any) -> None:
    client, _, service = fixture
    manager = service.manager
    scope = manager.ensure(manager.plan("normal"))
    assert service.note_failure("normal", "call", scope, failure=DENIED.failure)
    original = scope.path.with_name("preserved")
    scope.path.rename(original)
    for expected in ("workspace_root_missing", "workspace_root_changed"):
        response = client.post(BASE + "/recheck", json={"session_id": "normal"})
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["error"] == expected
        assert service.unresolved_episodes()
        if expected == "workspace_root_missing":
            scope.path.mkdir()
    assert not service.note_workspace_failure(
        "normal", source="attachment", binding=scope.binding, failure=DENIED.failure
    )
    assert original.exists() and scope.path.exists()
