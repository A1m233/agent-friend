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
@pytest.mark.parametrize("host_id", ["tool-a", None])
def test_retired_chat_actions_never_change_permissions(
    recovery: Any, tool: str, host_id: str | None
) -> None:
    client, store, service, _ = recovery
    record(store, name=tool, host_id=host_id)
    body = {"request_key": KEY}
    for url, payload in (
        (BASE, {**body, "tool_call_id": host_id or "call-1"}),
        (BASE + "/op1/admin-request", body),
    ):
        for _ in range(2):
            reply = client.post(url, json=payload)
            assert reply.status_code == 410
            assert reply.json()["detail"] == {"error": "workspace_count_retired"}
        assert client.post(url, json={**payload, "path": "private"}).status_code == 422
        assert client.post(url, json={**payload, "request_key": "invalid"}).status_code == 422
    service.start.assert_not_called()
    service.prepare_admin.assert_not_called()


def test_old_receipt_still_requires_the_original_session_and_operation(recovery: Any) -> None:
    client, _, service, runtime = recovery
    service.get.return_value = {"session_id": "s1", "operation_id": "op1", "status": "failed"}
    url = BASE + "/op1"
    assert client.get(url).json() == service.get.return_value
    assert client.get(url.replace("s1", "s2")).status_code == 404
    assert client.get(BASE + "/op2").status_code == 404
    assert client.get(url.replace("s1", "inner")).status_code == 409
    assert client.get(url.replace("s1", "missing")).status_code == 404
    service.get.side_effect = WorkspaceConflict("workspace_state_unavailable")
    assert client.get(url).status_code == 503
    runtime.command_runtime = None
    assert client.get(url).status_code == 503
    service.start.assert_not_called()
    service.prepare_admin.assert_not_called()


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
        auto_files = runtime.persistent_session_manager._session_file_service
        assert auto_files is not None and auto_files.workspace_manager is manager
        assert runtime.persistent_session_manager._workspace_manager is manager
        assert runtime.persistent_session_manager._workspace_recovery is runtime.workspace_recovery
        command = cast(Any, runtime.tool_registry.get("exec_command"))
        assert command._workspaces is manager
        assert command._workspace_recovery is runtime.workspace_recovery
    finally:
        runtime.close()
