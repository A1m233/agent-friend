"""Local desktop notification snapshots and validated presentation receipts."""

from __future__ import annotations

from typing import Annotated, Any

from agent.notifications import NotificationConflict, NotificationNotFound
from fastapi import APIRouter, FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..assembly import BridgeRuntime
from ..notifications import NotificationService
from ..notifications.debug import (
    DebugScenario,
    clear_debug_notifications,
    create_debug_notifications,
)


class DeliveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_runtime_instance_id: str | None = Field(
        default=None, alias="expectedRuntimeInstanceId", min_length=1, max_length=200
    )


class PrepareRequest(DeliveryRequest):
    version: int = Field(ge=1)
    window_id: str = Field(alias="windowId", min_length=1, max_length=200)


class PresentedRequest(DeliveryRequest):
    attempt: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=160)
    truncated: bool = False


class DismissRequest(DeliveryRequest):
    version: int = Field(ge=1)
    # Accepted for older desktop clients, but closing never changes sound eligibility.
    silent_replacement_ids: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, alias="silentReplacementIds", max_length=4
    )

    @field_validator("silent_replacement_ids")
    @classmethod
    def unique_replacement_ids(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))


class DebugRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: DebugScenario


def register_routes(app: FastAPI, runtime: BridgeRuntime) -> None:
    router = APIRouter(prefix="/v1/notifications", tags=["notifications"])

    def service(expected_instance: str | None = None) -> NotificationService:
        # A window can lose its original connection while the HTTP request is
        # waiting for service readiness. Never apply its attempt to a new owner.
        if (
            expected_instance is not None
            and expected_instance != runtime.runtime_identity.bridge_instance_id
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "notification_runtime_mismatch",
                    "message": "通知服务已变化，请重新同步。",
                },
            )
        if runtime.notification_service is None:
            raise HTTPException(status_code=503, detail="notifications unavailable")
        return runtime.notification_service

    @router.get("")
    def snapshot(
        since: str | None = None,
        expected_runtime_instance_id: str | None = Query(None, alias="expectedRuntimeInstanceId"),
    ) -> dict[str, Any]:
        return service(expected_runtime_instance_id).snapshot_since(since)

    if runtime.settings.dev_mode:

        @router.post("/debug")
        def create_debug(body: DebugRequest) -> dict[str, Any]:
            return {"notifications": create_debug_notifications(service(), body.scenario)}

        @router.delete("/debug")
        def clear_debug() -> dict[str, Any]:
            try:
                return {"notifications": clear_debug_notifications(service())}
            except (NotificationConflict, NotificationNotFound) as exc:
                raise _error(exc) from exc

    @router.post("/{notification_id}/prepare")
    def prepare(notification_id: str, body: PrepareRequest) -> dict[str, Any]:
        try:
            item = service(body.expected_runtime_instance_id).prepare(
                notification_id, version=body.version, window_id=body.window_id
            )
            wire = item.to_wire()
            return {
                "notification": wire,
                "attempt": item.delivery["attempt"],
                "text": item.text,
                "channel": "pet",
                "navigation": wire["navigation"],
            }
        except (NotificationConflict, NotificationNotFound) as exc:
            raise _error(exc) from exc

    @router.post("/{notification_id}/presented")
    def presented(notification_id: str, body: PresentedRequest) -> dict[str, Any]:
        try:
            item = service(body.expected_runtime_instance_id).presented(
                notification_id, attempt=body.attempt, text=body.text, truncated=body.truncated
            )
            # Older clients must also stay silent on presentation receipts.
            return {"notification": item.to_wire(), "playSound": False}
        except (NotificationConflict, NotificationNotFound) as exc:
            raise _error(exc) from exc

    @router.post("/{notification_id}/dismiss")
    def dismiss(notification_id: str, body: DismissRequest) -> dict[str, Any]:
        try:
            return {
                "notification": service(body.expected_runtime_instance_id)
                .dismiss(
                    notification_id,
                    version=body.version,
                )
                .to_wire()
            }
        except (NotificationConflict, NotificationNotFound) as exc:
            raise _error(exc) from exc

    app.include_router(router)


def _error(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=404 if isinstance(exc, NotificationNotFound) else 409, detail=str(exc)
    )
