from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock
from uuid import uuid4

import pytest
from agent.session_workspaces.coordination import WorkspaceConflict
from agent_bridge.routes.workspace_recovery import register_workspace_routes
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from agent import Event, JsonlSessionStore, Session

KEY = "00000000-0000-4000-8000-000000000190"
BASE = "/v1/sessions/s1/workspace-recoveries"
FAILURE = "session_workspace_usage_unavailable"
WORKSPACE = {"reason": "access_denied", "recovery_state": "requires_confirmation"}


@pytest.fixture
def recovery(tmp_path: Path) -> tuple[TestClient, JsonlSessionStore, Mock, SimpleNamespace]:
    store = JsonlSessionStore(tmp_path / "sessions")
    for sid in ("s1", "s2", "inner"):
        store.create(
            Session.new(
                "fixture",
                "fixture",
                "offline/model",
                session_id=sid,
                origin_kind="inner_world" if sid == "inner" else None,
            )
        )
    service = Mock(available=True)
    service.start.return_value = {"session_id": "s1", "operation_id": "op1", "status": "running"}
    runtime = SimpleNamespace(
        persistent_store=store, workspace_recovery=service, command_runtime=object()
    )
    router = APIRouter(prefix="/v1")
    register_workspace_routes(router, cast(Any, runtime))
    app = FastAPI()
    app.include_router(router)
    return TestClient(app), store, service, runtime


def record(
    store: JsonlSessionStore,
    *,
    sid: str = "s1",
    host_id: str | None = "tool-a",
    provider_id: str = "call-1",
    name: str = "exec_command",
    process_status: str = "not_started",
    workspace: dict[str, str] = WORKSPACE,
) -> None:
    ids = {"tool_call_id": provider_id}
    if host_id:
        ids["event_tool_call_id"] = host_id
    for kind, fields in (
        ("tool_call_request", {"args": {"cmd": "echo fixture"}}),
        (
            "tool_call_result",
            {
                "is_error": True,
                "error_code": FAILURE,
                "content": json.dumps(
                    {
                        "error": FAILURE,
                        "process_status": process_status,
                        "workspace": workspace,
                    }
                ),
            },
        ),
    ):
        store.append_event(
            sid,
            Event(
                type=cast(Any, kind),
                uuid=uuid4().hex,
                ts=datetime.now(UTC),
                payload={**ids, "tool_name": name, **fields},
            ),
        )


@pytest.mark.parametrize("tool", ["exec_command", "host_process_start"])
def test_recovery_uses_only_the_host_call_id_and_owned_session(recovery: Any, tool: str) -> None:
    client, store, service, _ = recovery
    record(store, name=tool)
    record(store, name=tool, provider_id="call-1", host_id="tool-b", process_status="exited")
    record(store, name=tool, provider_id="call-2", host_id="tool-c", process_status="unknown")
    record(store, name="write_stdin", provider_id="call-3", host_id="tool-d")
    payload = {"tool_call_id": "tool-a", "request_key": KEY}
    assert client.post(BASE.replace("s1", "s2"), json=payload).status_code == 409
    assert client.post(BASE, json={**payload, "tool_call_id": "call-1"}).status_code == 409
    assert client.post(BASE, json={**payload, "tool_call_id": "tool-b"}).status_code == 409
    assert client.post(BASE, json={**payload, "tool_call_id": "tool-c"}).status_code == 409
    assert client.post(BASE, json={**payload, "tool_call_id": "tool-d"}).status_code == 409
    assert client.post(BASE, json={**payload, "path": "fixture/private"}).status_code == 422
    assert client.post(BASE, json={**payload, "request_key": "not-a-uuid"}).status_code == 422
    service.start.assert_not_called()
    assert client.post(BASE, json=payload).status_code == 202
    service.start.assert_called_once_with("s1", "tool-a", KEY)
    service.get.return_value = {"session_id": "s1", "operation_id": "op1", "status": "verified"}
    assert client.get(BASE + "/op1").json()["status"] == "verified"
    assert client.get(BASE.replace("s1", "s2") + "/op1").status_code == 404
    assert client.get(BASE + "/op2").status_code == 404


