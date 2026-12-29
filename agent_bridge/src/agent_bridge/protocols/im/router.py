"""Accept bound IM inputs and deliver their assistant segments through the originating channel."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from contextlib import nullcontext, suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from agent.attachments import AttachmentError, AttachmentRef
from agent.attachments.input_policy import AttachmentInputPolicy
from agent.conversation_events import AssistantImage, AssistantImageStart, CommandProgressReply
from agent.latency import RunLatencyContext, log_run_latency, monotonic_ms
from agent.message_references import QuotedTextReference
from agent.runtime import RunOutcome
from agent.runtime.steering import InputNotConfirmed
from agent.session_requests import RequestOptions
from agent.session_requests.errors import InputTargetChanged
from agent.system_prompt import IM_QQ_SURFACE, InteractionSurfaceId
from llm_providers.catalog import ModelRouteCapabilities

from agent import (
    AssistantMessageMetadata,
    ContextCompactionStatus,
    Conversation,
    TextDelta,
    ToolCallResult,
)
from llm_providers import model_capabilities

from ...errors import map_exception
from ...session_bridge import PersistentBootstrap, SessionBridge
from .approvals import IMApprovalService
from .content import OutboundContent, OutboundImage, OutboundTextFormat
from .control import menu_controls
from .delivery.images import deliver_images
from .delivery.models import TrackedStream
from .delivery.ordinary import ObservedStream, ReplyDelivery, ReplyRecovery
from .delivery.recovery import recover_reply, send_observed
from .delivery.reply_store import ReplyPart, ReplyRoute, ReplyStore
from .dispatch_guard import dispatch_guard
from .event import InboundEvent
from .media import InboundMedia, render_model_media_context, render_user_media_notice
from .provider import IMOutboundProvider, IMProvider, OutboundSendResult
from .qq_references import qq_current_message_aliases
from .reference_aliases import IMReferenceAliasIndex
from .reply_segments import (
    IMReplySegments,
    IMReplyTarget,
    ReplySegment,
    platform_message_keys,
    user_message_id,
)
from .reply_style import Bubble, IMReplyStyle, send_bubbles
from .state import IMSessionBinding
from .streaming import (
    IMStreamSession,
    IMTextStreamingProvider,
    OutboundStreamContext,
    StreamProgressUpdate,
    StreamRelay,
)

__all__ = ["FALLBACK_TEXT", "IMRouter"]

if TYPE_CHECKING:
    from ...session_requests import SessionRequestService

logger = logging.getLogger(__name__)


FALLBACK_TEXT = "这轮回答中断了，没有生成完整回复。请稍后重试。"
"""未识别异常或空输出时 IM 回写的兜底文案。

