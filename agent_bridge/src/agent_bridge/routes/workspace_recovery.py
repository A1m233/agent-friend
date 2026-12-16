"""Read historical recovery receipts. Obsolete clients cannot start new count workers."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from agent.session_workspaces.coordination import WorkspaceConflict
from agent.sessions.reading import session_reader
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from agent import SessionNotFoundError

from .workspace_maintenance import register_maintenance_routes

if TYPE_CHECKING:
    from agent.session_workspaces.recovery import WorkspaceRecoveryService

    from ..assembly import BridgeRuntime


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_key: UUID


class WorkspaceRecoveryBody(Confirmation):
    tool_call_id: str = Field(min_length=1, max_length=192, pattern=r"^[A-Za-z0-9_.:-]+$")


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


def register_workspace_routes(router: APIRouter, runtime: BridgeRuntime) -> None:
    register_maintenance_routes(router, runtime)

    # Retain request validation for old desktop clients. Neither a historical
    # tool result nor a saved operation grants permission to change an ACL.
    @router.post("/sessions/{session_id}/workspace-recoveries", include_in_schema=False)
    def retired_chat_action(body: WorkspaceRecoveryBody) -> None:
        raise HTTPException(410, detail={"error": "workspace_count_retired"})

    @router.post(
        "/sessions/{session_id}/workspace-recoveries/{operation_id}/admin-request",
        include_in_schema=False,
    )
    @router.post("/workspace-maintenance/failures/{fault_id}/recoveries", include_in_schema=False)
    @router.post(
        "/workspace-maintenance/operations/{operation_id}/admin-request", include_in_schema=False
    )
    def retired_action(body: Confirmation) -> None:
        raise HTTPException(410, detail={"error": "workspace_count_retired"})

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
