"""Owner-only device migration control plane.

Routes in this module are reachable only with the supervisor lifecycle token. Secret
payloads must never be logged or exposed through the public WebView API.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Any, Literal

from agent.sessions.errors import SessionPersistError
from agent.sessions.management.validation import validate_session_management
from fastapi import APIRouter, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from agent import BUILTIN_DEFAULT_PERSONA_ID

from .assembly import BridgeRuntime
from .attachment_reconciliation import migration_attachment_ids
from .lifecycle import BridgeLifecycleController
from .migration_local.operation import LocalWork, OperationConflict
from .protocols.im.credentials import ImCredential


class ImCredentialPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    im_type: str
    bind_id: str
    app_id: str
    client_secret: str
    user_openid: str = ""
    extra: dict[str, Any] = {}


class LocalOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str = Field(alias="operationId", pattern=r"^[0-9]{13}-[0-9a-f]{16}$")


class PrepareLocalWork(LocalOperation):
    state: dict[str, Any] | None = Field(default=None)


class ReplaceImCredentialsPayload(PrepareLocalWork):
    credentials: list[ImCredentialPayload]
    mode: Literal["import", "rollback"]


def register_migration_routes(
    app: FastAPI,
    runtime: BridgeRuntime,
    lifecycle: BridgeLifecycleController,
) -> None:
    router = APIRouter(prefix="/internal/migration", include_in_schema=False)
    changes = asyncio.Lock()

    def authorize(token: str | None) -> None:
        lifecycle.authorize(token)

    def require_im_runtime() -> Any:
        if runtime.im_runtime is None:
            raise HTTPException(status_code=503, detail="IM runtime is unavailable")
        return runtime.im_runtime

    @router.get("/inventory")
    def migration_inventory(
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        manager = runtime.persistent_session_manager
        directory = None if lifecycle.migration_only else manager.directory
        sessions = None
        if directory is not None:
            directory.ensure_current()
            sessions = directory.page(scope="all", limit=1).total
        if not sessions:
            # A replace operation must not infer an empty installation from a
            # missing index. The frozen migration process also reads raw sources.
            sessions = len(manager.list(navigation=True)) + len(
                manager.list(archived=True, navigation=True)
            )
        semantic_memories = 0
        episodic_memories = 0
        if runtime.memory is not None:
            semantic_memories = len(
                runtime.memory.store.list_semantic(owner_user_id="local", limit=1)
            )
            episodic_memories = len(
                runtime.memory.store.list_episodic(owner_user_id="local", limit=1)
            )
        persona_modified = False
        if runtime.persona_store is not None:
            effective = runtime.persona_store.load().content.strip()
            builtin = runtime.catalog.read_content(BUILTIN_DEFAULT_PERSONA_ID).strip()
            persona_modified = effective != builtin
        im_credentials = (
            len(runtime.im_runtime.migration_snapshot_credentials())
            if runtime.im_runtime is not None
            else 0
        )
        inventory: dict[str, object] = {
            "sessions": sessions,
            "semanticMemories": semantic_memories,
            "episodicMemories": episodic_memories,
            "personaModified": persona_modified,
            "imCredentials": im_credentials,
        }
        if lifecycle.migration_only:
            inventory["localAttachmentIds"] = migration_attachment_ids(runtime.settings)
        return inventory

    @router.get("/im-credentials")
    def snapshot_im_credentials(
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        im_runtime = require_im_runtime()
        credentials = im_runtime.migration_snapshot_credentials()
        return {
            "credentials": [asdict(credential) for credential in credentials],
            "state": im_runtime.migration_snapshot_state(),
        }

    def local_work(operation: LocalOperation) -> LocalWork:
        lifecycle.require_exclusive_maintenance()
        return LocalWork(runtime, require_im_runtime(), operation.operation_id)

    async def check_transfer_sources() -> None:
        try:
            await asyncio.to_thread(validate_session_management, runtime.settings.sessions_dir)
        except SessionPersistError as exc:
            raise HTTPException(
                status_code=409, detail="migration_session_management_invalid"
            ) from exc
        lifecycle.require_exclusive_maintenance()

    @router.post("/prepare-local-work")
    async def prepare_local_work(
        payload: PrepareLocalWork,
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        async with changes:
            try:
                work = local_work(payload)
                await check_transfer_sources()
                planned = work.prepare(payload.state)
            except OperationConflict as exc:
                raise HTTPException(status_code=409, detail="migration_identity_conflict") from exc
        return {"status": "ok", "state": planned}

    @router.post("/im-credentials/replace")
    async def replace_im_credentials(
        payload: ReplaceImCredentialsPayload,
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        credentials = [ImCredential(**item.model_dump()) for item in payload.credentials]
        async with changes:
            try:
                work = local_work(payload)
                # A failed import still has the incoming tree mounted while
                # restoring old credentials. Never gate rollback on that tree.
                if payload.mode == "import":
                    await check_transfer_sources()
                result = await work.replace(payload.mode, credentials, payload.state)
            except OperationConflict as exc:
                raise HTTPException(status_code=409, detail="migration_identity_conflict") from exc
        return {"status": "ok", "count": len(credentials), "state": result}

    @router.post("/retire-local-work")
    async def retire_local_work(
        payload: LocalOperation,
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        async with changes:
            try:
                paused = local_work(payload).retire()
            except OperationConflict as exc:
                raise HTTPException(status_code=409, detail="migration_identity_conflict") from exc
        return {"status": "ok", "pausedTasks": paused}

    @router.post("/memory-index/rebuild")
    def rebuild_memory_index(
        x_agent_friend_lifecycle_token: str | None = Header(default=None),
    ) -> dict[str, object]:
        authorize(x_agent_friend_lifecycle_token)
        lifecycle.require_exclusive_maintenance()
        if runtime.memory is None:
            raise HTTPException(status_code=503, detail="memory is unavailable")
        state = runtime.memory.rebuild_dense_index()
        if state is None:
            raise HTTPException(status_code=503, detail="dense memory index is unavailable")
        return {"status": "ok", "index": asdict(state)}

    app.include_router(router)