固定文案,不走 persona 渲染 —— 这是 channel 层 fallback,语义不该过 persona 层
(persona 是 agent 主链路的概念,channel 出问题时连主链路都跑不起来)。
"""


SendCallback = Callable[[OutboundContent], Awaitable[OutboundSendResult | None]]
"""IM adapter 提供给 Router 的回写回调签名。"""

_STREAM_END = object()
_STREAM_INTERRUPTED_SUFFIX = "\n\n（回复生成中断，请稍后重试。）"
_STREAM_MENU_TEXT = "操作"
_STREAM_MENU_DELAY_SECONDS = 0.8
_IM_SURFACES: dict[str, InteractionSurfaceId] = {"qq": IM_QQ_SURFACE}


class _IMRunCancelled(Exception):
    """Keep runtime cancellation separate from model or transport failure."""


def _surface_for_im(im_type: str) -> InteractionSurfaceId:
    try:
        return _IM_SURFACES[im_type]
    except KeyError as exc:
        raise RuntimeError(f"IM adapter missing interaction surface: {im_type}") from exc


def _missing_tool_boundary(parts: list[str], incoming: str) -> str:
    """让工具调用前后的 assistant 文本至少相隔一个 Markdown 段落。"""
    existing = "".join(parts)
    trailing_newlines = len(existing) - len(existing.rstrip("\n"))
    leading_newlines = len(incoming) - len(incoming.lstrip("\n"))
    return "\n" * max(0, 2 - trailing_newlines - leading_newlines)


class IMRouter:
    """IM inbound → agent 主链路 → IM outbound 的转发层。

    Args:
        session_bridge: 复用现成的 :class:`SessionBridge`,走它的 persistent
            模式,session_id 由 :meth:`session_id_for` 决定。
        default_persona: ``PersistentBootstrap.default_persona`` 用的默认人格 slug
            (从 :class:`BridgeRuntime` 拿)。
        default_model: ``PersistentBootstrap.default_model`` 用的默认 LLM model
            (从 :class:`BridgeRuntime` 拿)。
    """

    def __init__(
        self,
        session_bridge: SessionBridge,
        default_persona: str,
        default_model: str,
        reference_aliases: IMReferenceAliasIndex | None = None,
        capability_resolver: Callable[[str], ModelRouteCapabilities] = model_capabilities,
        session_files_available: Callable[[], bool] | None = None,
        approvals: IMApprovalService | None = None,
        reply_style: IMReplyStyle | None = None,
        request_service: SessionRequestService | None = None,
        reply_db: Path | None = None,
    ) -> None:
        self._capability_resolver = capability_resolver
        self._session_files_available = session_files_available or (lambda: False)
        self._bridge = session_bridge
        self._default_persona = default_persona
        self._default_model = default_model
        self._reference_aliases = reference_aliases
        self._approvals = approvals
        self._reply_style = reply_style
        self._requests = request_service
        self._reply_db = reply_db
        self._recovery: ReplyRecovery | None = None
        self._opening = asyncio.Lock()
        self._replies = IMReplySegments(self._deliver_segment)

    def session_id_for(self, im_type: str, event: InboundEvent) -> str:
        """计算 IM inbound 应该挂在哪个 session 上。**策略扩展点**。

        本期实装 = ``f"im:{im_type}:{event.chat_id}"``:每个 IM user(``chat_id``)
        一个独立的、永久复用的 session。session_id 稳定 → 现有
        :class:`JsonlSessionStore` 自动落盘 → 重启 / 重连不丢上下文。

        **未来路线**(改这个 method 即可,业务代码零改动):

        - 跟桌宠共享 session:``return current_desktop_session_id()``
        - 按时间切:``return f"im:{im_type}:{event.chat_id}:{date()}"``
        - 按主题切:``return classify_topic(event.content)``

        Args:
            im_type: 平台标识(``"qq"`` 等)。
            event: inbound 事件,本期实装只用 ``event.chat_id``;子类策略可以
                读 ``event.content`` / ``event.timestamp`` 等做更复杂决策。

        Returns:
            session_id 字符串,作为 :class:`PersistentBootstrap.thread_id` 直接走
            :meth:`SessionBridge.bind_persistent`。
        """
        return f"im:{im_type}:{event.chat_id}"

    async def handle_inbound(
        self,
        im_type: str,
        event: InboundEvent,
        provider_or_send: IMOutboundProvider | SendCallback,
        attachments: tuple[AttachmentRef, ...] = (),
        media: tuple[InboundMedia, ...] = (),
        references: tuple[QuotedTextReference, ...] = (),
        *,
        session_id: str | None = None,
        source_message_ids: tuple[str, ...] = (),
        binding: IMSessionBinding | None = None,
        binding_current: Callable[[], bool] | None = None,
        durable: bool = False,
    ) -> None:
        if self._requests is None:
            await self._run_or_deliver(
                im_type,
                event,
                provider_or_send,
                attachments,
                media,
                references,
                session_id=session_id,
                source_message_ids=source_message_ids,
            )
            return
        if binding is None or binding.session_id != session_id or binding_current is None:
            raise ValueError("shared IM input requires a validated session binding")
        if not isinstance(provider_or_send, IMOutboundProvider) or not binding_current():
            if durable:
                raise InputTargetChanged()
            return
        source_ids = source_message_ids or (event.message_id,)
        keys = platform_message_keys(binding, source_ids)
        if not keys:
            raise ValueError("QQ message has no platform identity")
        target = IMReplyTarget(
            binding,
            provider_or_send,
            event,
            user_message_id(keys[-1]),
            source_ids,
            media,
            binding_current,
            asyncio.get_running_loop(),
        )
        self._replies.register(target)
        try:
            receipt = await asyncio.to_thread(
                self._requests.receive_human,
                boot=PersistentBootstrap(
                    thread_id=binding.session_id,
                    new_user_input=event.content,
                    default_persona=self._default_persona,
                    default_model=self._default_model,
                ),
                run_id=uuid4().hex,
                user_event_id=target.message_id,
                expected_session_created_at=binding.session_created_at,
                options=RequestOptions(attachments=attachments),
                references=references,
                source={
                    "kind": "im",
                    "platform": im_type,
                    "platform_message_keys": list(keys),
                    "binding_version": binding.updated_at.isoformat(),
                },
                surface=_surface_for_im(im_type),
                interaction_destination_id=target.destination_id,
                turn_context=render_model_media_context(media),
                latency_started_ms=monotonic_ms(),
            )
        except asyncio.CancelledError:
            self._replies.discard(target)
            raise
        except Exception as exc:
            # A lost ACK can leave the input committed. Keep its live target if so.
            try:
                if durable:
                    recorded = await asyncio.to_thread(
                        self._requests.lookup_human_source,
                        binding.session_id,
                        keys[-1],
                        expected_session_created_at=binding.session_created_at,
                        message_id=target.message_id,
                    )
                else:
                    recorded = await asyncio.to_thread(
                        self._requests.lookup_human_input, binding.session_id, target.message_id
                    )
            except (InputTargetChanged, ValueError):
                self._replies.discard(target)
                raise
            except Exception:
                # A live run may already have consumed the message. Leave its
                # segment listener in place while the inbox checks the receipt.
                raise InputNotConfirmed("input_receipt_temporarily_unavailable") from exc
            if recorded is None:
                self._replies.discard(target)
                if not durable and binding_current():
                    await send_observed(
                        provider_or_send.send,
                        OutboundContent(
                            chat_scope=event.chat_scope,
                            chat_id=event.chat_id,
                            reply_to_message_id=event.message_id,
                            text=map_exception(exc).message,
                        ),
                    )
                raise
            receipt = recorded
        target.run_id = receipt.run_id
        await asyncio.to_thread(
            self._register_user_alias,
            provider_or_send,
            im_type=im_type,
            event=event,
            session_id=binding.session_id,
            user_event_id=receipt.message_id,
            source_message_ids=source_ids,
        )

    def on_runtime_event(self, session_id: str, run_id: str, event: Any) -> None:
        if self._approvals is not None and event.type == "assistant_segment_started":
            target = self._replies.segment_target(session_id, event)
            self._approvals.set_reply_target(session_id, run_id, target)
        self._replies.on_event(session_id, run_id, event)

    def pending_for_update(self) -> bool:
        return self._replies.pending_for_update() or bool(self._recovery and self._recovery.active)

    def update_binding(
        self, session_id: str, message_id: str, destination_id: str
    ) -> IMSessionBinding | None:
        return self._replies.update_binding(session_id, message_id, destination_id)

    def update_reply_confirmed(
        self, binding: IMSessionBinding, run_id: str, message_id: str, segment_id: str
    ) -> bool:
        return self._recovery is not None and self._recovery.store.confirmed_reply(
            binding, run_id, message_id, segment_id
        )

    async def stop_delivery(self) -> None:
        await self._replies.stop()

    def on_runtime_terminal(
        self, session_id: str, run_id: str, outcome: RunOutcome | str, reason: str = ""
    ) -> None:
        if self._approvals is not None:
            self._approvals.finish_shared_run(session_id, run_id)
        error: Exception | None = None
        if outcome == RunOutcome.CANCELLED:
            error = _IMRunCancelled()
        elif outcome != RunOutcome.COMPLETED:
            error = RuntimeError(reason or "runtime terminated")
        self._replies.on_terminal(session_id, run_id, error)

    async def _reply_recovery(self) -> ReplyRecovery | None:
        # A missing/locked channel ledger must not prevent desktop startup.
        # Do not fall back to untracked delivery if initialization fails.
        if self._reply_db is None:
            return None
        async with self._opening:
            if self._recovery is None:
                store = await asyncio.to_thread(ReplyStore, self._reply_db)
                self._recovery = ReplyRecovery(store, self._bridge, self._reference_aliases)
            return self._recovery

    async def recover_replies(
        self, provider: IMProvider, binding_current: Callable[[IMSessionBinding], bool]
    ) -> None:
        recovery = await self._reply_recovery()
        if recovery is not None:
            await recovery.resume(provider, binding_current)

    async def _deliver_segment(self, segment: ReplySegment) -> None:
        target = segment.target
        if not await asyncio.to_thread(target.current):
            return
        recovery = await self._reply_recovery()
        delivery = None
        if recovery is not None:
            route = ReplyRoute.from_segment(segment)
            if route.key in recovery.active:
                return
            delivery = ReplyDelivery(recovery.store, route, target.current)
            recovery.active.add(route.key)
        try:
            if delivery is not None and not await asyncio.to_thread(
                delivery.store.begin, delivery.route
            ):
                return
            # Durable sends (including each stream frame) install a final guard
            # immediately before the HTTP call. Avoid a second identity read.
            with dispatch_guard(target.current) if delivery is None else nullcontext():
                await self._run_or_deliver(
                    target.binding.key.im_type,
                    target.event,
                    target.provider,
                    media=target.media,
                    session_id=target.binding.session_id,
                    source_message_ids=target.source_ids,
                    segment=segment,
                    delivery=delivery,
                )
        finally:
            if recovery is not None and delivery is not None:
                recovery.active.discard(delivery.key)

    async def _run_or_deliver(
        self,
        im_type: str,
        event: InboundEvent,
        provider_or_send: IMOutboundProvider | SendCallback,
        attachments: tuple[AttachmentRef, ...] = (),
        media: tuple[InboundMedia, ...] = (),
        references: tuple[QuotedTextReference, ...] = (),
        *,
        session_id: str | None = None,
        source_message_ids: tuple[str, ...] = (),
        segment: ReplySegment | None = None,
        delivery: ReplyDelivery | None = None,
    ) -> None:
        """处理一条 IM inbound:装配 Conversation → 跑一轮 → 回写 outbound。

        Args:
            im_type: 平台标识,用于 :meth:`session_id_for`。
            event: inbound 事件;``event.content`` 作为 ``new_user_input`` 喂给
                ``Conversation.stream``。
            provider_or_send: adapter 实例；兼容旧调用方直接传 send callback。

        异常策略:
            ``Conversation.stream`` / ``bind_persistent`` 抛任何异常 → log
            exception + 回写共享错误映射产生的安全文案,**不向上抛**(IM 长连
            不该因为单轮挂掉而断开)。
        """
        latency_started_ms = monotonic_ms()
        send = _send_callback(provider_or_send)

        def current() -> bool:
            return segment is None or segment.target.current()

        def body_allowed() -> bool:
            return segment is None or not segment.target.stopped.is_set()

        async def send_fn(
            content: OutboundContent,
            *,
            index: int | None = None,
            status: bool = False,
            progress_id: str | None = None,
        ) -> OutboundSendResult | None:
            if not current():
                return OutboundSendResult("failed", error_kind="binding_changed")
            if not status and not body_allowed():
                return OutboundSendResult("failed", error_kind="stopped")
            if delivery is not None:
                return await delivery.send(
                    send,
                    content,
                    index=index,
                    allowed=None if status else body_allowed,
                    progress_id=progress_id,
                )
            with dispatch_guard(lambda: status or body_allowed()):
                return await send(content)

        session_id = session_id or self.session_id_for(im_type, event)
        user_event_id = segment.target.message_id if segment is not None else uuid4().hex
        logger.info(
            "IM inbound router start im_type=%s session_id=%s chat_scope=%s chat_id=%s "
            "message_id=%s content_len=%d stripped_content_len=%d attachment_count=%d",
            im_type,
            session_id,
            event.chat_scope,
            event.chat_id,
            event.message_id,
            _text_len(event.content),
            _text_len((event.content or "").strip()),
            _attachment_count(event),
        )
        boot = PersistentBootstrap(
            thread_id=session_id,
            new_user_input=event.content,
            default_persona=self._default_persona,
            default_model=self._default_model,
        )

        if attachments:
            model = self._bridge.persistent_model(session_id, default=self._default_model)
            capabilities = self._capability_resolver(model)
            try:
                AttachmentInputPolicy(
                    capabilities.tool_calling, self._session_files_available()
                ).validate(list(attachments))
            except AttachmentError as exc:
                await send_fn(
                    OutboundContent(
                        chat_id=event.chat_id,
                        chat_scope=event.chat_scope,
                        text=str(exc),
                        reply_to_message_id=event.message_id,
                    )
                )
                return

        model_media_context = render_model_media_context(media)
        media_notice = render_user_media_notice(media)
        reply_prefix = f"（{media_notice}）\n\n" if media_notice else ""

        text_format: OutboundTextFormat = "markdown"
        include_menu = True
        stream_trace = uuid4().hex[:12]
        run_id = segment.run_id if segment is not None else None
        run_latency = (
            RunLatencyContext(
                run_id=run_id,
                session_id=session_id,
                started_ms=latency_started_ms,
            )
            if run_id is not None
            else None
        )
        log_run_latency(
            logger,
            run_latency,
            "im_turn_start",
            im_type=im_type,
            stream_trace=stream_trace,
        )
        natural = self._reply_style if self._reply_style and self._reply_style.enabled() else None
        stream_session = (
            None
            if natural
            else self._open_stream(
                provider_or_send,
                event,
                stream_trace=stream_trace,
                run_id=run_id,
                session_id=session_id,
                latency_started_ms=latency_started_ms,
            )
        )
        relay: StreamRelay | None = None
        delta_queue: asyncio.Queue[object] | None = None
        relay_task: asyncio.Task[None] | None = None
        on_text_delta: Callable[[str], None] | None = None
        on_compaction_progress: Callable[[StreamProgressUpdate], None] | None = None
        stop_delivery = threading.Event()
        image_barrier = threading.Event()

        def observe_output(output: object) -> None:
            if isinstance(output, (AssistantImageStart, AssistantImage)):
                image_barrier.set()

        def publish_delta(delta: str) -> None:
            if (
                not image_barrier.is_set()
                and delta_queue is not None
                and not stop_delivery.is_set()
            ):
                delivery_loop.call_soon_threadsafe(delta_queue.put_nowait, delta)

        delivery_loop = asyncio.get_running_loop()
        on_text_delta = publish_delta
        tracked = im_type == "qq" and isinstance(stream_session, TrackedStream)
        if delivery is not None and stream_session is not None and tracked:
            stream_session = ObservedStream(
                stream_session, delivery, lambda: stop_delivery.is_set() or not body_allowed()
            )

        async def send_progress() -> None:
            receipt = await send_observed(
                send_fn,
                OutboundContent(
                    chat_id=event.chat_id,
                    chat_scope=event.chat_scope,
                    reply_to_message_id=event.message_id,
                    text="正在整理较长对话，稍后继续回复。",
                ),
            )
            logger.info(
                "IM progress delivery stream_trace=%s outcome=%s error_kind=%s",
                stream_trace,
                receipt.outcome,
                receipt.error_kind,
            )

        async def send_command_reply(reply: CommandProgressReply) -> None:
            receipt = await send_observed(
                lambda content: send_fn(content, progress_id=reply.message_id),
                OutboundContent(
                    chat_id=event.chat_id,
                    chat_scope=event.chat_scope,
                    reply_to_message_id=event.message_id,
                    text=reply.text,
                ),
            )
            if receipt.outcome == "delivered":
                await asyncio.to_thread(
                    self._register_outbound_alias,
                    provider_or_send,
                    im_type=im_type,
                    event=event,
                    session_id=session_id,
                    event_uuid=reply.message_id,
                    provider_message_id=receipt.provider_message_id,
                )
            else:
                logger.warning(
                    "IM command reply stream_trace=%s outcome=%s error_kind=%s",
                    stream_trace,
                    receipt.outcome,
                    receipt.error_kind,
                )

        if stream_session is not None:
            delta_queue = asyncio.Queue()
            relay = StreamRelay(
                stream_session,
                stream_trace=stream_trace,
                progress_sender=send_progress if im_type == "qq" else None,
                # Checking the session header here on every token would put disk
                # reads on the model's hot path. ObservedStream checks per frame.
                should_stop=lambda: (
                    stop_delivery.is_set()
                    or not body_allowed()
                    or (delivery is None and not current())
                ),
            )
            relay_task = asyncio.create_task(relay.feed_from_queue(delta_queue, _STREAM_END))
            loop = asyncio.get_running_loop()

            def publish_progress(update: StreamProgressUpdate) -> None:
                if not stop_delivery.is_set():
                    loop.call_soon_threadsafe(delta_queue.put_nowait, update)

            on_compaction_progress = publish_progress
            if reply_prefix:
                delta_queue.put_nowait(reply_prefix)
            logger.info(
                "IM stream eligible stream_trace=%s run_id=%s im_type=%s session_id=%s "
                "message_id=%s chat_scope=%s",
                stream_trace,
                run_id or "",
                im_type,
                session_id,
                event.message_id,
                event.chat_scope,
            )
        try:
            surface = _surface_for_im(im_type)
            origin_destination_id = _origin_destination_id(
                provider_or_send,
                im_type=im_type,
                event=event,
                session_id=session_id,
            )

            def run_turn() -> str:
                try:
                    return self._run_turn_sync(
                        boot,
                        attachments,
                        references,
                        on_text_delta,
                        on_compaction_progress,
                        model_media_context,
                        surface,
                        origin_destination_id,
                        user_event_id,
                        observe_output,
                    )
                except BaseException:
                    if tracked:
                        stop_delivery.set()
                    raise

            if segment is None:
                agent_text = await asyncio.to_thread(run_turn)
            else:
                agent_text = await _consume_reply_segment(
                    segment,
                    publish_delta,
                    on_compaction_progress,
                    observe_output,
                    send_command_reply,
                )
        except asyncio.CancelledError:
            stop_delivery.set()
            if relay_task is not None:
                relay_task.cancel()
                with suppress(asyncio.CancelledError):
                    await relay_task
            logger.info("IM delivery cancelled stream_trace=%s", stream_trace)
            raise
        except Exception as exc:
            cancelled = isinstance(exc, _IMRunCancelled)
            if tracked or cancelled:
                stop_delivery.set()
            fallback_text = "本轮已取消。" if cancelled else map_exception(exc).message
            log_run_latency(
                logger,
                run_latency,
                "im_agent_failed",
                error_type=type(exc).__name__,
            )
            partial_text = await _finish_relay(delta_queue, relay_task, relay)
            if not current():
                return
            if tracked and isinstance(stream_session, TrackedStream):
                status_text = fallback_text
                state = stream_session.delivery_state()
                if stream_session.has_started and not stream_session.is_failed:
                    await stream_session.abort(
                        state.accepted_text + "\n\n" + status_text,
                        "cancelled" if cancelled else "generation_failed",
                    )
                state = stream_session.delivery_state()
                status_outcome = "delivered" if state.terminal_accepted else "not_sent"
                if not state.terminal_accepted and (
                    state.failure is None or state.failure.recoverable
                ):
                    receipt = await send_observed(
                        lambda content: send_fn(content, status=True),
                        OutboundContent(
                            chat_id=event.chat_id,
                            chat_scope=event.chat_scope,
                            reply_to_message_id=event.message_id,
                            text=status_text,
                        ),
                    )
                    status_outcome = receipt.outcome
                logger.info(
                    "IM delivery interrupted stream_trace=%s generation=%s "
                    "accepted_chars=%d status_outcome=%s",
                    stream_trace,
                    "cancelled" if cancelled else "failed",
                    len(state.accepted_text),
                    status_outcome,
                )
                return
            if segment is not None and (cancelled or not body_allowed()):
                await send_fn(
                    OutboundContent(
                        chat_id=event.chat_id,
                        chat_scope=event.chat_scope,
                        reply_to_message_id=event.message_id,
                        text=fallback_text,
                    ),
                    status=True,
                )
                return
            logger.exception(
                "IM turn 跑挂 (im_type=%s, session=%s, message_id=%s, content_len=%d, "
                "stream_trace=%s, stream_started=%s)",
                im_type,
                session_id,
                event.message_id,
                _text_len(event.content),
                stream_trace,
                stream_session.has_started if stream_session is not None else False,
            )
            if stream_session is not None and stream_session.has_started:
                self._register_user_alias(
                    provider_or_send,
                    im_type=im_type,
                    event=event,
                    session_id=session_id,
                    user_event_id=user_event_id,
                )
                interrupted = (partial_text or fallback_text) + _STREAM_INTERRUPTED_SUFFIX
                await stream_session.abort(interrupted, type(exc).__name__)
                log_run_latency(
                    logger,
                    run_latency,
                    "im_turn_done",
                    outcome="failed",
                    delivery="stream_aborted",
                )
                return
            agent_text = fallback_text
            text = reply_prefix + fallback_text
            text_format = "plain_text"
            include_menu = False
        else:
            log_run_latency(
                logger,
                run_latency,
                "im_agent_done",
                response_chars=len(agent_text),
            )
            await _finish_relay(delta_queue, relay_task, relay)
            text = reply_prefix + agent_text

        if not current() or not body_allowed():
            return
        await asyncio.to_thread(
            self._register_user_alias,
            provider_or_send,
            im_type=im_type,
            event=event,
            session_id=session_id,
            user_event_id=user_event_id,
            source_message_ids=source_message_ids,
        )
        if segment is None:
            assistant_event = self._bridge.assistant_event_after(session_id, user_event_id)
            image_events = sorted(
                self._bridge.assistant_events_after(session_id, user_event_id),
                key=lambda item: item.payload.get("item_index", 0),
            )
        else:
            image_events = [
                item
                for item in await asyncio.to_thread(
                    lambda: [
                        self._bridge.persistent_event(session_id, uid)
                        for uid in segment.text_item_ids
                    ]
                )
                if item is not None and item.type == "assistant_message"
            ]
            assistant_event = image_events[-1] if image_events else None
            if not agent_text and not image_events and segment.interrupted:
                return
        assistant_sources = tuple(item.uuid for item in image_events)
        resumable = (
            delivery is not None
            and segment is not None
            and not segment.interrupted
            and segment.failure is None
            and bool(assistant_sources)
        )
        if any("generated_image" in item.payload for item in image_events):
            base = OutboundContent(
                chat_id=event.chat_id,
                chat_scope=event.chat_scope,
                reply_to_message_id=event.message_id,
                text="",
            )
            parts: list[OutboundContent] = []
            sources: list[str] = []
            failed_parts: set[int] = set()
            prefix_text: list[str] = []
            prefix_sources: list[str] = []
            after_image = False
            for item in image_events:
                if (
                    natural
                    and item.payload.get("phase") == "commentary"
                    and "generated_image" not in item.payload
                ):
                    continue
                if "generated_image" in item.payload:
                    after_image = True
                    try:
                        if im_type != "qq":
                            raise ValueError("image_channel_unsupported")
                        path, name = await asyncio.to_thread(
                            self._bridge.generated_image_path, session_id, item.uuid
                        )
                        parts.append(replace(base, image=OutboundImage(path, name)))
                    except (OSError, ValueError):
                        failed_parts.add(len(parts))
                        parts.append(
                            replace(
                                base,
                                text="这张图片未能保存或无法在当前渠道发送，请在桌面端原会话查看。",
                            )
                        )
                    sources.append(item.uuid)
                elif after_image and item.payload.get("content"):
                    parts.append(
                        replace(
                            base,
                            text=str(item.payload["content"])
                            + _source_suffix(item.payload.get("content_parts", [])),
                            text_format="markdown",
                        )
                    )
                    sources.append(item.uuid)
                elif item.payload.get("content"):
                    prefix_sources.append(item.uuid)
                    prefix_text.append(
                        str(item.payload["content"])
                        + _source_suffix(item.payload.get("content_parts", []))
                    )

            def receipt_record(index: int, receipt: OutboundSendResult) -> None:
                logger.info(
                    "IM image reply receipt run_id=%s part=%d outcome=%s error_kind=%s",
                    run_id,
                    index,
                    receipt.outcome,
                    receipt.error_kind,
                )
                source = (
                    sources[index]
                    if index >= 0
                    else (prefix_sources[0] if prefix_sources else None)
                )
                self._bridge.record_image_delivery(
                    session_id,
                    run_id=run_id,
                    source=source,
                    anchor_message_id=image_events[0].uuid,
                    part_index=index,
                    outcome=receipt.outcome,
                    error_kind=receipt.error_kind,
                )
                if source and receipt.provider_message_id:
                    self._register_outbound_alias(
                        provider_or_send,
                        im_type=im_type,
                        event=event,
                        session_id=session_id,
                        event_uuid=source,
                        provider_message_id=receipt.provider_message_id,
                    )

            prefix = replace(base, text=reply_prefix + "".join(prefix_text))
            planned_images = False
            has_static_prefix = bool(prefix.text and stream_session is None)

            async def plan_images(prefix_receipt: OutboundSendResult | None = None) -> None:
                nonlocal planned_images
                if not resumable or delivery is None or failed_parts or planned_images:
                    return
                if prefix_receipt is not None and prefix_receipt.outcome != "delivered":
                    return
                image_plan = [
                    ReplyPart(
                        part.text,
                        part.text_format,
                        sources[i],
                        image=part.image is not None,
                        image_index=i,
                    )
                    for i, part in enumerate(parts)
                ]
                if has_static_prefix:
                    image_plan.insert(
                        0,
                        ReplyPart(
                            prefix.text,
                            prefix.text_format,
                            prefix_sources[0] if prefix_sources else sources[0],
                            sources=tuple(prefix_sources),
                            image_index=-1,
                        ),
                    )
                await delivery.prepare(image_plan)
                planned_images = True

            async def send_image_part(
                idx: int, content: OutboundContent
            ) -> OutboundSendResult | None:
                return await send_fn(
                    content, index=(idx + int(has_static_prefix)) if planned_images else None
                )

            if not prefix.text or has_static_prefix:
                await plan_images()
            await deliver_images(
                prefix,
                parts,
                stream_session,
                send_fn,
                should_stop=lambda: stop_delivery.is_set() or not body_allowed() or not current(),
                on_receipt=receipt_record,
                failed_parts=frozenset(failed_parts),
                send_part=send_image_part,
                after_prefix=plan_images,
            )
            return

        # 跑通了但 agent 一字未输出(罕见):也回 fallback,避免发空消息给 IM
        if not agent_text:
            logger.warning(
                "IM inbound router empty agent output im_type=%s session_id=%s message_id=%s",
                im_type,
                session_id,
                event.message_id,
            )
            if segment is not None and segment.interrupted:
                return
            text = reply_prefix + FALLBACK_TEXT
            text_format = "plain_text"
            include_menu = False

        logger.info(
            "IM inbound router reply im_type=%s session_id=%s message_id=%s "
            "reply_len=%d text_format=%s",
            im_type,
            session_id,
            event.message_id,
            _text_len(text),
            text_format,
        )

        if tracked and isinstance(stream_session, TrackedStream):
            if stream_session.has_started and not stream_session.is_failed:
                await stream_session.finish(text)
            state = stream_session.delivery_state()
            result = await recover_reply(
                state,
                OutboundContent(
                    chat_id=event.chat_id,
                    chat_scope=event.chat_scope,
                    reply_to_message_id=event.message_id,
                    text=text,
                    text_format=text_format,
                ),
                send_fn,
            )
            if assistant_event is not None:
                for message_id in result.message_ids:
                    self._register_outbound_alias(
                        provider_or_send,
                        im_type=im_type,
                        event=event,
                        session_id=session_id,
                        event_uuid=assistant_event.uuid,
                        event_uuids=assistant_sources,
                        provider_message_id=message_id,
                    )
            logger.info(
                "IM reply delivery stream_trace=%s run_id=%s outcome=%s "
                "accepted_chars=%d total_chars=%d terminal_accepted=%s "
                "recovery_attempted=%s duplicate_risk=%s error_kind=%s",
                stream_trace,
                run_id or "",
                result.outcome,
                result.accepted_chars,
                len(text),
                result.terminal_accepted,
                result.recovery_attempted,
                result.duplicate_risk,
                result.error_kind,
            )
            log_run_latency(
                logger,
                run_latency,
                "im_turn_done",
                outcome=result.outcome,
                delivery="recovered" if result.recovery_attempted else "native_stream",
                response_chars=len(text),
            )
            if (
                result.outcome != "delivered"
                and (state.failure is None or state.failure.recoverable)
                and result.error_kind not in {"http_rejected", "platform_rejected"}
            ):
                receipt = await send_observed(
                    send_fn,
                    OutboundContent(
                        chat_id=event.chat_id,
                        chat_scope=event.chat_scope,
                        reply_to_message_id=event.message_id,
                        text="这轮回复未能确认完整发送，请在桌面端原会话查看。",
                    ),
                )
                logger.info(
                    "IM delivery notice stream_trace=%s outcome=%s", stream_trace, receipt.outcome
                )
            elif (
                result.outcome == "delivered"
                and include_menu
                and not result.recovery_attempted
                and not (segment and segment.interrupted)
            ):
                await asyncio.sleep(_STREAM_MENU_DELAY_SECONDS)
                await send_observed(
                    send_fn,
                    OutboundContent(
                        chat_id=event.chat_id,
                        chat_scope=event.chat_scope,
                        reply_to_message_id=event.message_id,
                        text=_STREAM_MENU_TEXT,
                        text_format="markdown",
                        controls=menu_controls(),
                    ),
                )
            return

        if stream_session is not None and stream_session.has_started:
            await stream_session.finish(text)
            if stream_session.is_completed and assistant_event is not None:
                self._register_outbound_alias(
                    provider_or_send,
                    im_type=im_type,
                    event=event,
                    session_id=session_id,
                    event_uuid=assistant_event.uuid,
                    event_uuids=assistant_sources,
                    provider_message_id=getattr(stream_session, "provider_message_id", None),
                )
            logger.info(
                "IM stream final result stream_trace=%s run_id=%s message_id=%s "
                "content_len=%d completed=%s had_failure=%s duplicate_fallback=false",
                stream_trace,
                run_id or "",
                event.message_id,
                _text_len(text),
                stream_session.is_completed,
                stream_session.is_failed,
            )
            log_run_latency(
                logger,
                run_latency,
                "im_turn_done",
                outcome="completed" if stream_session.is_completed else "delivery_failed",
                delivery="native_stream",
                response_chars=_text_len(text),
            )
            if (
                stream_session.is_completed
                and include_menu
                and not (segment and segment.interrupted)
            ):
                logger.info(
                    "IM stream menu scheduled stream_trace=%s run_id=%s message_id=%s delay_ms=%d",
                    stream_trace,
                    run_id or "",
                    event.message_id,
                    round(_STREAM_MENU_DELAY_SECONDS * 1000),
                )
                await asyncio.sleep(_STREAM_MENU_DELAY_SECONDS)
                await send_fn(
                    OutboundContent(
                        chat_id=event.chat_id,
                        chat_scope=event.chat_scope,
                        text=_STREAM_MENU_TEXT,
                        text_format="markdown",
                        reply_to_message_id=event.message_id,
                        controls=menu_controls(),
                    )
                )
            return

        if stream_session is not None and stream_session.is_failed:
            logger.warning(
                "IM stream falling back to static stream_trace=%s run_id=%s message_id=%s "
                "content_len=%d",
                stream_trace,
                run_id or "",
                event.message_id,
                _text_len(text),
            )

        if natural and include_menu:
            # Never rewrite tool progress. Legacy providers commit their final answer last.
            final = next(
                (
                    item
                    for item in reversed(image_events)
                    if item.payload.get("phase") == "final_answer"
                ),
                None,
            )
            if (
                final is None
                and assistant_event is not None
                and assistant_event.payload.get("phase") in (None, "unknown")
            ):
                final = assistant_event
            if (
                final is not None
                and isinstance(final.payload.get("content"), str)
                and final.payload["content"].strip()
            ):
                source = final.payload["content"]
                bubbles = await asyncio.to_thread(
                    natural.prepare, session_id, source, event.content or ""
                )
                citations = _source_suffix(final.payload.get("content_parts", []))

                planned = [
                    ReplyPart(
                        (reply_prefix if i == 0 else "")
                        + bubble.text
                        + (citations if i == len(bubbles) - 1 else ""),
                        text_format,
                        final.uuid,
                        menu=i == len(bubbles) - 1,
                        span=(bubble.start, bubble.end),
                    )
                    for i, bubble in enumerate(bubbles)
                ]
                if resumable and delivery is not None:
                    await delivery.prepare(planned)

                async def send_part(index: int, bubble: Bubble) -> OutboundSendResult | None:
                    part = planned[index]
                    receipt = await send_fn(
                        OutboundContent(
                            chat_id=event.chat_id,
                            chat_scope=event.chat_scope,
                            text=part.text,
                            text_format=part.text_format,
                            reply_to_message_id=event.message_id,
                            controls=menu_controls() if part.menu else None,
                        ),
                        index=index if resumable else None,
                    )
                    if receipt is not None and receipt.outcome == "delivered":
                        self._register_outbound_alias(
                            provider_or_send,
                            im_type=im_type,
                            event=event,
                            session_id=session_id,
                            event_uuid=final.uuid,
                            provider_message_id=receipt.provider_message_id,
                            source_span=(bubble.start, bubble.end),
                        )
                    return receipt

                outcome = await send_bubbles(bubbles, send_part)
                log_run_latency(
                    logger,
                    run_latency,
                    "im_turn_done",
                    outcome=outcome.outcome,
                    delivery="natural",
                )
                return
            if segment is not None and segment.interrupted:
                return
            text = reply_prefix + FALLBACK_TEXT
            include_menu = False

        prepare_body = resumable and assistant_event is not None and include_menu
        if prepare_body and delivery is not None and assistant_event is not None:
            await delivery.prepare(
                [
                    ReplyPart(
                        text,
                        text_format,
                        assistant_event.uuid,
                        menu=include_menu,
                        sources=assistant_sources,
                    )
                ]
            )
        send_result = await send_fn(
            OutboundContent(
                chat_id=event.chat_id,
                chat_scope=event.chat_scope,
                text=text,
                text_format=text_format,
                reply_to_message_id=event.message_id,
                controls=menu_controls() if include_menu else None,
            ),
            index=0 if prepare_body else None,
        )
        if assistant_event is not None and send_result is not None:
            self._register_outbound_alias(
                provider_or_send,
                im_type=im_type,
                event=event,
                session_id=session_id,
                event_uuid=assistant_event.uuid,
                event_uuids=assistant_sources,
                provider_message_id=send_result.provider_message_id,
            )
        log_run_latency(
            logger,
            run_latency,
            "im_turn_done",
            outcome=send_result.outcome if send_result is not None else "unknown",
            delivery="static",
            response_chars=_text_len(text),
        )

    def _run_turn_sync(
        self,
        boot: PersistentBootstrap,
        attachments: tuple[AttachmentRef, ...] = (),
        references: tuple[QuotedTextReference, ...] = (),
        on_text_delta: Callable[[str], None] | None = None,
        on_compaction_progress: Callable[[StreamProgressUpdate], None] | None = None,
        turn_context: str | None = None,
        surface: InteractionSurfaceId | None = None,
        interaction_destination_id: str | None = None,
        user_event_id: str | None = None,
        on_output: Callable[[object], None] | None = None,
    ) -> str:
        """跑一轮 :class:`Conversation`,聚合所有 :class:`TextDelta` 到完整文本。

        ``Conversation.stream`` 是同步 generator,会 emit ``TextDelta`` /
        ``ToolCallRequest`` / ``ToolCallResult`` / ``TurnDone``。按需转发增量，并保留完整正文供终态投递。

        ``ToolCallRequest`` / ``ToolCallResult``:agent 主链路自处理(执行工具
        + 把结果喂回 LLM)。IM 不透出工具载荷，但在工具结果后的
        下一段 assistant 文本前保留段落边界。

        Args:
            boot: 已构造好的 :class:`PersistentBootstrap`。

        Returns:
            聚合后的完整文本(可能空字符串,如果 LLM 没输出任何 text)。
        """
        output = _ReplyText(on_text_delta, on_compaction_progress, on_output)

        with self._bridge.session_turn(boot.thread_id):
            conv = self._bridge.bind_persistent(boot)
            try:
                for ev in conv.stream(
                    boot.new_user_input,
                    attachments=list(attachments),
                    references=list(references),
                    user_event_id=user_event_id,
                    channel="text",
                    turn_context=turn_context,
                    surface=surface,
                    interaction_destination_id=interaction_destination_id,
                ):
                    output.consume(ev)
                    # TurnDone:不 break,让 generator 自然 return — 跟 ag_ui/openai encoder 同款约定。
                    # 早 break 会触发 generator close 抛 GeneratorExit,而 Conversation.stream 的
                    # finally 把它误判为业务中断,落一份 partial=True 的 assistant_event;下一轮组装
                    # prompt 时 history 里同条 assistant 文本出现两次 → LLM 自洽地真把回复说两遍。
                    # ToolCallRequest / ToolCallResult:agent 主链路自处理,IM 不感知
            except BaseException as exc:
                self._persist_run_error(conv, exc)
                raise
        return output.text

    def _register_user_alias(
        self,
        provider_or_send: IMOutboundProvider | SendCallback,
        *,
        im_type: str,
        event: InboundEvent,
        session_id: str,
        user_event_id: str,
        source_message_ids: tuple[str, ...] = (),
    ) -> None:
        aliases = self._reference_aliases
        bind_id = str(getattr(provider_or_send, "bind_id", "") or "")
        if aliases is None or not bind_id:
            return
        try:
            persisted = self._bridge.persistent_event(session_id, user_event_id)
            if persisted is None or persisted.type not in {"user_message", "user_input_received"}:
                return
            aliases.put(
                im_type=im_type,
                provider_bind_id=bind_id,
                chat_scope=event.chat_scope,
                chat_id=event.chat_id,
                message_aliases=[*source_message_ids, *qq_current_message_aliases(event)],
                session_id=session_id,
                event_uuid=user_event_id,
                source_role="user",
            )
        except Exception:
            logger.warning("IM inbound alias registration failed")

    def _register_outbound_alias(
        self,
        provider_or_send: IMOutboundProvider | SendCallback,
        *,
        im_type: str,
        event: InboundEvent,
        session_id: str,
        event_uuid: str,
        provider_message_id: str | None,
        event_uuids: tuple[str, ...] = (),
        source_span: tuple[int, int] | None = None,
    ) -> None:
        aliases = self._reference_aliases
        bind_id = str(getattr(provider_or_send, "bind_id", "") or "")
        if aliases is None or not bind_id or not provider_message_id:
            return
        try:
            aliases.put(
                im_type=im_type,
                provider_bind_id=bind_id,
                chat_scope=event.chat_scope,
                chat_id=event.chat_id,
                message_aliases=[provider_message_id],
                session_id=session_id,
                event_uuid=event_uuid,
                source_role="assistant",
                event_uuids=event_uuids,
                source_span=source_span,
            )
        except Exception:
            logger.warning("IM outbound alias registration failed")

    @staticmethod
    def _open_stream(
        provider_or_send: IMOutboundProvider | SendCallback,
        event: InboundEvent,
        *,
        stream_trace: str,
        run_id: str | None,
        session_id: str,
        latency_started_ms: int,
    ) -> IMStreamSession | None:
        if not isinstance(provider_or_send, IMTextStreamingProvider):
            return None
        return provider_or_send.open_text_stream(
            OutboundStreamContext(
                chat_id=event.chat_id,
                chat_scope=event.chat_scope,
                reply_to_message_id=event.message_id,
                text_format="markdown",
                stream_trace=stream_trace,
                run_id=run_id,
                session_id=session_id,
                latency_started_ms=latency_started_ms,
            )
        )

    @staticmethod
    def _persist_run_error(
        conv: Conversation,
        exc: BaseException,
    ) -> None:
        """把 IM 终态失败写入共享 session，让桌面端刷新后看到同一结果。"""
        err = map_exception(exc)
        try:
            conv.append_run_error_event(
                code=err.code,
                message=err.message,
                recoverable=err.recoverable,
                source="im",
                run_id=None,
                sanitize_failed_model_call=err.sanitize_failed_model_call,
                reason=err.reason,
                recovery_action=err.recovery_action,
            )
        except Exception:
            logger.warning("IM run_error 持久化失败", exc_info=True)


def _source_suffix(parts: list[dict[str, Any]]) -> str:
    sources: list[str] = []
    for part in parts:
        for source in part.get("annotations", []):
            url = source.get("url", "")
            label = source.get("title") or source.get("filename") or "外部文件引用"
            sources.append(
                f"{label}: {url}"
                if isinstance(url, str) and url.startswith(("https://", "http://"))
                else f"{label}（当前无法打开）"
            )
    return "\n\n来源：\n" + "\n".join(dict.fromkeys(sources)) if sources else ""


class _ReplyText:
    def __init__(
        self,
        on_text: Callable[[str], None] | None,
        on_progress: Callable[[StreamProgressUpdate], None] | None,
        on_output: Callable[[object], None] | None,
    ) -> None:
        self.parts: list[str] = []
        self._on_text = on_text
        self._on_progress = on_progress
        self._on_output = on_output
        self._after_tool = False

    @property
    def text(self) -> str:
        return "".join(self.parts)

    def _append(self, text: str) -> None:
        if text:
            self.parts.append(text)
            if self._on_text is not None:
                self._on_text(text)

    def consume(self, event: object) -> None:
        if self._on_output is not None:
            self._on_output(event)
        if isinstance(event, ContextCompactionStatus):
            if self._on_progress is not None:
                self._on_progress(StreamProgressUpdate(phase=event.phase))
        elif isinstance(event, ToolCallResult):
            self._after_tool = bool(self.parts)
        elif isinstance(event, AssistantMessageMetadata):
            self._append(_source_suffix(event.content_parts))
        elif isinstance(event, TextDelta) and event.text:
            if self._after_tool:
                self._append(_missing_tool_boundary(self.parts, event.text))
                self._after_tool = False
            self._append(event.text)


async def _consume_reply_segment(
    segment: ReplySegment,
    on_text: Callable[[str], None],
    on_progress: Callable[[StreamProgressUpdate], None] | None,
    on_output: Callable[[object], None],
    send_command_reply: Callable[[CommandProgressReply], Awaitable[None]],
) -> str:
    output = _ReplyText(on_text, on_progress, on_output)
    progress_ids: set[str] = set()
    while (event := await segment.events.get()) is not None:
        if isinstance(event, CommandProgressReply):
            # Already committed. Never add this to the stream, final rewrite or image prefix.
            if event.message_id and event.message_id not in progress_ids and event.text.strip():
                progress_ids.add(event.message_id)
                await send_command_reply(event)
            continue
        item_id = getattr(event, "message_id", None)
        if isinstance(item_id, str) and item_id:
            segment.text_item_ids[item_id] = None
        output.consume(event)
    if segment.failure is not None:
        raise segment.failure
    return output.text


def _text_len(value: object) -> int:
    return len(value) if isinstance(value, str) else 0


def _attachment_count(event: InboundEvent) -> int:
    attachments = getattr(event, "attachments", None)
    return len(attachments) if isinstance(attachments, list) else 0


def _origin_destination_id(
    provider_or_send: IMOutboundProvider | SendCallback,
    *,
    im_type: str,
    event: InboundEvent,
    session_id: str,
) -> str | None:
    bind_id = getattr(provider_or_send, "bind_id", None)
    provider_type = getattr(provider_or_send, "type", None)
    if not isinstance(bind_id, str) or not bind_id:
        return None
    if provider_type != im_type:
        return None
    return "|".join((im_type, bind_id, event.chat_scope, event.chat_id, session_id))


def _send_callback(provider_or_send: IMOutboundProvider | SendCallback) -> SendCallback:
    if isinstance(provider_or_send, IMOutboundProvider):
        return provider_or_send.send
    if callable(provider_or_send):
        return provider_or_send
    raise TypeError("IM provider must expose send()")


async def _finish_relay(
    queue: asyncio.Queue[object] | None,
    task: asyncio.Task[None] | None,
    relay: StreamRelay | None,
) -> str:
    if queue is None or task is None or relay is None:
        return ""
    # Worker callbacks are scheduled on this loop before the to_thread future
    # completes. Yield once so they enter the queue before the terminal marker.
    await asyncio.sleep(0)
    await queue.put(_STREAM_END)
    await task
    await relay.flush()
    return relay.full_text
