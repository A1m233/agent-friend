"""控制平面 HTTP 路由：拨打 / 查询 / 挂断通话。

Endpoint 列表：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| ``POST`` | ``/voice/calls`` | 拨打通话 |
| ``POST`` | ``/voice/calls/targeted`` | 锁定原会话身份拨打通话 |
| ``GET``  | ``/voice/calls/{call_id}`` | 查通话状态 |
| ``POST`` | ``/voice/calls/{call_id}/stop`` | 挂断（幂等） |

详见 docs/requirements/007-voice-call/design.md §4.3。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from ..assembly import VoiceBridgeRuntime
from ..callbacks import DecodedVolcCallback, decode_volc_callback_payload
from ..calls import CallBinding, VoiceCallEvent
from ..errors import (
    ChatCredentialMissingError,
    UnknownCallError,
    VoiceBridgeError,
    VoiceCredentialMissingError,
)
from ..latency import log_latency, monotonic_ms
from ..rtc import build_scenes
from ..rtc.token import RoomTokenSigner
from ..runtime_config import credentials_from_settings

logger = logging.getLogger(__name__)


class StartCallBody(BaseModel):
    """``POST /voice/calls`` 请求 body。"""

    session_id: str | None = Field(None, description="续上已有 session；不传则在 agent_bridge 新建")
    expected_session_created_at: str | None = None
    expected_voice_instance_id: str | None = None
    persona: str | None = Field(None, description="新建 session 时使用，不传走 agent_bridge 默认")
    model: str | None = Field(None, description="新建 session 时使用，不传走 agent_bridge 默认")
    welcome_message: str | None = Field(
        None, description="覆盖默认欢迎语；不传走 settings.welcome_message"
    )
    trace_id: str | None = Field(None, description="端到端 latency trace id；不传则回退到 call_id")
    defer_start: bool = Field(
        False,
        description="仅 smoke 调试用：先返回 RTC 凭证，等浏览器入房开麦后再启动 AIGC",
    )


class StartCallResponse(BaseModel):
    """``POST /voice/calls`` 响应。"""

    call_id: str
    session_id: str
    session_created_at: str | None = None
    state: str
    rtc_app_id: str
    room_id: str
    user_id: str
    token: str
    trace_id: str


class CallStateResponse(BaseModel):
    """``GET /voice/calls/{call_id}`` 响应。"""

    call_id: str
    session_id: str
    state: str
    started_at: str


class StopCallResponse(BaseModel):
    """``POST /voice/calls/{call_id}/stop`` 响应。"""

    call_id: str
    state: str


class StartAgentResponse(BaseModel):
    """``POST /voice/calls/{call_id}/start-agent`` 响应。"""

    call_id: str
    state: str


def register_control_routes(app: FastAPI, runtime: VoiceBridgeRuntime) -> None:
    """把控制平面路由挂到 FastAPI 实例。"""
    router = APIRouter(prefix="/voice", tags=["voice-control"])

    def ensure_voice_credentials_configured() -> None:
        missing = credentials_from_settings(runtime.settings).missing_names()
        if missing:
            raise VoiceCredentialMissingError(detail="missing: " + ", ".join(missing))

    def ensure_chat_credentials_configured() -> None:
        missing = runtime.missing_chat_credentials() if runtime.missing_chat_credentials else ()
        if missing:
            raise ChatCredentialMissingError(detail="missing: " + ", ".join(missing))

    async def start_voice_chat_for_binding(
        binding: CallBinding,
        *,
        welcome_message: str | None,
    ) -> None:
        """按已登记的 call binding 拉起火山 RTC AIGC 任务。"""
        if binding.session_created_at:
            await runtime.agent_bridge.check_call(
                binding.session_id, binding.session_created_at, binding.call_id
            )
        logger.info(
            "voice start_agent call_id=%s session_id=%s room_id=%s",
            binding.call_id,
            binding.session_id,
            binding.room_id,
        )
        started_ms = monotonic_ms()
        log_latency(
            logger,
            "start_voice_chat_begin",
            call_id=binding.call_id,
            session_id=binding.session_id,
            trace_id=binding.trace_id or binding.call_id,
            room_id=binding.room_id,
        )
        scenes = build_scenes(
            settings=runtime.settings,
            call_id=binding.call_id,
            room_id=binding.room_id,
            bot_user_id=binding.bot_user_id,
            target_user_id=binding.target_user_id,
            welcome_message=welcome_message,
        )
        await runtime.rtc_client.start_voice_chat(scenes)
        runtime.call_registry.update_state(binding.call_id, "active")
        log_latency(
            logger,
            "start_voice_chat_ok",
            call_id=binding.call_id,
            session_id=binding.session_id,
            trace_id=binding.trace_id or binding.call_id,
            elapsed_ms=monotonic_ms() - started_ms,
        )

    async def cleanup_empty_created_session(binding: CallBinding) -> bool:
        """删除 voice_bridge 自建且没有实际对话消息的空 session。"""
        if not binding.created_session or not binding.creation_identity:
            return False

        try:
            has_dialog = await runtime.agent_bridge.has_dialog(binding.session_id)
        except VoiceBridgeError as e:
            logger.warning(
                "读取语音临时 session 失败，跳过空会话清理: call_id=%s session_id=%s error=%s",
                binding.call_id,
                binding.session_id,
                e,
            )
            return False

        if has_dialog:
            return False

        try:
            await runtime.agent_bridge.cleanup_empty_voice(
                binding.session_id,
                creation_identity=binding.creation_identity,
                operation_id=binding.call_id,
                session_created_at=binding.session_created_at,
            )
            logger.info(
                "已清理空语音 session: call_id=%s session_id=%s",
                binding.call_id,
                binding.session_id,
            )
            return True
        except VoiceBridgeError as e:
            logger.warning(
                "清理空语音 session 失败: call_id=%s session_id=%s error=%s",
                binding.call_id,
                binding.session_id,
                e,
            )
            return False

    async def release_session(binding: CallBinding) -> None:
        try:
            if binding.session_created_at:
                # The Bridge checks call ownership while reserving the session. If
                # deletion commits there is no channel left to switch back to text.
                if not await cleanup_empty_created_session(binding):
                    await runtime.agent_bridge.check_call(
                        binding.session_id,
                        binding.session_created_at,
                        binding.call_id,
                        release=True,
                    )
                return
            await runtime.agent_bridge.switch_channel(binding.session_id, "text")
        except VoiceBridgeError as e:
            logger.warning("挂断时未确认原会话切回文字: call_id=%s error=%s", binding.call_id, e)
        if not binding.session_created_at:
            await cleanup_empty_created_session(binding)

    @router.post("/calls", response_model=StartCallResponse, response_model_exclude_none=True)
    async def start_call(body: StartCallBody) -> StartCallResponse:
        return await dial(body, targeted=body.expected_session_created_at is not None)

    @router.post("/calls/targeted", response_model=StartCallResponse)
    async def targeted_call(body: StartCallBody) -> StartCallResponse:
        return await dial(body, targeted=True)

    async def dial(body: StartCallBody, *, targeted: bool) -> StartCallResponse:
        if (
            body.expected_voice_instance_id is not None
            and body.expected_voice_instance_id != runtime.call_registry.instance_id
        ):
            raise HTTPException(409, detail="voice_instance_changed")
        if targeted and (
            (body.session_id is None) != (body.expected_session_created_at is None)
            or body.session_id == ""
        ):
            raise HTTPException(422, detail="voice_target_required")
        call_id = str(uuid4())
        if not runtime.call_registry.reserve_dial(call_id):
            raise HTTPException(503, detail="voice_not_accepting")
        try:
            return await perform_dial(body, call_id, targeted)
        except BaseException:
            # No call id has reached the client. Do not leave an unreachable
            # pending call blocking normal shutdown after a failed RTC start.
            binding = runtime.call_registry.lookup(call_id)
            if binding is not None and binding.state == "pending":
                try:
                    if binding.session_created_at:
                        await release_session(binding)
                finally:
                    runtime.call_registry.update_state(call_id, "error")
            raise
        finally:
            runtime.call_registry.release_dial(call_id)

    async def perform_dial(body: StartCallBody, call_id: str, targeted: bool) -> StartCallResponse:
        """拨打通话：创建/绑 session → 调火山 ``StartVoiceChat`` → 返回 RTC 凭证。"""
        settings = runtime.settings
        start_ms = monotonic_ms()
        request_trace_id = body.trace_id or ""
        log_latency(
            logger,
            "start_call_inbound",
            trace_id=request_trace_id or None,
            has_session=body.session_id is not None,
            defer_start=body.defer_start,
        )
        try:
            ensure_voice_credentials_configured()
            ensure_chat_credentials_configured()
            created_session = body.session_id is None
            creation_identity = None
            session_created_at = None
            if targeted:
                created = await runtime.agent_bridge.bind_call(
                    call_id,
                    body.session_id,
                    body.expected_session_created_at,
                    body.persona,
                    body.model,
                )
                session_id = created.session_id
                creation_identity = created.creation_identity
                session_created_at = created.session_created_at
            elif body.session_id is None:
                created = await runtime.agent_bridge.create_session(
                    channel="voice",
                    persona=body.persona,
                    model=body.model,
                )
                session_id = created.session_id
                creation_identity = created.creation_identity
            else:
                await runtime.agent_bridge.switch_channel(body.session_id, "voice")
                session_id = body.session_id

            trace_id = request_trace_id or call_id
            room_id = f"room-{uuid4().hex[:12]}"
            bot_user_id = f"bot-{uuid4().hex[:8]}"
            target_user_id = f"user-{uuid4().hex[:8]}"

            now_ts = int(time.time())
            signer = RoomTokenSigner(
                app_id=settings.volc_rtc_app_id,
                app_key=settings.volc_rtc_app_key,
                room_id=room_id,
                user_id=target_user_id,
                issued_at=now_ts,
                nonce=uuid4().int & 0xFFFFFFFF,
                expire_at=now_ts + 24 * 3600,
            )
            signer.add_publish_privilege(now_ts + 24 * 3600)
            signer.add_subscribe_privilege(now_ts + 24 * 3600)
            token = signer.serialize()

            binding = CallBinding(
                call_id=call_id,
                session_id=session_id,
                state="pending",
                started_at=runtime.call_registry.now(),
                room_id=room_id,
                bot_user_id=bot_user_id,
                target_user_id=target_user_id,
                created_session=created_session,
                creation_identity=creation_identity,
                session_created_at=session_created_at,
                trace_id=trace_id,
            )
            runtime.call_registry.bind(binding)
            logger.info(
                "voice call created call_id=%s session_id=%s created_session=%s defer_start=%s",
                call_id,
                session_id,
                created_session,
                body.defer_start,
            )
            log_latency(
                logger,
                "call_created",
                call_id=call_id,
                session_id=session_id,
                trace_id=trace_id,
                created_session=created_session,
                elapsed_ms=monotonic_ms() - start_ms,
            )
            if not body.defer_start:
                async with binding.control:
                    await start_voice_chat_for_binding(
                        binding, welcome_message=body.welcome_message
                    )
                binding = runtime.call_registry.lookup(call_id) or binding

            response = StartCallResponse(
                call_id=call_id,
                session_id=session_id,
                session_created_at=session_created_at,
                state=binding.state,
                rtc_app_id=settings.volc_rtc_app_id,
                room_id=room_id,
                user_id=target_user_id,
                token=token,
                trace_id=trace_id,
            )
            log_latency(
                logger,
                "start_call_response",
                call_id=call_id,
                session_id=session_id,
                trace_id=trace_id,
                state=binding.state,
                elapsed_ms=monotonic_ms() - start_ms,
            )
            return response
        except VoiceBridgeError as e:
            logger.warning("拨打通话失败: %s", e)
            log_latency(
                logger,
                "start_call_error",
                trace_id=request_trace_id or None,
                error=e.info.error_code,
                elapsed_ms=monotonic_ms() - start_ms,
            )
            raise HTTPException(
                status_code=e.info.http_status,
                detail={"error": e.info.error_code, "message": e.info.user_message},
            ) from e

    @router.post("/calls/{call_id}/start-agent", response_model=StartAgentResponse)
    async def start_agent(call_id: str) -> StartAgentResponse:
        """延迟拉起 AIGC：用于 smoke 验证“用户入房开麦后再 StartVoiceChat”的时序。"""
        binding = runtime.call_registry.lookup(call_id)
        if binding is None:
            err = UnknownCallError()
            raise HTTPException(
                status_code=err.info.http_status,
                detail={"error": err.info.error_code, "message": err.info.user_message},
            )
        async with binding.control:
            return await begin_agent(runtime.call_registry.lookup(call_id) or binding)

    async def begin_agent(binding: CallBinding) -> StartAgentResponse:
        call_id = binding.call_id
        if binding.state != "pending":
            return StartAgentResponse(call_id=call_id, state=binding.state)

        try:
            await start_voice_chat_for_binding(binding, welcome_message=None)
        except VoiceBridgeError as e:
            runtime.call_registry.update_state(call_id, "error")
            logger.warning("延迟启动 AIGC 失败: %s", e)
            raise HTTPException(
                status_code=e.info.http_status,
                detail={"error": e.info.error_code, "message": e.info.user_message},
            ) from e

        return StartAgentResponse(call_id=call_id, state="active")

    @router.post("/callbacks/state/{call_id}")
    async def receive_state_callback(call_id: str, request: Request) -> dict[str, bool]:
        """火山 RTC 会话状态回调诊断入口。"""
        received_ms = monotonic_ms()
        payload: Any
        try:
            payload = await request.json()
        except ValueError:
            payload = (await request.body()).decode("utf-8", errors="replace")
        logger.info("voice state callback call_id=%s payload=%s", call_id, payload)
        binding = runtime.call_registry.lookup(call_id)
        decoded = decode_volc_callback_payload(payload)
        log_latency(
            logger,
            "volc_state_callback",
            call_id=call_id,
            session_id=binding.session_id if binding else None,
            trace_id=(binding.trace_id or binding.call_id) if binding else None,
            **_callback_latency_fields(decoded, binding),
            t_ms=received_ms,
        )
        _publish_call_event(runtime, call_id, decoded, binding)
        return {"ok": True}

    @router.post("/callbacks/subtitle/{call_id}")
    async def receive_subtitle_callback(call_id: str, request: Request) -> dict[str, bool]:
        """火山 RTC 字幕/ASR 回调诊断入口。"""
        received_ms = monotonic_ms()
        payload: Any
        try:
            payload = await request.json()
        except ValueError:
            payload = (await request.body()).decode("utf-8", errors="replace")
        logger.info("voice subtitle callback call_id=%s payload=%s", call_id, payload)
        binding = runtime.call_registry.lookup(call_id)
        decoded = decode_volc_callback_payload(payload)
        log_latency(
            logger,
            "volc_subtitle_callback",
            call_id=call_id,
            session_id=binding.session_id if binding else None,
            trace_id=(binding.trace_id or binding.call_id) if binding else None,
            **_callback_latency_fields(decoded, binding),
            t_ms=received_ms,
        )
        _publish_call_event(runtime, call_id, decoded, binding)
        return {"ok": True}

    @router.websocket("/calls/{call_id}/events")
    async def call_events(call_id: str, websocket: WebSocket) -> None:
        """Frontend subscription for fine-grained voice call status events."""
        if runtime.call_registry.lookup(call_id) is None:
            await websocket.close(code=1008)
            return
        await websocket.accept()
        queue = runtime.call_events.subscribe(call_id)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    await websocket.send_json({"type": "ping", "callId": call_id})
                    continue
                await websocket.send_json(event.to_json())
        except WebSocketDisconnect:
            return
        finally:
            runtime.call_events.unsubscribe(call_id, queue)

    @router.get("/calls/{call_id}", response_model=CallStateResponse)
    async def get_call(call_id: str) -> CallStateResponse:
        """查通话当前状态。"""
        binding = runtime.call_registry.lookup(call_id)
        if binding is None:
            err = UnknownCallError()
            raise HTTPException(
                status_code=err.info.http_status,
                detail={"error": err.info.error_code, "message": err.info.user_message},
            )
        return CallStateResponse(
            call_id=binding.call_id,
            session_id=binding.session_id,
            state=binding.state,
            started_at=binding.started_at.isoformat(),
        )

    @router.post("/calls/{call_id}/stop", response_model=StopCallResponse)
    async def stop_call(call_id: str) -> StopCallResponse:
        """挂断通话（幂等）。"""
        binding = runtime.call_registry.lookup(call_id)
        if binding is None:
            return StopCallResponse(call_id=call_id, state="stopped")
        async with binding.control:
            return await finish_call(runtime.call_registry.lookup(call_id) or binding)

    async def finish_call(binding: CallBinding) -> StopCallResponse:
        call_id = binding.call_id
        if binding.state == "stopped":
            return StopCallResponse(call_id=call_id, state="stopped")
        runtime.call_registry.begin_stop(call_id)

        if binding.state == "active":
            try:
                await runtime.rtc_client.stop_voice_chat(
                    app_id=runtime.settings.volc_rtc_app_id,
                    room_id=binding.room_id,
                    task_id=binding.call_id,
                )
            except VoiceBridgeError as e:
                logger.warning("StopVoiceChat 失败（吞掉以保证幂等）: %s", e)

        await release_session(binding)
        runtime.call_registry.update_state(call_id, "stopped")
        return StopCallResponse(call_id=call_id, state="stopped")

    app.include_router(router)


def _callback_latency_fields(
    decoded: DecodedVolcCallback,
    binding: CallBinding | None,
) -> dict[str, Any]:
    return {
        "state": decoded.stage,
        "payload_type": decoded.payload_type,
        "round_id": decoded.round_id,
        "stage_code": decoded.stage_code,
        "event_time_ms": decoded.event_time_ms,
        "task_id": decoded.task_id,
        "callback_user_id": decoded.user_id,
        "speaker": _callback_speaker(decoded.user_id, binding),
        "definite": decoded.definite,
        "sequence": decoded.sequence,
        "text_len": decoded.text_len,
        "item_count": decoded.item_count,
    }


def _callback_speaker(user_id: str, binding: CallBinding | None) -> str:
    if not user_id or binding is None:
        return ""
    if user_id == binding.bot_user_id:
        return "bot"
    if user_id == binding.target_user_id:
        return "user"
    return "unknown"


def _publish_call_event(
    runtime: VoiceBridgeRuntime,
    call_id: str,
    decoded: DecodedVolcCallback,
    binding: CallBinding | None,
) -> None:
    stage = decoded.stage
    if not stage:
        return
    runtime.call_events.publish(
        VoiceCallEvent(
            type="callback",
            call_id=call_id,
            stage=stage,
            speaker=_callback_speaker(decoded.user_id, binding),
            round_id=decoded.round_id,
            definite=decoded.definite,
            text_len=decoded.text_len,
        )
    )
