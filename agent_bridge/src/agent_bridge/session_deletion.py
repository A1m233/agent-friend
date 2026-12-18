"""Bridge-owned cleanup and receipts for permanent session deletion."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
from threading import Event
from typing import TYPE_CHECKING, Any
from uuid import UUID

from agent.sessions.deletion import CleanupSteps, DeletionPendingError, DeletionRejectedError
from agent.sessions.deletion_journal import DeleteOperation
from agent.sessions.errors import (
    ArchiveSelectionChangedError,
    SessionNotFoundError,
    SessionWriterConflictError,
)
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .attachment_reconciliation import reconcile_attachments
from .errors import build_openai_error_envelope, map_exception

if TYPE_CHECKING:
    from .assembly import BridgeRuntime
    from .session_turns import SessionTurnCoordinator


def cleanup_steps(runtime: BridgeRuntime) -> CleanupSteps:
    steps: CleanupSteps = {}
    if exposure := runtime.message_exposure:
        steps["message_exposure"] = lambda sid, _: exposure.store.delete_session(sid)
    if companionship := runtime.companionship:

        def forget(sid: str, _: str) -> None:
            if companionship.store.read()["inner_session_id"] == sid:
                if runtime.session_delivery:
                    runtime.session_delivery.cancel_source(sid)
                companionship.cancel_active()
            companionship.store.forget_session(sid)

        steps["companionship"] = forget
    if delivery := runtime.session_delivery:
        steps["delivery"] = lambda sid, _: delivery.store.forget_session(sid)
    if tasks := runtime.scheduled_task_store:

        def pause(sid: str, _: str) -> None:
            tasks.pause_for_target(sid, "target_session_missing")

        steps["scheduled_tasks"] = pause
    if notification := runtime.notification_service:
        steps["notifications"] = lambda sid, _: notification.invalidate_session(sid)
    if environments := runtime.execution_environment_manager:
        steps["execution_environment"] = lambda sid, _: environments.delete_session(sid)
    if runtime.attachment_store is not None:

        def reconcile(_sid: str, _operation: str) -> None:
            if reconcile_attachments(runtime, Event()) is None:
                raise DeletionPendingError("附件引用暂不可核对")

        steps["attachments"] = reconcile
    return steps


def _pending(operation: DeleteOperation) -> dict[str, Any]:
    return {
        "operation_id": operation.operation_id,
        "kind": operation.kind,
        "selection": operation.selection,
        "status": "pending",
        "targets": [
            {
                "session_id": target.session_id,
                "phase": "selected" if target.phase == "reserved" else target.phase,
            }
            for target in operation.targets
        ],
    }


class EmptyVoiceCleanup(BaseModel):
    creation_identity: UUID
    operation_id: UUID


class OwnedVoiceCleanup(EmptyVoiceCleanup):
    expected_session_created_at: datetime


def _receipt(operation: DeleteOperation) -> dict[str, Any]:
    if operation.kind in {"single", "empty_voice"}:
        (target,) = operation.targets
        return {
            "session_id": target.session_id,
            "deleted": True,
            "workspace_cleanup": target.workspace,
        }
    return {
        "deleted": len(operation.targets),
        "session_ids": [t.session_id for t in operation.targets],
        "workspace_cleanup": {t.session_id: t.workspace for t in operation.targets},
    }


def register_delete_routes(
    router: APIRouter, runtime: BridgeRuntime, title_edits: SessionTurnCoordinator
) -> None:
    manager = runtime.persistent_session_manager

    def execute(
        kind: str,
        selection: str,
        operation_id: UUID | None,
        expected_creation: UUID | None = None,
        voice_created_at: datetime | None = None,
    ) -> Any:
        try:
            with ExitStack() as stack:
                reserved: list[str] = []

                def reserve(sid: str) -> None:
                    if runtime.agent_runtime is not None:
                        stack.enter_context(
                            runtime.agent_runtime.try_reserve_session_mutation(
                                sid, cancel_queued=kind != "empty_voice"
                            )
                        )
                    stack.enter_context(runtime.turn_coordinator.try_hold(sid))
                    stack.enter_context(title_edits.try_hold(sid))
                    reserved.append(sid)
                    if kind == "empty_voice":
                        owners = runtime.voice_calls
                        valid = (
                            not owners.has_owner(sid)
                            if voice_created_at is None
                            else owners.matches(sid, voice_created_at, str(operation_id))
                        )
                        if not valid:
                            # The deletion journal is already owned and reserved by run().
                            manager.deletions.journal.reject_selection(str(operation_id))
                            raise DeletionRejectedError("原通话已失效")

                operation = manager.deletions.run(
                    kind,
                    selection,
                    operation_id=str(operation_id) if operation_id else None,
                    expected_creation=expected_creation,
                    reserve=reserve,
                    cleanup=cleanup_steps(runtime),
                )
                for sid in reserved:
                    runtime.voice_calls.forget(sid)
            result = _receipt(operation)
            if operation_id:
                result["operation_id"] = operation.operation_id
            return JSONResponse(content=result, headers={"X-Operation-ID": operation.operation_id})
        except DeletionRejectedError as exc:
            raise HTTPException(
                status_code=409, detail={"error": "deletion_rejected", "message": str(exc)}
            ) from exc
        except (ArchiveSelectionChangedError, SessionWriterConflictError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DeletionPendingError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            error = map_exception(exc)
            return JSONResponse(
                status_code=error.http_status, content=build_openai_error_envelope(error)
            )

    @router.delete("/sessions/archived")
    def delete_archived(q: str = "", operation_id: UUID | None = None) -> Any:
        return execute("archived", q.strip().casefold(), operation_id)

    @router.delete("/sessions/{session_id}")
    def delete_session(session_id: str, operation_id: UUID | None = None) -> Any:
        return execute("single", session_id, operation_id)

    @router.post("/sessions/{session_id}/cleanup-empty-voice")
    def cleanup_empty_voice(session_id: str, body: EmptyVoiceCleanup) -> Any:
        return execute("empty_voice", session_id, body.operation_id, body.creation_identity)

    @router.post("/voice/sessions/{session_id}/cleanup-empty-voice")
    def cleanup_owned_voice(session_id: str, body: OwnedVoiceCleanup) -> Any:
        return execute(
            "empty_voice",
            session_id,
            body.operation_id,
            body.creation_identity,
            body.expected_session_created_at,
        )

    @router.get("/session-deletions/{operation_id}")
    def status(operation_id: UUID) -> Any:
        operation = manager.deletions.journal.lookup(str(operation_id))
        if operation is None:
            raise HTTPException(status_code=404, detail="找不到删除操作")
        if any(target.phase == "rejected" for target in operation.targets):
            return JSONResponse(
                status_code=409,
                content=_pending(operation)
                | {
                    "status": "rejected",
                    "detail": {"error": "deletion_rejected", "message": "原删除范围已变化"},
                },
            )
        if any(target.phase != "done" for target in operation.targets):
            return JSONResponse(status_code=202, content=_pending(operation))
        return _receipt(operation) | {"operation_id": operation.operation_id}

    @router.get("/session-deletions")
    def pending(kind: str, selection: str = "") -> Any:
        if kind not in {"single", "archived"}:
            raise HTTPException(status_code=422, detail="未知的删除操作范围")
        if kind == "archived":
            selection = selection.strip().casefold()
        return {
            "operations": [
                _pending(op) for op in manager.deletions.journal.pending(kind, selection)
            ]
        }
