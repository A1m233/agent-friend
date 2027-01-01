"""Desktop run lifecycle query and precise cancellation routes."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import AsyncGenerator
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from agent.runtime import AgentRuntime, RunCancelResult, RunSnapshot
from fastapi import APIRouter, FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse

from ..assembly import BridgeRuntime
from ..protocols.streaming import BridgeStream

if TYPE_CHECKING:
    from ..lifecycle import BridgeLifecycleController

DESKTOP_TEXT_CONTROL_SCOPE = "desktop_text"


def _snapshot_payload(snapshot: RunSnapshot) -> dict[str, Any]:
    return dataclasses.asdict(snapshot)


def register_routes(app: FastAPI, runtime: BridgeRuntime) -> None:
    router = APIRouter(prefix="/v1", tags=["runs"])

    @router.get("/sessions/{session_id}/usage")
    async def session_usage(session_id: str, draft: bool = False) -> StreamingResponse:
        # A hidden WebView can retain EventSource while the desktop is already
        # waiting for this service to exit. Wake the connection on its own loop.
        loop = asyncio.get_running_loop()
        stopping = asyncio.Event()

        def wake() -> None:
            with suppress(RuntimeError):  # An already closed loop has no live connection.
                loop.call_soon_threadsafe(stopping.set)

        async def events() -> AsyncGenerator[bytes, None]:
            # The connection itself owns this token. Late disconnects cannot
            # release a newer connection, and multiple windows hold separate tokens.
            # A frozen editor may leave its transport alive without user activity.
            # Draft claims expire independently of keepalives. Voice owns a pin
            # until the actual call disconnects.
            with runtime.session_residency.using(session_id, draft=draft):
                if not stopping.is_set():
                    yield b"data: ready\n\n"
                while not stopping.is_set():
                    try:
                        await asyncio.wait_for(stopping.wait(), timeout=5)
                    except TimeoutError:
                        yield b": keepalive\n\n"

        controller: BridgeLifecycleController | None = getattr(
            app.state, "lifecycle_controller", None
        )
        release = controller.track_subscription(wake) if controller is not None else lambda: None
        return BridgeStream(events(), on_close=release)

    def _agent_runtime() -> AgentRuntime:
        if runtime.agent_runtime is None:
            raise HTTPException(
                status_code=503,
                detail={"error": "runtime_unavailable", "message": "运行服务暂不可用。"},
            )
        return runtime.agent_runtime

    @router.get("/sessions/{session_id}/requests")
    def list_requests(
        session_id: str, pending_scheduled: bool = Query(False, alias="pendingScheduled")
    ) -> dict[str, Any]:
        service = runtime.session_request_service
        if pending_scheduled and service is not None:
            return {
                "requests": service.store.pending_scheduled(session_id),
                "pendingScheduled": True,
            }
        return {"requests": service.store.list(session_id) if service else []}

    @router.get("/runs")
    def list_runs(
        include_recent_terminal: bool = Query(True, alias="includeRecentTerminal"),
    ) -> dict[str, Any]:
        engine = _agent_runtime()
        snapshots = engine.list_run_snapshots(include_recent_terminal=include_recent_terminal)
        return {
            "runtime": engine.runtime_identity.to_public_dict(),
            "runs": [_snapshot_payload(snapshot) for snapshot in snapshots],
        }

    @router.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        snapshot = _agent_runtime().get_run_snapshot(run_id)
        if snapshot is None:
            raise HTTPException(
                status_code=404,
                detail={"error": "run_not_found", "message": "运行记录不存在或已过期。"},
            )
        return _snapshot_payload(snapshot)

    @router.get("/runs/{run_id}/events")
    def get_run_events(
        run_id: str,
        after_seq: int = Query(0, alias="afterSeq", ge=0),
    ) -> dict[str, Any]:
        agent_runtime = _agent_runtime()
        snapshot = agent_runtime.get_run_snapshot(run_id)
        journal = agent_runtime.listeners.run_event_journal(run_id, after_seq=after_seq)
        if snapshot is None or journal is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": "run_events_not_found",
                    "message": "运行事件不存在、已过期或属于其它运行实例。",
                },
            )
        if snapshot.runtime_instance_id != journal.runtime_instance_id:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "run_runtime_mismatch",
                    "message": "运行事件属于其它运行实例，请刷新运行状态。",
                },
            )
        return dataclasses.asdict(journal)

    @router.get("/sessions/{session_id}/runtime-snapshot")
    def get_session_runtime_snapshot(session_id: str) -> dict[str, Any]:
        agent_runtime = _agent_runtime()
        runs = agent_runtime.list_run_snapshots(session_ids=(session_id,))
        approvals = (
            [
                request.to_dict()
                for request in runtime.approval_broker.pending_for_session(session_id)
            ]
            if runtime.approval_broker is not None
            else []
        )
        command_processes = (
            [
                snapshot.to_dict()
                for snapshot in runtime.command_runtime.snapshots(session_id=session_id)
            ]
            if runtime.command_runtime is not None
            else []
        )
        return {
            "runtime": agent_runtime.runtime_identity.to_public_dict(),
            "sessionRuntime": runtime.persistent_session_manager.runtime_state_diagnostics(
                session_id
            ),
            "runs": [_snapshot_payload(snapshot) for snapshot in runs],
            "approvals": approvals,
            "commandProcesses": command_processes,
        }

    @router.post("/sessions/{session_id}/runs/{run_id}/cancel")
    def cancel_run(
        session_id: str,
        run_id: str,
        expected_runtime_instance_id: str | None = Query(None, alias="expectedRuntimeInstanceId"),
    ) -> dict[str, Any]:
        agent_runtime = _agent_runtime()
        if (
            expected_runtime_instance_id is not None
            and expected_runtime_instance_id != agent_runtime.runtime_identity.bridge_instance_id
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "run_runtime_mismatch",
                    "message": "运行服务已变化，请刷新运行状态。",
                },
            )
        result, snapshot = agent_runtime.cancel_run(
            run_id,
            expected_session_id=session_id,
            required_control_scope=DESKTOP_TEXT_CONTROL_SCOPE,
            terminal_wait=0.1,
        )
        if result is RunCancelResult.NOT_FOUND:
            raise HTTPException(
                status_code=404,
                detail={"error": "run_not_found", "message": "运行记录不存在或已过期。"},
            )
        if result is RunCancelResult.SESSION_MISMATCH:
            raise HTTPException(
                status_code=409,
                detail={"error": "run_session_mismatch", "message": "运行不属于当前会话。"},
            )
        if result is RunCancelResult.SCOPE_MISMATCH:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "run_not_desktop_controllable",
                    "message": "该运行需要从原入口停止。",
                },
            )
        if snapshot is None:  # pragma: no cover - defensive invariant
            raise HTTPException(status_code=500, detail="run snapshot unavailable")
        if result is RunCancelResult.FINALIZING:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "run_finalizing",
                    "message": "正在保存运行结果，请等待原运行结束。",
                },
            )
        return {"result": result, "run": _snapshot_payload(snapshot)}

    app.include_router(router)
