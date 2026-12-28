"""Native control endpoints. SSE never carries an operation or its result."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agent.product_info.releases import summarize_user_changes
from agent.tools.builtin.product_info import GetProductInfoTool
from agent.tools.builtin.product_info.update import ManageAppUpdateTool
from fastapi import APIRouter, FastAPI, Header, HTTPException

from .protocol import Completion, InstallStatusRequest, Instance, SnapshotRequest
from .relay import AppUpdateRelay

if TYPE_CHECKING:
    from ..lifecycle import BridgeLifecycleController


def register_routes(app: FastAPI, controller: BridgeLifecycleController) -> None:
    runtime = controller.runtime
    relay = AppUpdateRelay(runtime)
    controller.track_subscription(relay.close)
    if runtime.agent_runtime is not None:
        runtime.agent_runtime.add_cancel_observer(relay.cancel_run)
    if ManageAppUpdateTool.name in runtime.tool_registry:
        tool = runtime.tool_registry.get(ManageAppUpdateTool.name)
        if isinstance(tool, ManageAppUpdateTool):
            tool.handler = relay.invoke

    router = APIRouter(prefix="/internal/app-updates", include_in_schema=False)

    def authorize(payload: Instance, token: str | None) -> None:
        controller.authorize(token)
        if payload.instanceId != runtime.runtime_identity.bridge_instance_id:
            raise HTTPException(status_code=409, detail="stale_instance")

    @router.post("/installed-notes")
    def installed_notes(
        payload: Instance, x_agent_friend_lifecycle_token: str | None = Header(default=None)
    ) -> dict[str, Any]:
        authorize(payload, x_agent_friend_lifecycle_token)
        if GetProductInfoTool.name not in runtime.tool_registry:
            return {"result": None}
        reader = runtime.tool_registry.get(GetProductInfoTool.name)
        if not isinstance(reader, GetProductInfoTool):
            return {"result": None}
        # Use the same verified installation interval and release cache as chat.
        info = reader.service.query("changes", timeout_seconds=5)
        changes = info["changelog"]
        summary = summarize_user_changes(changes)
        if summary is None:
            return {"result": None}
        notes, complete = summary
        return {
            "result": {
                "fromVersion": changes["from_version"],
                "version": changes["to_version"],
                "buildId": info["current"]["build_id"],
                "notes": notes,
                "complete": complete,
            }
        }

    @router.post("/snapshot")
    def snapshot(
        payload: SnapshotRequest, x_agent_friend_lifecycle_token: str | None = Header(default=None)
    ) -> dict[str, bool]:
        authorize(payload, x_agent_friend_lifecycle_token)
        if not relay.sync(payload.snapshot):
            raise HTTPException(status_code=409, detail="stale_instance")
        return {"ok": True}

    @router.post("/claim")
    def claim(
        payload: Instance, x_agent_friend_lifecycle_token: str | None = Header(default=None)
    ) -> dict[str, Any]:
        authorize(payload, x_agent_friend_lifecycle_token)
        return {"request": relay.claim()}

    @router.post("/complete")
    def complete(
        payload: Completion, x_agent_friend_lifecycle_token: str | None = Header(default=None)
    ) -> dict[str, bool]:
        authorize(payload, x_agent_friend_lifecycle_token)
        if not relay.complete(payload):
            raise HTTPException(status_code=409, detail="stale_request")
        return {"ok": True}

    @router.post("/install-status")
    def install_status(
        payload: InstallStatusRequest,
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, str | int]:
        authorize(payload, x_agent_friend_lifecycle_token)
        return relay.install_status(payload.id)

    app.include_router(router)
