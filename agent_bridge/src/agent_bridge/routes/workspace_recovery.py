"""Session-bound confirmation and observation of host-owned workspace recovery."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from uuid import UUID

from agent.session_workspaces.coordination import WorkspaceConflict
from agent.sessions.reading import EventFilter, session_reader
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from agent import SessionNotFoundError

from .workspace_maintenance import register_maintenance_routes

if TYPE_CHECKING:
    from agent.session_workspaces.recovery import WorkspaceRecoveryService

    from ..assembly import BridgeRuntime


class WorkspaceRecoveryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_call_id: str = Field(min_length=1, max_length=192, pattern=r"^[A-Za-z0-9_.:-]+$")
    request_key: UUID


class AdminRecoveryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: UUID


def _service(runtime: BridgeRuntime, session_id: str) -> WorkspaceRecoveryService:
    service = runtime.workspace_recovery
    if not runtime.command_runtime or service is None:
        raise HTTPException(503, detail="workspace recovery unavailable")
    try:
        session = session_reader(runtime.persistent_store).identity(session_id)
    except SessionNotFoundError as exc:
        raise HTTPException(404, detail="session not found") from exc
    except ValueError as exc:
        raise HTTPException(409, detail="session identity changed; reload the session") from exc
    if session.origin_kind == "inner_world":
        raise HTTPException(409, detail="read-only session")
    return service


def _confirmable(runtime: BridgeRuntime, session_id: str, call_id: str) -> bool:
    with session_reader(runtime.persistent_store).snapshot(session_id) as read:
        rows = read.events(
            EventFilter(kinds=("tool_call_result",), event_tool_call_id=call_id), limit=2
        )
        if not rows:
            # Legacy items used the provider ID only. A current event cannot be
            # authorized using its provider alias, including when aliases repeat.
            rows = read.events(
                EventFilter(kinds=("tool_call_result",), tool_call_id=call_id), limit=2
            )
            if any(event.payload.get("event_tool_call_id") for _, event in rows):
                return False
    if len(rows) != 1:
        return False
    result = rows[0][1].payload
    failure = "session_workspace_usage_unavailable"
    if (
        result.get("tool_name") not in ("exec_command", "host_process_start")
        or result.get("is_error") is not True
    ):
        return False
    if result.get("error_code") != failure or not isinstance(result.get("content"), str):
        return False
    try:
        payload = json.loads(result["content"])
    except ValueError:
        return False
    if not isinstance(payload, dict) or payload.get("error") != failure:
        return False
    workspace = payload.get("workspace")
    return (
        payload.get("process_status") == "not_started"
        and isinstance(workspace, dict)
        and workspace.get("reason") == "access_denied"
        and workspace.get("recovery_state") == "requires_confirmation"
    )


def register_workspace_routes(router: APIRouter, runtime: BridgeRuntime) -> None:
    register_maintenance_routes(router, runtime)

    @router.post("/sessions/{session_id}/workspace-recoveries", status_code=202)
    def start(session_id: str, body: WorkspaceRecoveryBody) -> dict[str, object]:
        service = _service(runtime, session_id)
        if not service.available:
            raise HTTPException(503, detail="workspace recovery unavailable")
        try:
            if not _confirmable(runtime, session_id, body.tool_call_id):
                raise HTTPException(409, detail="no confirmable workspace failure for this call")
            # Only the service owns the original scope. Never derive a repair path
            # or access rights from the request or the historical tool result.
            snapshot = service.start(session_id, body.tool_call_id, str(body.request_key))
        except SessionNotFoundError as exc:
            raise HTTPException(404, detail="session not found") from exc
        except WorkspaceConflict as exc:
            status = (
                503
                if exc.code
                in {
                    "workspace_state_unavailable",
                    "workspace_recovery_state_unavailable",
                    "workspace_recovery_unavailable",
                }
                else 409
            )
            raise HTTPException(status, detail={"error": exc.code}) from exc
        except (KeyError, ValueError) as exc:
            raise HTTPException(
                409, detail="workspace recovery request is stale or unavailable"
            ) from exc
        if snapshot.get("session_id") != session_id or not snapshot.get("operation_id"):
            raise HTTPException(
                409, detail="workspace recovery receipt does not match this session"
            )
        return snapshot

    @router.get("/sessions/{session_id}/workspace-recoveries/{operation_id}")
    def get(session_id: str, operation_id: str) -> dict[str, object]:
        try:
            snapshot = _service(runtime, session_id).get(session_id, operation_id)
        except WorkspaceConflict as exc:
            raise HTTPException(503, detail={"error": exc.code}) from exc
        if (
            snapshot is None
            or snapshot.get("session_id") != session_id
            or snapshot.get("operation_id") != operation_id
        ):
            raise HTTPException(404, detail="workspace recovery not found")
        return snapshot

    @router.post(
        "/sessions/{session_id}/workspace-recoveries/{operation_id}/admin-request", status_code=202
    )
    def prepare_admin(
        session_id: str, operation_id: str, body: AdminRecoveryBody
    ) -> dict[str, object]:
        try:
            snapshot = _service(runtime, session_id).prepare_admin(
                session_id, operation_id, str(body.request_key)
            )
        except WorkspaceConflict as exc:
            if exc.code == "workspace_admin_operation_missing":
                raise HTTPException(404, detail="workspace recovery not found") from exc
            unavailable = {
                "workspace_admin_unavailable",
                "workspace_state_unavailable",
                "workspace_recovery_state_unavailable",
            }
            raise HTTPException(
                503 if exc.code in unavailable else 409, detail={"error": exc.code}
            ) from exc
        if (
            snapshot.get("session_id") != session_id
            or snapshot.get("operation_id") != operation_id
            or not snapshot.get("admin_request_id")
        ):
            raise HTTPException(
                409, detail="workspace recovery receipt does not match this operation"
            )
        return snapshot
