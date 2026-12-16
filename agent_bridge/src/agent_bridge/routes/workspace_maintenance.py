"""User maintenance independent of conversational write or tool-execution authority."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Any, Literal

from agent.runtime import SessionBusyError
from agent.session_workspaces.coordination import WorkspaceConflict
from agent.session_workspaces.intent_reconciliation import (
    ResourceBlocker,
    cleanup_cases,
    recheck_resources,
    resource_blockers,
)
from agent.session_workspaces.manager import WorkspaceUnavailable, workspace_name
from agent.sessions.errors import SessionError, SessionNotFoundError, SessionWriterConflictError
from agent.sessions.reading import session_reader
from agent.sessions.store import SessionSummary, navigation_summaries
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from agent.session_workspaces.recovery import WorkspaceRecoveryService

    from ..assembly import BridgeRuntime

_CATALOG_STATE_MESSAGES = {
    "busy": "工作区管理数据正在使用中，请稍后刷新工作区记录。",
    "incompatible": "当前版本的 AF 无法识别工作区管理数据。请保留原文件，使用兼容版本的 AF 打开。",
    "corrupt": "工作区管理数据可能已损坏。请保留原文件并导出诊断包。",
    "access_denied": "无法访问工作区管理数据。请检查应用数据目录的权限和只读设置后重启 AF。",
    "identity_changed": "无法确认原工作区管理文件的身份。请保留现有文件，核对应用数据目录后重启 AF。",
}


class CleanupDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["retain", "retry_cleanup"]


class Recheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str | None = Field(default=None, min_length=1, max_length=512)


@contextmanager
def _maintenance(
    runtime: BridgeRuntime, *, catalog: bool = False
) -> Iterator[WorkspaceRecoveryService]:
    service = runtime.workspace_recovery
    if service is None:
        raise HTTPException(503, detail={"error": "workspace_recovery_unavailable"})
    try:
        yield service
    except (SessionNotFoundError, FileNotFoundError) as exc:
        raise HTTPException(404, detail={"error": "workspace_reference_missing"}) from exc
    except (SessionBusyError, SessionWriterConflictError) as exc:
        raise HTTPException(409, detail={"error": "workspace_in_use"}) from exc
    except WorkspaceConflict as exc:
        status = 409
        if exc.code in {"workspace_recovery_not_found", "workspace_admin_operation_missing"}:
            status = 404
        elif exc.code.endswith(("_unavailable", "_state_invalid", "_state_full")):
            status = 503
        detail = {"error": exc.code}
        # Only the settings catalog needs actionable causes. Never project the
        # database identity, raw exception or new internal reasons by default.
        if (
            catalog
            and exc.code == "workspace_state_unavailable"
            and exc.state_reason in _CATALOG_STATE_MESSAGES
        ):
            detail["state_reason"] = exc.state_reason
            detail["message"] = _CATALOG_STATE_MESSAGES[exc.state_reason]
        raise HTTPException(status, detail=detail) from exc
    except WorkspaceUnavailable as exc:
        raise HTTPException(409, detail={"error": exc.code}) from exc
    except (SessionError, OSError, KeyError, ValueError, TypeError) as exc:
        raise HTTPException(503, detail={"error": "workspace_state_unavailable"}) from exc


def _catalog(runtime: BridgeRuntime) -> dict[str, SessionSummary]:
    return {s.session_id: s for s in navigation_summaries(runtime.persistent_store)}


def _blockers(
    records: tuple[ResourceBlocker, ...], catalog: dict[str, SessionSummary]
) -> list[dict[str, Any]]:
    sessions = {workspace_name(sid): sid for sid in catalog}
    return [
        {
            "kind": item.kind,
            "operation_id": item.operation_id,
            "state": item.state,
            "action": item.action,
            "session_id": sessions.get(item.session_key or ""),
        }
        for item in records
    ]


def _snapshot(result: dict[str, Any] | None, sid: str, operation_id: str) -> dict[str, Any]:
    if not result:
        raise HTTPException(404, detail={"error": "workspace_recovery_not_found"})
    if result.get("session_id") != sid or result.get("operation_id") != operation_id:
        raise WorkspaceConflict("workspace_confirmation_mismatch")
    return result


def register_maintenance_routes(router: APIRouter, runtime: BridgeRuntime) -> None:
    base = "/workspace-maintenance"

    @router.get(base)
    def maintenance() -> dict[str, Any]:
        with _maintenance(runtime, catalog=True) as service:
            service.require_reconciled_store()
            catalog = _catalog(runtime)
            cleanups = []
            for case in cleanup_cases(service.manager, session_ids=catalog):
                sid = case.session_id
                summary = catalog.get(sid) if sid else None
                exists = runtime.persistent_store.exists(sid) if sid else None
                cleanups.append(
                    {
                        "case_id": case.case_id,
                        "session_id": sid,
                        "session_title": summary.title if summary else None,
                        "status": case.status,
                        "error": case.error,
                        "can_retain": case.can_retain and exists is True,
                        "can_retry_cleanup": case.can_retry_cleanup and exists is False,
                    }
                )
            return {
                "available": service.available,
                "sessions": [
                    {"session_id": sid, "session_title": s.title, "origin_kind": s.origin_kind}
                    for sid, s in catalog.items()
                ],
                "failures": [],  # Retained for older clients. No capacity checks to repair.
                "cleanups": cleanups,
                "blockers": _blockers(resource_blockers(service.manager), catalog),
            }

    @router.get(base + "/operations/{operation_id}")
    def operation(operation_id: str) -> dict[str, Any]:
        with _maintenance(runtime) as service:
            sid = service.maintenance_session(operation_id)
            session_reader(runtime.persistent_store).identity(sid)
            return _snapshot(service.get(sid, operation_id), sid, operation_id)

    @router.post(base + "/cleanups/{case_id}")
    def decide(case_id: str, body: CleanupDecision) -> dict[str, object]:
        with _maintenance(runtime) as service, ExitStack() as claims:
            cases = cleanup_cases(service.manager, session_ids=_catalog(runtime))
            case = next((item for item in cases if item.case_id == case_id), None)
            if case is None or not case.session_id:
                raise WorkspaceConflict("workspace_maintenance_changed")
            sid = case.session_id
            if runtime.agent_runtime is not None:
                claims.enter_context(runtime.agent_runtime.try_reserve_session_mutation(sid))
            claims.enter_context(runtime.turn_coordinator.try_hold(sid))
            return runtime.persistent_session_manager.resolve_workspace_cleanup(
                sid, case_id, action=body.action
            )

    @router.post(base + "/recheck")
    def recheck(body: Recheck) -> dict[str, Any]:
        with _maintenance(runtime) as service:
            catalog = _catalog(runtime)
            if body.session_id is not None:
                if body.session_id not in catalog:
                    raise HTTPException(404, detail={"error": "workspace_reference_missing"})
                session_reader(runtime.persistent_store).identity(body.session_id)
            return {"blockers": _blockers(recheck_resources(service), catalog)}
