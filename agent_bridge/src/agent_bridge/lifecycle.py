"""Owner-only lifecycle control plane for the desktop service supervisor."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import asdict
from threading import Lock
from typing import Literal

from agent.runtime.scheduler import RuntimeActivitySnapshot, RuntimeDrainReport
from fastapi import APIRouter, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field
from runtime_config.build_identity import readiness_identity

from .app_updates.guard import BridgeUpdateGuard, UpdateAttempt, UpdatePhase
from .assembly import BridgeRuntime

LIFECYCLE_TOKEN_ENV = "AGENT_FRIEND_LIFECYCLE_TOKEN"
MIGRATION_ONLY_ENV = "AGENT_FRIEND_BRIDGE_MIGRATION_ONLY"


class ControlOperation(BaseModel):
    # Older owners can stop a service without an operation identity. They
    # cannot authorize reopening it.
    purpose: Literal["config_restart", "stop", "exit", "migration"] | None = None
    bridge_instance_id: str | None = Field(default=None, alias="bridgeInstanceId")
    supervisor_generation: int | None = Field(
        default=None, alias="supervisorGeneration", ge=0, strict=True
    )
    operation_generation: int | None = Field(
        default=None, alias="operationGeneration", ge=0, strict=True
    )


class DrainPayload(ControlOperation):
    grace_timeout: float = Field(default=5.0, ge=0.0, le=60.0)
    cancel_timeout: float = Field(default=5.0, ge=0.0, le=60.0)


class BridgeLifecycleController:
    def __init__(
        self,
        runtime: BridgeRuntime,
        *,
        token: str,
        shutdown_callback: Callable[[], None] | None = None,
        migration_only: bool = False,
        maintenance_owned: Callable[[], bool] | None = None,
    ) -> None:
        if not token:
            raise ValueError("lifecycle token cannot be empty")
        self.runtime = runtime
        self._token = token
        self._shutdown_callback = shutdown_callback
        self.migration_only = migration_only
        self._maintenance_owned = maintenance_owned
        self._lock = Lock()
        self._drain_lock = Lock()
        self._generation = -1
        self._resume_generation: int | None = None
        self._current: ControlOperation | None = None
        self._exiting = False
        self._subscription_closers: set[Callable[[], None]] = set()
        self._recovered = False
        self._dispatch_started = False
        self.update_guard = BridgeUpdateGuard(runtime, self._can_update)

    def _can_update(self) -> bool:
        with self._lock:
            return (
                self._recovered
                and self._dispatch_started
                and not self.migration_only
                and not self._exiting
                and self._current is None
            )

    def set_shutdown_callback(self, callback: Callable[[], None]) -> None:
        self._shutdown_callback = callback

    def track_subscription(self, close: Callable[[], None]) -> Callable[[], None]:
        """End idle desktop subscriptions at committed shutdown, never on a reversible drain."""
        with self._lock:
            if self._exiting:
                raise HTTPException(status_code=503, detail={"code": "shutdown_committed"})
            self._subscription_closers.add(close)

        def release() -> None:
            with self._lock:
                self._subscription_closers.discard(close)

        return release

    def _end_subscriptions(self) -> None:
        # Called only after _exiting is committed. Never wait for an event loop
        # or run connection callbacks under the lifecycle lock.
        with self._lock:
            pending, self._subscription_closers = self._subscription_closers, set()
        for close in pending:
            close()

    def authorize(self, supplied: str | None) -> None:
        if supplied is None or not secrets.compare_digest(self._token, supplied):
            raise HTTPException(status_code=401, detail="invalid lifecycle authorization")

    def require_exclusive_maintenance(self) -> None:
        """Local service control alone does not authorize data replacement."""
        with self._lock:
            if (
                not self.migration_only
                or self._exiting
                or self._current is not None
                or self._maintenance_owned is None
                or not self._maintenance_owned()
            ):
                raise HTTPException(status_code=409, detail={"code": "maintenance_owner_required"})

    def readiness(self) -> dict[str, object]:
        with self._lock:
            return self._readiness()

    def _readiness(self) -> dict[str, object]:
        agent_runtime = self.runtime.agent_runtime
        activity = agent_runtime.activity_snapshot() if agent_runtime is not None else None
        ready = (
            not self.migration_only
            and not self._exiting
            and self._current is None
            and activity is not None
            and activity.accepting
        )
        status = "ready" if ready else "not_ready"
        if self.migration_only and not self._exiting and self._current is None:
            status = "maintenance"
        return {
            "status": status,
            **readiness_identity("bridge"),
            "runtime": self.runtime.runtime_identity.to_public_dict(),
            "accepting": ready,
            "checks": {
                "runtime": "ready" if ready else "not_ready",
                "routes": "ready",
            },
        }

    def background_demand(self) -> dict[str, object]:
        """Project bridge-owned work into desktop power-policy reasons."""
        agent_runtime = self.runtime.agent_runtime
        activity = agent_runtime.activity_snapshot() if agent_runtime is not None else None
        im_runtime = self.runtime.im_runtime
        im = im_runtime.desired_online_snapshot() if im_runtime is not None else None
        queued = activity.queued if activity is not None else 0
        running = activity.running if activity is not None else 0
        return {
            "agentTask": {
                "active": queued + running > 0,
                "queued": queued,
                "running": running,
            },
            "imOnline": {
                "active": im.active if im is not None else False,
                "bindingCount": im.binding_count if im is not None else 0,
            },
        }

    def scheduled_recovery_completed(self) -> None:
        with self._lock:
            self._recovered = True
            self._sync_dispatch()

    def _sync_dispatch(self) -> None:
        agent_runtime = self.runtime.agent_runtime
        if (
            not self._recovered
            or (agent_runtime is not None and not agent_runtime.activity_snapshot().accepting)
            or self._current is not None
            or self._exiting
            or self.migration_only
        ):
            return
        coordinator = self.runtime.schedule_coordinator
        if coordinator is not None:
            if self._dispatch_started:
                coordinator.resume()
            else:
                coordinator.start()
                self._dispatch_started = True

    def _pause_dispatch(self) -> None:
        if self._dispatch_started and self.runtime.schedule_coordinator is not None:
            self.runtime.schedule_coordinator.pause()

    def _check_identity(self, operation: ControlOperation) -> int:
        identity = self.runtime.runtime_identity
        if (
            operation.purpose is None
            or operation.bridge_instance_id != identity.bridge_instance_id
            or operation.supervisor_generation is None
            or operation.supervisor_generation != identity.supervisor_generation
            or operation.operation_generation is None
            # The supervisor increments the same service slot on boot and stop.
            or operation.operation_generation <= operation.supervisor_generation
        ):
            raise HTTPException(status_code=409, detail={"code": "invalid_operation_identity"})
        return operation.operation_generation

    def _begin_stop(self, operation: ControlOperation) -> None:
        if self._exiting:
            raise HTTPException(status_code=409, detail={"code": "shutdown_committed"})
        if operation.model_fields_set.intersection(ControlOperation.model_fields):
            generation = self._check_identity(operation)
            if generation <= self._generation:
                raise HTTPException(status_code=409, detail={"code": "stale_operation"})
            self._generation = generation
        self._resume_generation = None
        self._current = operation
        self._pause_dispatch()

    def quiesce(self, operation: ControlOperation | None = None) -> dict[str, object]:
        with self._lock:
            self._begin_stop(operation or ControlOperation())
            if self.migration_only:
                return asdict(RuntimeActivitySnapshot(False, 0, 0))
            if self.runtime.agent_runtime is None:
                raise HTTPException(status_code=503, detail="agent runtime is unavailable")
            return asdict(self.runtime.agent_runtime.quiesce())

    def drain(self, payload: DrainPayload) -> dict[str, object]:
        return self._stop(payload, shutdown=False)

    def shutdown(self, payload: DrainPayload) -> dict[str, object]:
        return self._stop(payload, shutdown=True)

    def _stop(self, payload: DrainPayload, *, shutdown: bool) -> dict[str, object]:
        runtime = self.runtime.agent_runtime
        with self._lock:
            may_resume = (
                shutdown
                and payload.purpose == "config_restart"
                and self._current is None
                and not self.migration_only
                and runtime is not None
                and runtime.activity_snapshot().accepting
                and self._shutdown_callback is not None
            )
            self._begin_stop(payload)

        # A later stop can revoke the operation while this thread waits for
        # workers. Never hold the control lock during the drain or exit callback.
        with self._drain_lock:
            with self._lock:
                self._require_current(payload)
            if self.migration_only:
                drained = RuntimeDrainReport(0, 0, 0, 0, 0, False)
            elif runtime is not None:
                drained = runtime.drain(
                    grace_timeout=payload.grace_timeout,
                    cancel_timeout=payload.cancel_timeout,
                )
            else:
                raise HTTPException(status_code=503, detail="agent runtime is unavailable")
            report = asdict(drained)
            with self._lock:
                self._require_current(payload)
                if not shutdown:
                    return report
                if drained.timed_out:
                    if may_resume:
                        self._resume_generation = payload.operation_generation
                    raise HTTPException(status_code=409, detail={"code": "drain_timeout", **report})
                callback = self._shutdown_callback
                if callback is None:
                    raise HTTPException(
                        status_code=503, detail="controlled shutdown is unavailable"
                    )
                self._exiting = True
        self._end_subscriptions()
        callback()
        return {"status": "shutting_down", "drain": report}

    def _require_current(self, payload: DrainPayload) -> None:
        if self._current is not payload or self._exiting:
            raise HTTPException(status_code=409, detail={"code": "stale_operation"})

    def resume(self, operation: ControlOperation) -> dict[str, object]:
        with self._lock:
            generation = self._check_identity(operation)
            runtime = self.runtime.agent_runtime
            if (
                operation.purpose != "config_restart"
                or generation != self._resume_generation
                or self._exiting
                or self.migration_only
                or runtime is None
            ):
                raise HTTPException(status_code=409, detail={"code": "resume_not_allowed"})
            self._resume_generation = None
            if not runtime.resume_after_drain():
                raise HTTPException(status_code=409, detail={"code": "runtime_unavailable"})
            self._current = None
            try:
                self._sync_dispatch()
                return self._readiness()
            except Exception:
                # Do not leave a partially resumed service open if dispatch or
                # identity verification fails before responding to the owner.
                self._current = operation
                runtime.quiesce()
                self._pause_dispatch()
                raise

    def begin_exit(self) -> bool:
        """Revoke all pending resumes before lifespan cleanup. Return whether to drain."""
        with self._lock:
            needs_drain = not self._exiting and not self.migration_only
            self._exiting = True
            self._resume_generation = None
            if needs_drain and self.runtime.agent_runtime is not None:
                self.runtime.agent_runtime.quiesce()
            self._pause_dispatch()
        self._end_subscriptions()
        return needs_drain


def register_lifecycle_routes(app: FastAPI, controller: BridgeLifecycleController) -> None:
    router = APIRouter(prefix="/internal/lifecycle", include_in_schema=False)

    def authorize(x_agent_friend_lifecycle_token: str | None = Header(default=None)) -> None:
        controller.authorize(x_agent_friend_lifecycle_token)

    @router.get("/readiness", dependencies=[])
    def readiness(
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        return controller.readiness()

    @router.get("/background-demand")
    def background_demand(
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        return controller.background_demand()

    @router.post("/update/{phase}")
    def update(
        phase: UpdatePhase,
        payload: UpdateAttempt,
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        return controller.update_guard.check(phase, payload)

    @router.post("/quiesce")
    def quiesce(
        payload: ControlOperation | None = None,
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        return controller.quiesce(payload)

    @router.post("/resume")
    def resume(
        payload: ControlOperation,
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        return controller.resume(payload)

    @router.post("/drain")
    def drain(
        payload: DrainPayload,
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        return controller.drain(payload)

    @router.post("/shutdown")
    def shutdown(
        payload: DrainPayload,
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        return controller.shutdown(payload)

    app.include_router(router)
