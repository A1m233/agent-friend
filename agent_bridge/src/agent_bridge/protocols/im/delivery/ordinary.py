"""Dispatch ordinary messages against a frozen target, separate from execution."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING

from ..content import OutboundContent, OutboundImage
from ..control import menu_controls
from ..dispatch_guard import dispatch_guard
from ..provider import IMProvider, OutboundSendResult
from ..reference_aliases import IMReferenceAliasIndex
from ..reply_segments import platform_message_keys
from ..state import IMSessionBinding
from ..streaming import IMStreamSession
from .models import StreamDeliveryState, TrackedStream
from .recovery import Send, send_observed
from .reply_store import ReplyPart, ReplyRoute, ReplyStore

if TYPE_CHECKING:
    from ....session_bridge import SessionBridge

logger = logging.getLogger(__name__)


class ReplyDelivery:
    """One segment. Never retry the external call to repair a receipt."""

    def __init__(self, store: ReplyStore, route: ReplyRoute, current: Callable[[], bool]):
        self.store = store
        self.route = route
        self.current = current
        self.key = route.key
        self._next = 0

    async def prepare(self, parts: list[ReplyPart]) -> None:
        await asyncio.to_thread(self.store.prepare, self.key, parts)

    async def settle(self, slot: str, result: OutboundSendResult, chars: int) -> None:
        for attempt in range(3):
            try:
                await asyncio.to_thread(self.store.settle, self.key, slot, result, chars)
                return
            except (OSError, sqlite3.Error):
                if attempt < 2:
                    await asyncio.sleep(0.05)
        # The claim is already durable. Preserve the result for live callers.
        logger.warning("IM reply receipt unconfirmed key=%s slot=%s", self.key, slot)

    async def send(
        self,
        send: Send,
        content: OutboundContent,
        *,
        index: int | None = None,
        allowed: Callable[[], bool] | None = None,
        progress_id: str | None = None,
    ) -> OutboundSendResult:
        if progress_id is not None:
            # Progress has its own committed source and is never a resumable body part.
            if index is not None or not progress_id:
                raise ValueError("invalid progress delivery")
            slot = f"progress:{progress_id}"
        else:
            self._next += 1
            slot = f"body:{index}" if index is not None else f"single:{self._next}"
        if not await asyncio.to_thread(
            self.store.claim, self.key, slot, prepared=index is not None
        ):
            return OutboundSendResult("failed", error_kind="delivery_not_claimed")

        def eligible() -> bool:
            return self.current() and (allowed is None or allowed())

        with dispatch_guard(eligible):
            result = (
                await send_observed(send, content)
                if eligible()
                else OutboundSendResult("failed", error_kind="target_invalidated")
            )
        await self.settle(slot, result, len(content.text) if result.outcome == "delivered" else 0)
        return result


class ObservedStream:
    """Record each QQ operation, never attempt to restart an old stream."""

    def __init__(
        self, stream: IMStreamSession, delivery: ReplyDelivery, stopped: Callable[[], bool]
    ) -> None:
        self._stream = stream
        self._delivery = delivery
        self._stopped = stopped
        self._seq = 0

    @property
    def has_started(self) -> bool:
        return self._stream.has_started

    @property
    def is_completed(self) -> bool:
        return self._stream.is_completed

    @property
    def is_failed(self) -> bool:
        return self._stream.is_failed

    def delivery_state(self) -> StreamDeliveryState:
        assert isinstance(self._stream, TrackedStream)
        return self._stream.delivery_state()

    async def _dispatch(self, operation: str, send: Callable[[], Awaitable[None]]) -> None:
        self._seq += 1
        slot = f"stream:{self._seq}:{operation}"
        delivery = self._delivery
        if not await asyncio.to_thread(delivery.store.claim, delivery.key, slot):
            return

        def allowed() -> bool:
            return delivery.current() and (operation == "abort" or not self._stopped())

        with dispatch_guard(allowed):
            if not allowed():
                await delivery.settle(slot, OutboundSendResult("failed", error_kind="stopped"), 0)
                return
            await send()
        state = self.delivery_state()
        result = (
            OutboundSendResult(state.failure.outcome, error_kind=state.failure.kind)
            if state.failure
            else OutboundSendResult("delivered", state.message_id)
        )
        await delivery.settle(slot, result, len(state.accepted_text))

    async def update(self, full_text: str) -> None:
        await self._dispatch("update", lambda: self._stream.update(full_text))

    async def finish(self, full_text: str) -> None:
        await self._dispatch("finish", lambda: self._stream.finish(full_text))

    async def abort(self, full_text: str, reason: str) -> None:
        await self._dispatch("abort", lambda: self._stream.abort(full_text, reason))


class ReplyRecovery:
    """Resume frozen parts from completed segments only. No model calls or stream replay."""

    def __init__(
        self, store: ReplyStore, bridge: SessionBridge, aliases: IMReferenceAliasIndex | None
    ) -> None:
        self.store = store
        self._bridge = bridge
        self._aliases = aliases
        self.active: set[str] = set()

    async def resume(
        self, provider: IMProvider, binding_current: Callable[[IMSessionBinding], bool]
    ) -> None:
        keys = await asyncio.to_thread(self.store.pending, provider.type, provider.bind_id)
        for key in keys:
            if key in self.active or provider.status() != "active":
                continue
            self.active.add(key)
            try:
                pending = await asyncio.to_thread(self.store.resume, key)
                if pending is None:
                    continue
                binding = pending.route.binding
                delivery = ReplyDelivery(
                    self.store, pending.route, partial(binding_current, binding)
                )
                for n, part in pending.parts:
                    if provider.status() != "active":
                        return
                    if not delivery.current():
                        await asyncio.to_thread(self.store.discard, key, "binding_changed")
                        break
                    content = await asyncio.to_thread(self._content, pending.route, part)
                    if content is None:
                        await asyncio.to_thread(self.store.discard, key, "source_missing")
                        break
                    receipt = await delivery.send(provider.send, content, index=n)
                    await asyncio.to_thread(self._project, pending.route, part, receipt)
                    if receipt.outcome != "delivered":
                        break
            except Exception:
                logger.warning("IM reply recovery deferred key=%s", key, exc_info=True)
            finally:
                self.active.discard(key)

    def _content(self, route: ReplyRoute, part: ReplyPart) -> OutboundContent | None:
        sid = route.binding.session_id
        chat = route.binding.key
        origin = self._bridge.persistent_event(sid, route.user_id)
        if origin is None or origin.type != "user_input_received" or not part.source:
            return None
        expected = platform_message_keys(route.binding, (route.reply_to,))
        actual = origin.meta.get("input_source", {}).get("platform_message_keys", [])
        if not expected or not actual or actual[-1] != expected[0]:
            return None
        for uid in part.sources or (part.source,):
            event = self._bridge.persistent_event(sid, uid)
            if (
                event is None
                or event.type != "assistant_message"
                or event.meta.get("run_id") != route.run_id
                or event.meta.get("assistant_segment_id") != route.segment_id
                or event.meta.get("reply_to_user_message_id") != route.user_id
            ):
                return None
        image = None
        if part.image:
            image = OutboundImage(*self._bridge.generated_image_path(sid, part.source))
        return OutboundContent(
            chat.chat_id,
            chat.chat_scope,
            part.text,
            reply_to_message_id=route.reply_to,
            text_format=part.text_format,
            controls=menu_controls() if part.menu else None,
            image=image,
        )

    def _project(self, route: ReplyRoute, part: ReplyPart, receipt: OutboundSendResult) -> None:
        binding = route.binding
        if receipt.provider_message_id and self._aliases is not None:
            self._aliases.put(
                im_type=binding.key.im_type,
                provider_bind_id=binding.key.provider_bind_id,
                chat_scope=binding.key.chat_scope,
                chat_id=binding.key.chat_id,
                message_aliases=[receipt.provider_message_id],
                session_id=binding.session_id,
                event_uuid=part.source,
                event_uuids=part.sources,
                source_role="assistant",
                source_span=part.span,
            )
        if part.image_index is not None:
            self._bridge.record_image_delivery(
                binding.session_id,
                run_id=route.run_id,
                source=part.source,
                part_index=part.image_index,
                outcome=receipt.outcome,
                error_kind=receipt.error_kind,
            )
