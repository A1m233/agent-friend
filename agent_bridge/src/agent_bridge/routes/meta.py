"""非对话元数据 REST 接口（design §4.11）。

| Endpoint                          | 用途                                   | 等价 CLI 命令      |
| --------------------------------- | -------------------------------------- | ------------------ |
| ``GET /v1/sessions``              | 列出 sessions                          | ``/sessions``      |
| ``GET /v1/sessions/search``       | 搜索全部用户可见会话内容               | （内部）           |
| ``POST /v1/sessions``             | 显式创建 session（007 起；voice_bridge 用） | （内部）       |
| ``GET /v1/sessions/{id}``         | 单个 session 的 events（调试用）       | （内部）           |
| ``POST /v1/sessions/{id}/edit-resend-latest`` | 编辑并重发最后一条 user 输入 | （内部） |
| ``POST /v1/sessions/{id}/continue-tool-result`` | 从已提交历史继续任务 | （内部） |
| ``DELETE /v1/sessions/{id}``      | 删除 session（内部清理用）            | （内部）           |
| ``POST /v1/sessions/{id}/persona`` | 切换 persona                          | ``/persona <name>``|
| ``POST /v1/sessions/{id}/model``  | 切换 model                             | ``/model <name>``  |
| ``POST /v1/sessions/{id}/channel`` | 切换 channel（007 起）                | （内部）           |
| ``GET /v1/personas``              | 列出可用 persona                       | ``/personas``      |

这些接口**不**遵循 OpenAI 或 AG-UI 协议——是 bridge 自家的 REST，客户端是
``agent-cli --bridge`` 或调试工具，不是协议兼容客户端。schema 稳定性见
design §6.2（弱稳定，本期落地后默认不变）。
"""

from __future__ import annotations

import dataclasses
import logging
from collections import defaultdict
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast
from uuid import uuid4

from ag_ui.encoder import EventEncoder
from agent.errors import AgentError
from agent.runtime import ConsumerAbandonPolicy, InteractiveBusyPolicy, UserEvent
from agent.runtime.cancellation import CancellationToken
from agent.runtime.errors import SessionBusyError
from agent.runtime.models import RunRequest
from agent.runtime.steering import RunInputBuffer
from agent.sessions.continuation import continuation_target
from agent.sessions.errors import ArchiveSelectionChangedError
from agent.sessions.query import CancelCheck, SessionHistoryPage, SessionQuerySnapshot
from agent.sessions.read_views.display import display_event, public_reasoning_payload
from agent.sessions.reading import EventFilter
from agent.system_prompt import DESKTOP_CHAT_SURFACE
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from agent import (
    AttachmentRef,
    Conversation,
    ConversationEvent,
    Event,
    PersonaAmbiguousError,
    PersonaNotFoundError,
    QuotedTextReference,
    Session,
    SessionNotFoundError,
    SessionPersistError,
    parse_quoted_text_references,
    quoted_text_references_fingerprint,
)

from ..assembly import BridgeRuntime
from ..attachment_inputs import (
    AttachmentInput,
    DraftAttachmentInput,
    ExistingAttachmentInput,
    prepare_attachment_input,
)
from ..attachment_reconciliation import reconcile_attachments
from ..errors import build_openai_error_envelope, map_exception
from ..protocols.ag_ui.encoders import encode_stream
from ..session_turns import SessionTurnCoordinator
from .runs import DESKTOP_TEXT_CONTROL_SCOPE
from .session_reads import read_session, stream_session_records

logger = logging.getLogger(__name__)


class PersonaSwitchBody(BaseModel):
    """``POST /v1/sessions/{id}/persona`` 请求体。"""

    persona: str = Field(..., description="目标 persona name（slug）")


class ModelSwitchBody(BaseModel):
    """``POST /v1/sessions/{id}/model`` 请求体。"""

    model: str = Field(..., description="目标 model 名（LiteLLM 风格）")


class RuntimeConfigPatchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    model: str | None = Field(None, description="目标 model id")
    reasoning_preset: str | None = Field(None, alias="reasoningPreset")


class CreateSessionBody(BaseModel):
    """``POST /v1/sessions`` 请求体（007 起新增）。"""

    creation_id: str | None = Field(None, pattern=r"^[a-f0-9-]{36}$")
    title: str | None = Field(None, max_length=200)

    persona: str | None = Field(None, description="目标 persona name；不传走 bridge 默认")
    model: str | None = Field(None, description="目标 model 名；不传走 bridge 默认")
    reasoning_preset: str | None = Field(None, alias="reasoningPreset")
    channel: Literal["voice", "text"] = Field(
        "text", description="初始 channel；voice_bridge 拨打通话时传 voice"
    )


class ChannelSwitchBody(BaseModel):
    """``POST /v1/sessions/{id}/channel`` 请求体（007 起新增）。"""

    channel: Literal["voice", "text"] = Field(..., description="目标 channel")


class ExistingEditAttachmentBody(BaseModel):
    source: Literal["existing"]
    asset_id: str = Field(..., alias="assetId")


class DraftEditAttachmentBody(BaseModel):
    source: Literal["draft"]
    draft_id: str = Field(..., alias="draftId")
    kind: Literal["image", "document"]