def test_recovery_rejects_unavailable_or_read_only_sessions_and_stale_failures(
    recovery: Any,
) -> None:
    client, store, service, runtime = recovery
    body = {"tool_call_id": "tool-a", "request_key": KEY}
    record(store, sid="inner")
    assert client.post(BASE.replace("s1", "inner"), json=body).status_code == 409
    assert client.post(BASE.replace("s1", "unknown"), json=body).status_code == 404
    record(store, workspace={**WORKSPACE, "recovery_state": "blocked"})
    assert client.post(BASE, json=body).status_code == 409
    service.available = False
    assert client.post(BASE, json=body).status_code == 503
    service.available = True
    runtime.command_runtime = None
    assert client.post(BASE, json=body).status_code == 503
    service.start.assert_not_called()


def test_unique_legacy_call_requires_a_matching_private_service_record(recovery: Any) -> None:
    client, store, service, _ = recovery
    record(store, host_id=None, provider_id="old-call")
    service.start.side_effect = KeyError("no private record")
    body = {"tool_call_id": "old-call", "request_key": KEY}
    assert client.post(BASE, json=body).status_code == 409
    service.start.assert_called_once_with("s1", "old-call", KEY)
    record(store, host_id=None, provider_id="old-call")
    assert client.post(BASE, json=body).status_code == 409
    assert service.start.call_count == 1


def test_admin_prepare_accepts_only_existing_session_operation_and_idempotency_key(
    recovery: Any,
) -> None:
    client, _, service, _ = recovery
    url = BASE + "/op1/admin-request"
    body = {"request_key": KEY}
    for field in ("path", "sid", "capability", "selected", "operation_id", "request_id"):
        assert client.post(url, json={**body, field: "other"}).status_code == 422
    assert client.post(url.replace("s1", "inner"), json=body).status_code == 409
    assert client.post(url.replace("s1", "missing"), json=body).status_code == 404
    service.prepare_admin.assert_not_called()
    service.prepare_admin.return_value = {
        "session_id": "s1",
        "operation_id": "op1",
        "admin_request_id": uuid4().hex,
    }
    assert client.post(url, json=body).status_code == 202
    service.prepare_admin.assert_called_once_with("s1", "op1", KEY)
    service.prepare_admin.side_effect = WorkspaceConflict("workspace_admin_operation_missing")
    assert client.post(url.replace("s1", "s2"), json=body).status_code == 404
    service.prepare_admin.side_effect = WorkspaceConflict("workspace_admin_already_requested")
    assert client.post(url, json=body).status_code == 409
    service.prepare_admin.side_effect = WorkspaceConflict("workspace_admin_unavailable")
    assert client.post(url, json=body).status_code == 503


def test_bridge_uses_one_workspace_authority_for_the_configured_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.paths import command_workspaces_dir, workspace_state_dir
    from agent_bridge.assembly import build_runtime
    from agent_bridge.settings import BridgeSettings

    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "default-profile"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-test")
    profile = tmp_path / "selected-profile"
    runtime = build_runtime(
        BridgeSettings(
            sessions_dir=profile / "sessions",
            personas_dir=profile / "personas",
            attachments_dir=profile / "attachments",
            memory_enabled=False,
            im_enabled=False,
        )
    )
    try:
        manager = runtime.workspace_manager
        assert manager is not None and runtime.workspace_recovery is not None
        assert manager.workspaces_root == command_workspaces_dir(profile)
        assert manager.store.directory == workspace_state_dir(profile)
        assert not manager.store.directory.is_relative_to(manager.workspaces_root)
        files = cast(Any, runtime.tool_registry.get("session_files")).service
        assert files.workspace_manager is manager
        assert files._workspace_recovery is runtime.workspace_recovery
        auto_files = runtime.persistent_session_manager._session_file_service
        assert (
            auto_files is not None and auto_files._workspace_recovery is runtime.workspace_recovery
        )
        assert runtime.persistent_session_manager._workspace_manager is manager
        assert runtime.persistent_session_manager._workspace_recovery is runtime.workspace_recovery
        command = cast(Any, runtime.tool_registry.get("exec_command"))
        assert command._workspaces is manager
        assert command._workspace_recovery is runtime.workspace_recovery
    finally:
        runtime.close()
