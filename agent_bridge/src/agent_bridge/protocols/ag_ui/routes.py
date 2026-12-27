"""AG-UI 路由层：把 :class:`ag_ui.core.RunAgentInput` 接进来、装配
:class:`Conversation`、按 SSE 流式返回。

错误处理两层：

- **decode 阶段**（``thread_id`` / ``run_id`` / ``messages`` 形态校验）→
  HTTP 400，**不**走 ``RUN_ERROR``——此时 SSE 流还没启动，客户端拿到的是
  普通 HTTP 错误响应
- **装配 / stream 阶段**（session 创建 / open、LLM 调用等）→ ``RUN_STARTED``
  之后任何失败都用 ``RUN_ERROR`` 收尾（详见 design §4.6.3，由
  :func:`encode_stream` 统一兜底）

详见 docs/requirements/006-agent-bridge/design.md §4.4 / §4.6.3。
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Iterator
from contextlib import nullcontext, suppress
from datetime import datetime

from ag_ui.core import RunAgentInput
from ag_ui.encoder import EventEncoder
from agent.conversation_events import ConversationEvent
from agent.latency import RunLatencyContext, log_run_latency, monotonic_ms
from agent.runtime.steering import InputNotConfirmed
from agent.session_requests.errors import SessionRequestError
from agent.session_requests.target import DesktopInputTarget
from agent.session_requests.user_input import InputReceipt
from agent.system_prompt import DESKTOP_CHAT_SURFACE
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, StreamingResponse

from agent import Conversation

from ...assembly import BridgeRuntime
from ...attachment_inputs import (
    AttachmentInputPlan,
    DraftAttachmentInput,
    prepare_attachment_input,
)
from ...session_bridge import PersistentBootstrap, SessionBridge
from ..streaming import run_stream_response
from .decoders import DecodedRequest, DecodeError, decode_run_agent_input
from .encoders import encode_stream

logger = logging.getLogger(__name__)


def _bootstrap(runtime: BridgeRuntime, decoded: DecodedRequest) -> PersistentBootstrap:
    model = decoded.requested_model_config
    return PersistentBootstrap(
        thread_id=decoded.thread_id,
        new_user_input=decoded.new_user_input,
        default_persona=runtime.default_persona,
        default_model=model.model_id if model else runtime.default_model,
        default_reasoning_preset=model.reasoning_preset if model else None,
        initial_approval_mode=decoded.initial_approval_mode,
    )


def _receipt(receipt: InputReceipt) -> dict[str, object]:
    return {
        "sessionId": receipt.session_id,
        "messageId": receipt.message_id,
        "ownerRunId": receipt.run_id,
        "accepted": True,
        "previousEventId": receipt.previous_event_id,
        **({"sessionCreatedAt": receipt.session_created_at} if receipt.session_created_at else {}),
    }


def register_routes(app: FastAPI, runtime: BridgeRuntime) -> None:
    """把 ``POST /ag-ui/run`` 挂到 :class:`FastAPI` 实例。"""
    bridge = SessionBridge(runtime)
    from agent.session_requests import RequestOptions

    from ...session_requests import SessionRequestService

    request_service = runtime.session_request_service or (
        SessionRequestService(runtime) if runtime.agent_runtime else None
    )
    router = APIRouter()

    def process_input(
        payload: RunAgentInput, *, require_target: bool = False, lookup_only: bool = False
    ) -> dict[str, object]:
        if request_service is None:
            raise HTTPException(503, detail="runtime unavailable")
        try:
            decoded = decode_run_agent_input(payload)
            if not decoded.user_message_id.strip():
                raise DecodeError("user message id 不能为空")
            target = None
            if decoded.input_target:
                guard = decoded.input_target
                created = guard.get("createdAt")
                config = decoded.requested_model_config
                target = DesktopInputTarget(
                    datetime.fromisoformat(created) if created else None,
                    {
                        "target": guard,
                        "model": dataclasses.asdict(config) if config else None,
                        "apply_model_config": decoded.apply_model_config,
                        "initial_approval_mode": decoded.initial_approval_mode,
                    },
                    decoded.apply_model_config,
                )
            elif require_target:
                raise DecodeError("受保护的输入必须指定会话目标")
            key = (decoded.thread_id, decoded.user_message_id)
            drafts = tuple(
                DraftAttachmentInput(item.draft_id, item.kind) for item in decoded.draft_attachments
            )
            if lookup_only:
                assert target is not None
                # Never share an ACK by ID alone. Verify creation identity,
                # body fingerprint and durability even after a successful POST.
                known = request_service.lookup_target_input(
                    decoded.thread_id,
                    decoded.user_message_id,
                    decoded.new_user_input,
                    target,
                    references=decoded.references,
                    skills=decoded.skills,
                    draft_attachments=drafts,
                )
                if known is None:
                    raise HTTPException(
                        404,
                        detail={"error": "input_not_found", "message": "尚未确认接收这条消息。"},
                    )
                return _receipt(known)
            # Guard lookup from before cold validation through handoff to
            # the writer. Its ticket can outlive this HTTP submission.
            with (
                request_service.input_admission.submitting(key),
                runtime.persistent_session_manager.foreground_execution(key[0]),
            ):
                receipt = request_service.receive_human(
                    boot=_bootstrap(runtime, decoded),
                    run_id=decoded.run_id,
                    user_event_id=decoded.user_message_id,
                    references=decoded.references,
                    skills=decoded.skills,
                    allow_create=target is None or target.created_at is None,
                    target=target,
                    latency_started_ms=monotonic_ms(),
                    draft_attachments=drafts,
                )
        except DecodeError as exc:
            raise HTTPException(400, detail=str(exc)) from exc
        except SessionRequestError as exc:
            raise HTTPException(409, detail={"error": exc.kind, "message": exc.message}) from exc
        except ValueError as exc:
            raise HTTPException(
                409, detail={"error": "request_conflict", "message": str(exc)}
            ) from exc
        except InputNotConfirmed as exc:
            raise HTTPException(
                503, detail={"error": "input_unconfirmed", "message": str(exc)}
            ) from exc
        return _receipt(receipt)

    @router.post("/ag-ui/input")
    def receive_input(payload: RunAgentInput) -> dict[str, object]:
        return process_input(payload)

    @router.post("/ag-ui/input/targeted")
    def receive_targeted_input(payload: RunAgentInput) -> dict[str, object]:
        # An older Bridge cannot accidentally discard the target precondition at this URL.
        return process_input(payload, require_target=True)

    @router.post("/ag-ui/input/targeted/receipt")
    def lookup_targeted_input(payload: RunAgentInput) -> dict[str, object]:
        return process_input(payload, require_target=True, lookup_only=True)

    @router.get("/v1/sessions/{session_id}/inputs/{message_id}")
    def lookup_input(session_id: str, message_id: str) -> dict[str, object]:
        if request_service is None:
            raise HTTPException(503, detail="runtime unavailable")
        try:
            receipt = request_service.lookup_human_input(session_id, message_id)
        except InputNotConfirmed as exc:
            raise HTTPException(
                503, detail={"error": "input_unconfirmed", "message": str(exc)}
            ) from exc
        if receipt is None:
            raise HTTPException(
                404, detail={"error": "input_not_found", "message": "尚未确认接收这条消息。"}
            )
        return _receipt(receipt)

    @router.post("/ag-ui/run", response_model=None)
    async def ag_ui_run(
        payload: RunAgentInput, request: Request, enqueue: bool = False
    ) -> StreamingResponse | JSONResponse:
        received_ms = monotonic_ms()
        try:
            decoded = decode_run_agent_input(payload)
            if decoded.input_target is not None:
                raise DecodeError("有目标约束的输入须通过收件端点提交")
        except DecodeError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        with suppress(Exception):
            log_run_latency(
                logger,
                RunLatencyContext(decoded.run_id, decoded.thread_id, received_ms),
                "route_decoded",
            )

        boot = _bootstrap(runtime, decoded)

        attachment_plan: AttachmentInputPlan | None = None

        def stream(conv: Conversation, text: str) -> Iterator[ConversationEvent]:
            assert attachment_plan is not None
            with attachment_plan.publishing() as refs:
                yield from conv.stream(
                    text,
                    attachments=refs,
                    references=list(decoded.references),
                    user_event_id=decoded.user_message_id,
                    channel="text",
                    surface=DESKTOP_CHAT_SURFACE,
                    run_id=decoded.run_id,
                    skill_selections=decoded.skills,
                )

        accept = request.headers.get("accept") or ""
        handle = None
        if runtime.agent_runtime is not None:
            assert request_service is not None
            try:
                with (
                    request_service.input_admission.submitting(
                        (decoded.thread_id, decoded.user_message_id)
                    ),
                    runtime.attachment_store.reference_guard
                    if decoded.draft_attachments and runtime.attachment_store
                    else nullcontext(),
                ):
                    # Consume draft leases on admission, not after an arbitrarily long queue wait.
                    attachment_plan = prepare_attachment_input(
                        [
                            DraftAttachmentInput(draft_id=item.draft_id, kind=item.kind)
                            for item in decoded.draft_attachments
                        ],
                        model_id=bridge.persistent_model(
                            decoded.thread_id, default=boot.default_model
                        ),
                        store=runtime.attachment_store,
                        capability_resolver=runtime.attachment_capabilities,
                        session_files_available=runtime.session_files_available,
                    )
                    with attachment_plan.publishing() as refs:
                        handle = request_service.submit(
                            boot=boot,
                            run_id=decoded.run_id,
                            user_event_id=decoded.user_message_id,
                            options=RequestOptions(
                                attachments=tuple(refs),
                                model=decoded.requested_model_config if enqueue else None,
                            ),
                            references=decoded.references,
                            skills=decoded.skills,
                            allow_create=True,
                            latency_started_ms=received_ms,
                            detached=enqueue,
                        )
            except InputNotConfirmed as exc:
                raise HTTPException(
                    503, detail={"error": "input_unconfirmed", "message": str(exc)}
                ) from exc
            except SessionRequestError as exc:
                raise HTTPException(
                    409, detail={"error": exc.kind, "message": exc.message}
                ) from exc
            except ValueError as exc:
                raise HTTPException(
                    409, detail={"error": "request_conflict", "message": str(exc)}
                ) from exc
            if enqueue:
                return JSONResponse(
                    jsonable_encoder(dataclasses.asdict(handle.snapshot())), status_code=202
                )

        else:
            if enqueue:
                raise HTTPException(503, detail="runtime unavailable")
            attachment_plan = prepare_attachment_input(
                [
                    DraftAttachmentInput(draft_id=item.draft_id, kind=item.kind)
                    for item in decoded.draft_attachments
                ],
                model_id=bridge.persistent_model(decoded.thread_id, default=boot.default_model),
                store=runtime.attachment_store,
                capability_resolver=runtime.attachment_capabilities,
                session_files_available=runtime.session_files_available,
            )

        return run_stream_response(
            handle,
            encode_stream(
                lambda: bridge.bind_persistent(boot),
                decoded.new_user_input,
                thread_id=decoded.thread_id,
                run_id=decoded.run_id,
                accept=accept,
                agent_runtime=runtime.agent_runtime,
                channel="text",
                surface=DESKTOP_CHAT_SURFACE,
                turn_coordinator=runtime.turn_coordinator,
                run_handle=handle,
                polling=True,
                run_conversation=stream,
            ),
            media_type=EventEncoder(accept=accept).get_content_type(),
        )

    app.include_router(router)