EditAttachmentBody = Annotated[
    ExistingEditAttachmentBody | DraftEditAttachmentBody,
    Field(discriminator="source"),
]


class EditResendLatestBody(BaseModel):
    """``POST /v1/sessions/{id}/edit-resend-latest`` 请求体。"""

    model_config = ConfigDict(populate_by_name=True)

    text: str = Field(..., description="替换后的用户输入；有附件时允许为空")
    run_id: str | None = Field(
        None,
        alias="runId",
        description="客户端预生成的稳定 run id；旧客户端不传时由 Bridge 生成",
    )
    expected_user_content: str | None = Field(
        None,
        alias="expectedUserContent",
        description="客户端看到的旧最后一条 user 内容，用于并发变化保护",
    )
    expected_user_message_id: str | None = Field(
        None,
        alias="expectedUserMessageId",
        description="客户端看到的旧最后一条 user event UUID，用于并发变化保护",
    )
    attachments: list[EditAttachmentBody] | None = Field(
        None,
        description="最终附件替换集；缺省时保留全部原附件，空数组表示删除全部",
    )
    references: list[dict[str, Any]] | None = Field(
        None,
        description="最终引用替换集；缺省时保留原引用，空数组表示删除全部",
    )
    expected_reference_fingerprint: str | None = Field(
        None,
        alias="expectedReferenceFingerprint",
        description="客户端看到的旧引用集合指纹，用于并发变化保护",
    )


class ContinueToolResultBody(BaseModel):
    """``POST /v1/sessions/{id}/continue-tool-result`` 请求体。"""

    model_config = ConfigDict(populate_by_name=True)

    run_id: str | None = Field(
        None,
        alias="runId",
        description="客户端预生成的稳定 run id；旧客户端不传时由 Bridge 生成",
    )

    source_run_id: str | None = Field(None, alias="sourceRunId")
    recovery_mode: Literal["automatic", "compact_then_resume"] = Field(
        "automatic", alias="recoveryMode"
    )


class SessionPatchBody(BaseModel):
    """``PATCH /v1/sessions/{id}`` 请求体。"""

    title: str | None = Field(None, description="新的会话展示标题")
    archived: bool | None = Field(None, description="归档状态；true=归档，false=取消归档")


def register_routes(app: FastAPI, runtime: BridgeRuntime) -> None:
    """把 meta 路由挂到 :class:`FastAPI` 实例。"""
    router = APIRouter(prefix="/v1", tags=["meta"])
    mgr = runtime.persistent_session_manager
    # Titles can change during a turn, but not during a hard delete. In particular,
    # a successful rename must not invalidate a validated archive search.
    title_edits = SessionTurnCoordinator()

    @app.get("/v1/sessions/{session_id}/composer")
    async def get_composer(session_id: str, request: Request) -> dict[str, Any]:
        session = await read_session(
            request, lambda cancel: mgr.composer_session(session_id, cancel_check=cancel)
        )
        return {
            "session_id": session_id,
            "model": session.current_model,
            "reasoningPreset": session.current_model_config.reasoning_preset,
            "read_only": session.origin_kind == "inner_world",
            **mgr.approval_mode_state(session).to_dict(),
        }

    @app.get("/v1/sessions/{session_id}/history")
    async def get_history_window(
        session_id: str,
        request: Request,
        turn_limit: int = Query(10, ge=1, le=100),
        before: str | None = None,
        history_epoch: str | None = None,
    ) -> dict[str, Any]:
        def load(cancel: CancelCheck) -> dict[str, Any]:
            reader = getattr(runtime.persistent_store, "history_window", None)
            if not callable(reader):
                raise HTTPException(status_code=503, detail="History reader unavailable")
            revision = mgr.current_revision(session_id)
            page = reader(
                session_id,
                turn_limit=turn_limit,
                before=before,
                history_epoch=history_epoch,
                cancel_check=cancel,
            )
            return {
                "session_id": session_id,
                "revision": revision,
                "active_events": [
                    _public_event_dict(event, chat_view=True) for event in page.active_events
                ],
                "history_cursor": page.history_cursor,
                "history_epoch": page.history_epoch,
                "read_only": page.read_only,
                "recovery": {
                    "sourceRunId": page.recovery.source_run_id,
                    "rootRunId": page.recovery.root_run_id,
                }
                if page.recovery
                else None,
            }

        return cast(dict[str, Any], await read_session(request, load))

    @app.post("/v1/sessions/{session_id}/prepare")
    async def prepare_session(session_id: str, request: Request) -> dict[str, str]:
        session = await read_session(
            request, lambda cancel: mgr.composer_session(session_id, cancel_check=cancel)
        )
        if session.origin_kind == "inner_world":
            raise HTTPException(status_code=403, detail="Session is read-only")
        return {"session_id": session_id, "state": mgr.prepare_execution(session_id)}

    @app.get("/v1/sessions/{session_id}/prepare")
    def preparation_status(session_id: str) -> dict[str, str]:
        return {"session_id": session_id, "state": mgr.preparation_status(session_id)}

    @app.delete("/v1/sessions/{session_id}/prepare")
    def cancel_preparation(session_id: str) -> dict[str, str]:
        mgr.cancel_preparation(session_id)
        return {"session_id": session_id, "state": "idle"}

    @router.get("/sessions")
    def list_sessions(
        archived: bool = Query(False, description="是否返回已归档会话"),
        q: str | None = Query(None, description="按展示标题搜索"),
        navigation: bool = False,
    ) -> list[dict[str, Any]]:
        """返回 ``list[SessionSummary]``（按最近活跃时间倒序）。"""
        try:
            rows = [
                _session_summary_to_dict(s)
                for s in mgr.list(archived=archived, query=q, navigation=navigation)
            ]
            if navigation:
                for row in rows:
                    row.pop("model")
                    row.pop("reasoningPreset")
            return rows
        except SessionPersistError as e:
            raise HTTPException(status_code=500, detail=str(e)) from e

    @router.get("/execution-environments/diagnostics")
    def execution_environment_diagnostics() -> dict[str, object]:
        """返回不含 session id、路径、包名、脚本和输出的受管环境摘要。"""
        manager = runtime.execution_environment_manager
        if manager is None:
            return {"schemaVersion": 1, "status": "unavailable", "providers": []}
        return manager.collect_diagnostics()

    @router.post("/sessions")
    def create_session(body: CreateSessionBody) -> dict[str, Any]:
        """显式创建 session（007 起新增；voice_bridge 拨打通话时调用）。

        - body 不传 ``persona`` / ``model`` 时走 bridge 默认
        - ``channel`` 默认 ``"text"``，voice_bridge 创建通话时传 ``"voice"``
        - 创建即落盘 ``session_meta`` 事件（含 ``initial_channel`` 字段）
        """
        persona_name = body.persona or runtime.default_persona
        try:
            persona_info = runtime.catalog.find_by_name(persona_name)
        except (PersonaNotFoundError, PersonaAmbiguousError) as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        model_name = body.model or runtime.default_model
        try:
            session = (
                mgr.reader.state(body.creation_id)
                if body.creation_id and mgr.exists(body.creation_id)
                else mgr.create(
                    persona=persona_info.name,
                    model=model_name,
                    reasoning_preset=body.reasoning_preset,
                    persona_id=persona_info.id,
                    channel=body.channel,
                    session_id=body.creation_id,
                    title=body.title,
                )
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return {
            "session_id": session.session_id,
            "persona": session.current_persona,
            "model": session.current_model,
            "reasoningPreset": session.current_model_config.reasoning_preset,
            "channel": session.current_channel,
        }

    @router.get("/sessions/search")
    def search_sessions(
        q: str = Query(..., min_length=1, max_length=200, description="连续文本关键词"),
        message_limit: int = Query(50, ge=1, le=50),
        title_limit: int = Query(10, ge=1, le=10),
    ) -> dict[str, Any]:
        """搜索普通和归档会话的标题与用户可见消息。"""
        service = runtime.session_search_service
        if service is None:
            raise HTTPException(status_code=503, detail="全局会话搜索服务未装配")
        try:
            result = service.search(
                q,
                message_limit=message_limit,
                title_limit=title_limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except SessionPersistError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return _dataclass_to_dict(result)

    @router.get("/sessions/{session_id}/search-text")
    def conversation_search_text(session_id: str) -> list[dict[str, str]]:
        service = runtime.session_search_service
        if service is None:
            raise HTTPException(status_code=503, detail="会话搜索服务未装配")
        try:
            return service.conversation_text(session_id)
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except SessionPersistError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @router.get("/sessions/{session_id}/dialog-status")
    def get_dialog_status(session_id: str) -> dict[str, bool]:
        try:
            with mgr.reader.snapshot(session_id) as read:
                # Empty-session cleanup considers raw audit history, including
                # messages subsequently rewritten out of the active conversation.
                return {
                    "has_dialog": read.contains(
                        EventFilter(kinds=("user_message", "assistant_message"), active=False)
                    )
                }
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/sessions/{session_id}/diagnostics/stream")
    async def stream_session_diagnostics(
        session_id: str,
        turn_limit: int | None = Query(10, ge=1, le=100),
        all_turns: bool = Query(False),
    ) -> StreamingResponse:
        return StreamingResponse(
            stream_session_records(
                lambda check: mgr.diagnostic_stream(
                    session_id,
                    turn_limit=None if all_turns else turn_limit,
                    cancel_check=check,
                )
            ),
            media_type="application/x-ndjson",
        )

    @router.get("/sessions/{session_id}/diagnostics")
    def get_session_diagnostics(
        session_id: str,
        turn_limit: int | None = Query(10, ge=1, le=100),
        all_turns: bool = Query(False),
    ) -> dict[str, Any]:
        try:
            return mgr.diagnostic_export(session_id, turn_limit=None if all_turns else turn_limit)
        except SessionNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except NotImplementedError as exc:
            raise HTTPException(status_code=503, detail="bounded export unavailable") from exc

    @router.get("/sessions/{session_id}")
    async def get_session(
        session_id: str,
        request: Request,
        view: Literal["full", "active"] = Query(
            "full",
            description="full 保留原始事件；active 只返回当前有效事件",
        ),
        turn_limit: int | None = Query(None, ge=1, le=100),
        before: str | None = Query(None),
        history_epoch: str | None = Query(None),
    ) -> dict[str, Any]:
        """返回单个 session 的事件列表（纯 REST 不走协议）。

        ``full`` 是向后兼容的默认响应；桌面聊天只需要 ``active`` 投影视图，
        可避免把原始事件与有效事件同时传到前端。
        """
        if turn_limit is not None and view != "active":
            raise HTTPException(status_code=400, detail="Pagination requires view=active")

        def load(
            cancel_check: CancelCheck,
        ) -> tuple[Session | SessionQuerySnapshot | SessionHistoryPage, int]:
            def current() -> Session | SessionQuerySnapshot | SessionHistoryPage:
                if turn_limit is not None:
                    return mgr.query_page(
                        session_id,
                        turn_limit=turn_limit,
                        before=before,
                        history_epoch=history_epoch,
                        cancel_check=cancel_check,
                    )
                return (
                    mgr.query(session_id, cancel_check=cancel_check)
                    if view == "active"
                    else mgr.open(session_id, cancel_check=cancel_check)
                )

            revision_before = mgr.current_revision(session_id)
            session = current()
            revision = mgr.current_revision(session_id)
            if revision != revision_before:
                session = current()
                revision = mgr.current_revision(session_id)
            return session, revision

        session, revision = await read_session(request, load)
        page_info: dict[str, Any] = {}
        if isinstance(session, (SessionQuerySnapshot, SessionHistoryPage)):
            page_info = {
                "history_cursor": session.history_cursor
                if isinstance(session, SessionHistoryPage)
                else None,
                "history_epoch": session.history_epoch,
            }
        visible = session.active_events
        active_events = [_public_event_dict(ev, chat_view=view == "active") for ev in visible]
        recovery = None
        try:
            target = (
                session.recovery
                if isinstance(session, SessionHistoryPage)
                else continuation_target(session.active_events)
            )
            if target is not None:
                recovery = {"sourceRunId": target.source_run_id, "rootRunId": target.root_run_id}
        except AgentError:
            pass
        detail = {
            "session_id": session.session_id,
            "title": session.initial_title,
            "persona": session.current_persona,
            "model": session.current_model,
            "reasoningPreset": session.current_model_config.reasoning_preset,
            "revision": revision,
            "recovery": recovery,
            "read_only": mgr.is_inner(session_id),
            **mgr.approval_mode_state(session).to_dict(),
        }
        if view == "active":
            return {**detail, "active_events": active_events, **page_info}
        assert not isinstance(session, SessionHistoryPage)
        return {
            **detail,
            "events": [_public_event_dict(ev) for ev in session.events],
            "active_events": active_events,
        }

    @router.patch("/sessions/{session_id}")
    def patch_session(session_id: str, body: SessionPatchBody) -> Any:
        """更新会话管理 metadata：展示标题 / 归档状态。"""
        if body.title is None and body.archived is None:
            raise HTTPException(status_code=400, detail="至少需要提供 title 或 archived")
        try:
            with ExitStack() as stack:
                if body.archived is not None:
                    if runtime.agent_runtime is not None:
                        stack.enter_context(
                            runtime.agent_runtime.try_reserve_session_mutation(
                                session_id, cancel_queued=body.archived is True
                            )
                        )
                    stack.enter_context(runtime.turn_coordinator.try_hold(session_id))
                summary = None
                if body.title is not None:
                    stack.enter_context(title_edits.try_hold(session_id))
                    summary = mgr.rename(session_id, body.title)
                if body.archived is True:
                    summary = mgr.archive(session_id)
                    if runtime.scheduled_task_store:
                        runtime.scheduled_task_store.pause_for_target(
                            session_id, "target_session_archived"
                        )
                elif body.archived is False:
                    summary = mgr.unarchive(session_id)
        except Exception as exc:
            if isinstance(exc, SessionNotFoundError):
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            if isinstance(exc, ValueError):
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            error = map_exception(exc)
            return JSONResponse(
                status_code=error.http_status,
                content=build_openai_error_envelope(error),
            )
        if summary is None:  # 防御：前面已检查至少一个字段。
            raise HTTPException(status_code=400, detail="没有可更新字段")
        return _session_summary_to_dict(summary)

    @router.post("/sessions/{session_id}/edit-resend-latest")
    async def edit_resend_latest(
        session_id: str,
        body: EditResendLatestBody,
        request: Request,
    ) -> StreamingResponse:
        """编辑并重发最后一条 active user 消息，返回 AG-UI SSE。"""
        text = body.text.strip()
        accept = request.headers.get("accept") or ""
        run_id = body.run_id or uuid4().hex

        def read_edit_target(cancel: CancelCheck) -> tuple[Event | None, str]:
            config = mgr.reader.state(session_id, cancel_check=cancel)
            with mgr.reader.snapshot(session_id, cancel_check=cancel) as read:
                if read.source_version != config.source_version:
                    raise ValueError("history_changed")
                return read.latest("user_message"), config.current_model

        target, model = await read_session(request, read_edit_target)
        if target is None:
            raise HTTPException(status_code=400, detail="当前会话没有可编辑重发的用户消息")
        target_content = target.payload.get("content", "")
        if not isinstance(target_content, str):
            target_content = ""
        if (
            body.expected_user_message_id is not None
            and body.expected_user_message_id != target.uuid
        ) or (
            body.expected_user_content is not None and body.expected_user_content != target_content
        ):
            raise HTTPException(
                status_code=409,
                detail="最后一条用户消息已变化，请刷新后再编辑重发",
            )

        try:
            original_references = parse_quoted_text_references(target.payload.get("references", []))
            replacement_references: list[QuotedTextReference] = (
                original_references
                if body.references is None
                else parse_quoted_text_references(body.references)
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"引用数据无效: {exc}") from exc
        if (
            body.expected_reference_fingerprint is not None
            and body.expected_reference_fingerprint
            != quoted_text_references_fingerprint(original_references)
        ):
            raise HTTPException(
                status_code=409,
                detail="最后一条用户消息的引用已变化，请刷新后再编辑重发",
            )

        try:
            original_attachments = [
                AttachmentRef.from_dict(item)
                for item in target.payload.get("attachments", [])
                if isinstance(item, dict)
            ]
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(status_code=500, detail="历史附件数据无法读取") from exc

        if body.attachments is None:
            attachment_inputs: list[AttachmentInput] = [
                ExistingAttachmentInput(ref) for ref in original_attachments
            ]
        else:
            original_by_asset: dict[str, list[AttachmentRef]] = defaultdict(list)
            for ref in original_attachments:
                original_by_asset[ref.asset_id].append(ref)
            attachment_inputs = []
            for item in body.attachments:
                if isinstance(item, ExistingEditAttachmentBody):
                    candidates = original_by_asset[item.asset_id]
                    if not candidates:
                        raise HTTPException(
                            status_code=400,
                            detail={
                                "error": "attachment_not_on_edit_target",
                                "message": "只能保留当前编辑消息原有的附件。",
                            },
                        )
                    attachment_inputs.append(ExistingAttachmentInput(candidates.pop(0)))
                else:
                    attachment_inputs.append(
                        DraftAttachmentInput(draft_id=item.draft_id, kind=item.kind)
                    )

        attachment_plan = prepare_attachment_input(
            attachment_inputs,
            model_id=model,
            store=runtime.attachment_store,
            capability_resolver=runtime.attachment_capabilities,
            session_files_available=runtime.session_files_available,
        )
        if not text and not attachment_plan.validated_refs and not replacement_references:
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "empty_edit_resend",
                    "message": "编辑后的文字、附件和引用不能同时为空。",
                },
            )

        def _conversation_for_edit() -> Conversation:
            session = mgr.open_for_execution(session_id)
            return mgr.start_conversation(
                session,
                post_turn_external=runtime.agent_runtime is not None,
            )

        handle = None
        if runtime.agent_runtime is not None:

            def _edit_runner(
                conv: Conversation,
                run_request: RunRequest,
                token: CancellationToken,
            ) -> Iterator[ConversationEvent]:
                return conv.edit_resend_latest(
                    text,
                    attachments=attachment_plan.resolve(),
                    references=replacement_references,
                    expected_user_uuid=target.uuid,
                    expected_user_content=target_content,
                    expected_reference_fingerprint=quoted_text_references_fingerprint(
                        original_references
                    ),
                    channel="text",
                    surface=run_request.surface,
                    run_id=run_request.run_id,
                    cancel_check=token.raise_if_cancelled,
                )

            handle = runtime.agent_runtime.submit(
                UserEvent(session_id=session_id, user_input=text),
                run_id=run_id,
                channel="text",
                surface=DESKTOP_CHAT_SURFACE,
                conversation_factory=_conversation_for_edit,
                conversation_runner=_edit_runner,
                metadata={"protocol": "ag_ui", "operation": "edit_resend_latest"},
                consumer_abandon_policy=ConsumerAbandonPolicy.DETACH,
                interactive_busy_policy=InteractiveBusyPolicy.REJECT_IF_INTERACTIVE_BUSY,
                control_scope=DESKTOP_TEXT_CONTROL_SCOPE,
            )

        return StreamingResponse(
            encode_stream(
                _conversation_for_edit,
                text,
                thread_id=session_id,
                run_id=run_id,
                accept=accept,
                agent_runtime=runtime.agent_runtime,
                run_conversation=lambda conv, value: conv.edit_resend_latest(
                    value,
                    attachments=attachment_plan.resolve(),
                    references=replacement_references,
                    expected_user_uuid=target.uuid,
                    expected_user_content=target_content,
                    expected_reference_fingerprint=quoted_text_references_fingerprint(
                        original_references
                    ),
                    channel="text",
                    surface=DESKTOP_CHAT_SURFACE,
                ),
                channel="text",
                surface=DESKTOP_CHAT_SURFACE,
                turn_coordinator=runtime.turn_coordinator,
                run_handle=handle,
            ),
            media_type=EventEncoder(accept=accept).get_content_type(),
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post("/sessions/{session_id}/continue-tool-result")
    async def continue_tool_result(
        session_id: str,
        request: Request,
        body: ContinueToolResultBody | None = None,
    ) -> StreamingResponse:
        """从最新停止的任务继续执行，复用已提交结果。"""
        accept = request.headers.get("accept") or ""
        run_id = body.run_id if body and body.run_id else uuid4().hex

        try:
            with ExitStack() as admission:
                if runtime.agent_runtime is not None:
                    existing = runtime.agent_runtime.get_run_snapshot(run_id)
                    if existing is not None:
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "error": "recovery_already_accepted",
                                "runId": run_id,
                                "message": "恢复请求已受理，请刷新运行状态。",
                            },
                        )
                    admission.enter_context(
                        runtime.agent_runtime.try_reserve_session_mutation(session_id)
                    )
                admission.enter_context(runtime.turn_coordinator.try_hold(session_id))
                try:
                    with mgr.reader.snapshot(session_id) as read:
                        target = read.continuation(body.source_run_id if body else None)
                except SessionNotFoundError as exc:
                    raise HTTPException(status_code=404, detail=str(exc)) from exc
                except AgentError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc

                def _conversation_for_continue() -> Conversation:
                    session = mgr.open_for_execution(session_id)
                    return mgr.start_conversation(
                        session,
                        post_turn_external=runtime.agent_runtime is not None,
                    )

                def _persist_error(
                    conv: Conversation,
                    exc: BaseException,
                    run_request: RunRequest,
                ) -> None:
                    err = map_exception(exc)
                    conv.append_run_error_event(
                        code=err.code,
                        message=err.message,
                        recoverable=err.recoverable,
                        source="ag_ui",
                        run_id=run_request.run_id,
                        sanitize_failed_model_call=err.sanitize_failed_model_call,
                        reason=err.reason,
                        recovery_action=err.recovery_action,
                    )

                handle = None
                if runtime.agent_runtime is not None:
                    notifications = (
                        runtime.session_request_service.human_events
                        if runtime.session_request_service
                        else None
                    )

                    def _run_continuation(
                        conv: Conversation,
                        run_request: RunRequest,
                        token: CancellationToken,
                    ) -> Iterator[ConversationEvent]:
                        stream = conv.continue_after_tool_error(
                            channel="text",
                            surface=run_request.surface,
                            run_id=run_request.run_id,
                            source_run_id=target.source_run_id,
                            recovery_mode=body.recovery_mode if body else "automatic",
                            cancel_check=token.raise_if_cancelled,
                            input_buffer=run_request.input_buffer,
                        )
                        return (
                            notifications.observe(session_id, run_id, stream)
                            if notifications
                            else stream
                        )

                    handle = runtime.agent_runtime.submit(
                        UserEvent(session_id=session_id, user_input=""),
                        run_id=run_id,
                        input_buffer=RunInputBuffer(session_id, run_id),
                        control_event_callback=(
                            (lambda event: notifications.publish(session_id, run_id, event))
                            if notifications
                            else None
                        ),
                        channel="text",
                        surface=DESKTOP_CHAT_SURFACE,
                        conversation_factory=_conversation_for_continue,
                        metadata={
                            "protocol": "ag_ui",
                            "operation": "continue_tool_result",
                            "source_run_id": target.source_run_id,
                            "root_run_id": target.root_run_id,
                        },
                        consumer_abandon_policy=ConsumerAbandonPolicy.DETACH,
                        interactive_busy_policy=InteractiveBusyPolicy.REJECT_IF_INTERACTIVE_BUSY,
                        control_scope=DESKTOP_TEXT_CONTROL_SCOPE,
                        conversation_runner=_run_continuation,
                        error_callback=_persist_error,
                    )
                    if notifications is not None:
                        notifications.follow(handle, consume=False)

        except SessionBusyError as exc:
            raise HTTPException(status_code=409, detail="任务正在运行，请刷新运行状态") from exc

        if handle is not None and handle.snapshot().outcome == "rejected":
            raise HTTPException(status_code=409, detail="恢复请求未受理，请刷新运行状态")

        def _continue_direct(conv: Conversation, _value: str) -> Iterator[ConversationEvent]:
            # Compatibility hosts without AgentRuntime still persist the same
            # attempt relationship and terminal, under encode_stream's turn guard.
            continuation_target(conv.session.active_events, target.source_run_id)
            started = datetime.now(UTC)
            owner = runtime.runtime_identity.bridge_instance_id
            conv.append_run_started_event(
                run_id=run_id,
                started_at=started,
                owner_runtime_instance_id=owner,
                source_run_id=target.source_run_id,
                root_run_id=target.root_run_id,
            )
            status: Literal["completed", "failed", "interrupted"] = "interrupted"
            try:
                yield from conv.continue_after_tool_error(
                    channel="text",
                    surface=DESKTOP_CHAT_SURFACE,
                    run_id=run_id,
                    source_run_id=target.source_run_id,
                    recovery_mode=body.recovery_mode if body else "automatic",
                )
                status = "completed"
            except Exception:
                status = "failed"
                raise
            finally:
                conv.append_run_terminal_event(
                    run_id=run_id,
                    status=status,
                    reason_code=status,
                    owner_runtime_instance_id=owner,
                    started_at=started,
                    finished_at=datetime.now(UTC),
                )

        return StreamingResponse(
            encode_stream(
                _conversation_for_continue,
                "",
                thread_id=session_id,
                run_id=run_id,
                accept=accept,
                agent_runtime=runtime.agent_runtime,
                run_conversation=_continue_direct,
                channel="text",
                surface=DESKTOP_CHAT_SURFACE,
                turn_coordinator=runtime.turn_coordinator,
                run_handle=handle,
            ),
            media_type=EventEncoder(accept=accept).get_content_type(),
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @router.delete("/sessions/archived")
    def delete_archived_sessions(
        q: str | None = Query(None, description="可选：只删除标题搜索命中的归档会话"),
    ) -> Any:
        """删除已归档会话。"""
        try:
            with ExitStack() as stack:

                def reserve(session_id: str) -> None:
                    if runtime.agent_runtime is not None:
                        stack.enter_context(
                            runtime.agent_runtime.try_reserve_session_mutation(
                                session_id, cancel_queued=True
                            )
                        )
                    stack.enter_context(runtime.turn_coordinator.try_hold(session_id))
                    stack.enter_context(title_edits.try_hold(session_id))

                deleted = mgr.delete_archived(query=q, reserve=reserve)
                for deleted_id in deleted:
                    if runtime.message_exposure is not None:
                        runtime.message_exposure.store.delete_session(deleted_id)
                    if runtime.companionship is not None:
                        runtime.companionship.store.forget_session(deleted_id)
                    if runtime.session_delivery is not None:
                        runtime.session_delivery.store.forget_session(deleted_id)
                if runtime.scheduled_task_store:
                    for deleted_id in deleted:
                        runtime.scheduled_task_store.pause_for_target(
                            deleted_id, "target_session_missing"
                        )
        except ArchiveSelectionChangedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            error = map_exception(exc)
            return JSONResponse(
                status_code=error.http_status,
                content=build_openai_error_envelope(error),
            )
        reconcile_attachments(runtime)
        if runtime.execution_environment_manager is not None:
            for session_id in deleted:
                try:
                    runtime.execution_environment_manager.delete_session(session_id)
                except Exception:
                    logger.warning(
                        "execution environment cleanup failed for deleted archived session",
                        exc_info=True,
                    )
        return {
            "deleted": len(deleted),
            "session_ids": deleted,
            "workspace_cleanup": {sid: mgr.workspace_cleanup_status(sid) for sid in deleted},
        }

    @router.get("/sessions/{session_id}/workspace-cleanup")
    def workspace_cleanup_status(session_id: str) -> Any:
        """Read retained cleanup evidence even after the session transcript is deleted."""
        try:
            cleanup = mgr.workspace_cleanup_status(session_id)
        except Exception as exc:
            error = map_exception(exc)
            return JSONResponse(
                status_code=error.http_status,
                content=build_openai_error_envelope(error),
            )
        if cleanup["status"] in {"not_managed", "not_requested"}:
            raise HTTPException(status_code=404, detail="Workspace cleanup record not found")
        if cleanup["status"] == "unavailable":
            raise HTTPException(status_code=503, detail="Workspace cleanup state is unavailable")
        return {"session_id": session_id, "workspace_cleanup": cleanup}

    @router.delete("/sessions/{session_id}")
    def delete_session(session_id: str) -> Any:
        """删除 session（内部清理用）。

        当前唯一调用方是 voice_bridge：如果它为一次语音通话临时创建了 session，
        但挂断时发现没有产生任何 user / assistant 消息，就删除这条空记录，避免
        历史列表被无内容通话污染。
        """
        if (
            runtime.companionship is not None
            and runtime.companionship.store.read()["inner_session_id"] == session_id
        ):
            runtime.companionship.control("disable", user_initiated=True)
        try:
            with ExitStack() as stack:
                if runtime.agent_runtime is not None:
                    stack.enter_context(
                        runtime.agent_runtime.try_reserve_session_mutation(
                            session_id, cancel_queued=True
                        )
                    )
                stack.enter_context(runtime.turn_coordinator.try_hold(session_id))
                stack.enter_context(title_edits.try_hold(session_id))
                mgr.delete(session_id)
                if runtime.message_exposure is not None:
                    runtime.message_exposure.store.delete_session(session_id)
                if runtime.companionship is not None:
                    runtime.companionship.store.forget_session(session_id)
                if runtime.session_delivery is not None:
                    runtime.session_delivery.store.forget_session(session_id)
                if runtime.scheduled_task_store:
                    runtime.scheduled_task_store.pause_for_target(
                        session_id, "target_session_missing"
                    )
        except SessionNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except Exception as exc:
            error = map_exception(exc)
            return JSONResponse(
                status_code=error.http_status,
                content=build_openai_error_envelope(error),
            )
        reconcile_attachments(runtime)
        if runtime.execution_environment_manager is not None:
            try:
                runtime.execution_environment_manager.delete_session(session_id)
            except Exception:
                logger.warning(
                    "execution environment cleanup failed for deleted session",
                    exc_info=True,
                )
        return {
            "session_id": session_id,
            "deleted": True,
            "workspace_cleanup": mgr.workspace_cleanup_status(session_id),
        }

    @router.post("/sessions/{session_id}/persona")
    def switch_persona(session_id: str, body: PersonaSwitchBody) -> Any:
        """切换 session 当前 persona；落盘 ``persona_change`` 事件。"""
        try:
            persona_info = runtime.catalog.find_by_name(body.persona)
        except (PersonaNotFoundError, PersonaAmbiguousError) as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        try:
            with ExitStack() as stack:
                if runtime.agent_runtime is not None:
                    stack.enter_context(
                        runtime.agent_runtime.try_reserve_session_mutation(session_id)
                    )
                stack.enter_context(runtime.turn_coordinator.try_hold(session_id))
                session = mgr.open_for_execution(session_id)
                conv = mgr.start_conversation(session)
                conv.switch_persona(persona_info.id)
        except SessionNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except Exception as exc:
            error = map_exception(exc)
            return JSONResponse(
                status_code=error.http_status,
                content=build_openai_error_envelope(error),
            )

        return {
            "session_id": session.session_id,
            "persona": session.current_persona,
            "persona_id": persona_info.id,
        }

    @router.post("/sessions/{session_id}/model")
    def switch_model(session_id: str, body: ModelSwitchBody) -> Any:
        """切换 session 当前 model；落盘 ``model_change`` 事件。"""
        try:
            from ..session_models import SessionModelService

            service = runtime.session_model_service or SessionModelService(
                mgr,
                runtime.turn_coordinator,
                runtime.agent_runtime,
            )
            model = service.switch(session_id, body.model)
        except Exception as exc:
            error = map_exception(exc)
            return JSONResponse(
                status_code=error.http_status,
                content=build_openai_error_envelope(error),
            )

        return {
            "session_id": session_id,
            "model": model,
        }

    @router.patch("/sessions/{session_id}/runtime-config")
    def update_runtime_config(session_id: str, body: RuntimeConfigPatchBody) -> Any:
        try:
            from ..session_models import SessionModelService

            service = runtime.session_model_service or SessionModelService(
                mgr,
                runtime.turn_coordinator,
                runtime.agent_runtime,
            )
            config = service.update(
                session_id,
                model=body.model,
                reasoning_preset=body.reasoning_preset,
            )
        except Exception as exc:
            error = map_exception(exc)
            return JSONResponse(
                status_code=error.http_status,
                content=build_openai_error_envelope(error),
            )

        return {
            "sessionId": session_id,
            "runtimeConfig": {
                "model": config.model_id,
                "reasoningPreset": config.reasoning_preset,
            },
        }

    @router.post("/sessions/{session_id}/channel")
    def switch_channel(session_id: str, body: ChannelSwitchBody) -> Any:
        """切换 session 当前 channel（007 起新增）；落盘 ``channel_change`` 事件。

        与 persona / model 切换同模式：幂等（与当前 channel 相同时 no-op）。
        """
        try:
            with ExitStack() as stack:
                if runtime.agent_runtime is not None:
                    stack.enter_context(
                        runtime.agent_runtime.try_reserve_session_mutation(session_id)
                    )
                stack.enter_context(runtime.turn_coordinator.try_hold(session_id))
                session = mgr.open_for_execution(session_id)
                conv = mgr.start_conversation(session)
                conv.switch_channel(body.channel)
        except SessionNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except Exception as exc:
            error = map_exception(exc)
            return JSONResponse(
                status_code=error.http_status,
                content=build_openai_error_envelope(error),
            )

        return {
            "session_id": session.session_id,
            "channel": session.current_channel,
        }

    @router.get("/personas")
    def list_personas() -> list[dict[str, Any]]:
        """返回 ``list[PersonaInfo]``。"""
        return [_dataclass_to_dict(p) for p in runtime.catalog.list()]

    app.include_router(router)


def _dataclass_to_dict(obj: Any) -> dict[str, Any]:
    """把 frozen dataclass（``PersonaInfo`` / ``SessionSummary`` / ``Event``）
    转成 JSON 友好的 dict。

    :func:`dataclasses.asdict` 已经能递归处理嵌套 dataclass / dict / list；
    剩下的非原生类型（如 ``datetime``）交给 FastAPI 默认 JSON encoder
    （pydantic v2 内部走 ``__iso_format__``）。
    """
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if isinstance(obj, dict):
        return obj
    return {"value": obj}


def _public_event_dict(obj: Any, *, chat_view: bool = False) -> dict[str, Any]:
    """Serialize an event without exposing provider reasoning continuation payloads."""
    if chat_view and isinstance(obj, Event):
        # Payload and metadata are JSON values; the response encoder consumes
        # them read-only. Avoid recursively copying every tool result a second time.
        item = display_event(obj)
        return {
            "type": item.type,
            "uuid": item.uuid,
            "ts": item.ts,
            "payload": item.payload,
            "meta": item.meta,
        }
    event = _dataclass_to_dict(obj)
    if event.get("type") != "provider_reasoning_state":
        return event

    payload = event.get("payload")
    if not isinstance(payload, dict):
        event["payload"] = {"redacted": True}
        return event

    event["payload"] = public_reasoning_payload(payload)
    return event


def _session_summary_to_dict(obj: Any) -> dict[str, Any]:
    summary = _dataclass_to_dict(obj)
    summary["reasoningPreset"] = summary.pop("reasoning_preset", None)
    return summary
