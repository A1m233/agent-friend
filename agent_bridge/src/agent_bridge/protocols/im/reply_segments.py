"""Deliver the visible part of a shared run to the QQ input that owns it."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from .event import InboundEvent
from .media import InboundMedia
from .provider import IMOutboundProvider
from .reference_aliases import IMReferenceAliasIndex
from .state import IMSessionBinding

logger = logging.getLogger(__name__)


def platform_message_keys(
    binding: IMSessionBinding, source_ids: tuple[str, ...]
) -> tuple[str, ...]:
    key = binding.key
    return tuple(
        IMReferenceAliasIndex.opaque_key(
            im_type=key.im_type,
            provider_bind_id=key.provider_bind_id,
            chat_scope=key.chat_scope,
            chat_id=key.chat_id,
            message_alias=item,
        )
        for item in dict.fromkeys(source_ids)
        if item
    )


def user_message_id(platform_key: str) -> str:
    return uuid5(NAMESPACE_URL, f"agent-friend/im-input/{platform_key}").hex


@dataclass
class IMReplyTarget:
    binding: IMSessionBinding
    provider: IMOutboundProvider
    event: InboundEvent
    message_id: str
    source_ids: tuple[str, ...]
    media: tuple[InboundMedia, ...]
    current: Callable[[], bool]
    loop: asyncio.AbstractEventLoop
    run_id: str | None = None
    # Cancellation is published by the runtime thread. It must fence even a
    # previous segment still waiting on its first network receipt.
    stopped: threading.Event = field(default_factory=threading.Event)

    @property
    def destination_id(self) -> str:
        key = self.binding.key
        return "|".join(
            (
                key.im_type,
                key.provider_bind_id,
                key.chat_scope,
                key.chat_id,
                self.binding.session_id,
            )
        )


@dataclass
class ReplySegment:
    run_id: str
    segment_id: str
    target: IMReplyTarget
    events: asyncio.Queue[object | None] = field(default_factory=asyncio.Queue)
    text_item_ids: dict[str, None] = field(default_factory=dict)
    interrupted: bool = False
    failure: Exception | None = None


class IMReplySegments:
    """One read-only listener on a run. Only the event-loop worker sends messages."""

    def __init__(self, deliver: Callable[[ReplySegment], Awaitable[None]]) -> None:
        self._deliver = deliver
        self._lock = threading.RLock()
        self._targets: dict[tuple[str, str], IMReplyTarget] = {}
        self._loops: dict[str, asyncio.AbstractEventLoop] = {}
        self._finishing: set[str] = set()
        # Only the bridge event loop reads the following two maps.
        self._segments: dict[str, ReplySegment] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    async def stop(self) -> None:
        """Retire this bridge's delivery workers when the IM runtime shuts down."""
        with self._lock:
            self._targets.clear()
            self._loops.clear()
            self._finishing.clear()
        self._segments.clear()
        tasks = tuple(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def register(self, target: IMReplyTarget) -> None:
        with self._lock:
            self._targets.setdefault((target.binding.session_id, target.message_id), target)

    def pending_for_update(self) -> bool:
        with self._lock:
            return bool(self._targets or self._loops or self._finishing)

    def update_binding(
        self, session_id: str, message_id: str, destination_id: str
    ) -> IMSessionBinding | None:
        with self._lock:
            target = self._targets.get((session_id, message_id))
            if target is None or target.stopped.is_set() or target.destination_id != destination_id:
                return None
            return target.binding

    def discard(self, target: IMReplyTarget) -> None:
        with self._lock:
            key = (target.binding.session_id, target.message_id)
            if self._targets.get(key) is target:
                del self._targets[key]

    def segment_target(self, session_id: str, event: Any) -> IMReplyTarget | None:
        with self._lock:
            target = self._targets.get((session_id, event.reply_to_user_message_id))
            if (
                target is not None
                and event.surface == "im:qq"
                and event.interaction_destination_id == target.destination_id
            ):
                return target
            return None

    def on_event(self, session_id: str, run_id: str, event: Any) -> None:
        with self._lock:
            message_id = str(getattr(event, "reply_to_user_message_id", "") or "")
            if event.type == "input_received":
                message_id = event.message_id
            target = self._targets.get((session_id, message_id))
            if event.type == "assistant_segment_started":
                target = self.segment_target(session_id, event)
            if event.type == "command_progress_reply" and (
                target is None or target.run_id != run_id
            ):
                return
            if target is not None:
                target.run_id = run_id
                self._loops[run_id] = target.loop
            loop = self._loops.get(run_id)
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(self._consume, run_id, event, target)

    def on_terminal(self, session_id: str, run_id: str, error: Exception | None) -> None:
        with self._lock:
            targets = [
                item
                for item in self._targets.values()
                if item.binding.session_id == session_id and item.run_id == run_id
            ]
            for target in targets:
                if error is not None:
                    target.stopped.set()
                self.discard(target)
            loop = self._loops.pop(run_id, None)
            if loop is not None and not loop.is_closed():
                # The run can be terminal before the event loop even sees its
                # last segment. Keep the update guard until all sends settle.
                self._finishing.add(run_id)
                loop.call_soon_threadsafe(self._finish_terminal, run_id, error)

    def _finish_terminal(self, run_id: str, error: Exception | None) -> None:
        self._finish(run_id, False, error)
        task = self._tasks.get(run_id)
        if task is not None:
            task.add_done_callback(lambda _: self._release_terminal(run_id))
        else:
            self._release_terminal(run_id)

    def _release_terminal(self, run_id: str) -> None:
        with self._lock:
            self._finishing.discard(run_id)

    def _consume(self, run_id: str, event: Any, target: IMReplyTarget | None) -> None:
        current = self._segments.get(run_id)
        if event.type == "assistant_segment_started":
            if current is not None and current.segment_id == event.assistant_segment_id:
                return
            self._finish(run_id, True)
            # Queue first: a transient binding read during the writer's append
            # must not lose the whole segment. The sender checks before dispatch.
            if target is None or event.surface != "im:qq":
                return
            segment = ReplySegment(run_id, event.assistant_segment_id, target)
            self._segments[run_id] = segment
            previous = self._tasks.get(run_id)
            task = asyncio.create_task(self._deliver_ordered(previous, segment))
            self._tasks[run_id] = task
            task.add_done_callback(lambda done: self._finished_task(run_id, done))
        elif current is not None and event.type == "input_received":
            if current.target.message_id != event.message_id:
                self._finish(run_id, True)
        elif (
            current is not None
            and getattr(event, "assistant_segment_id", None) == current.segment_id
        ):
            if event.type == "command_progress_reply" and target is not current.target:
                return
            current.events.put_nowait(event)

    def _finish(self, run_id: str, interrupted: bool, error: Exception | None = None) -> None:
        if segment := self._segments.pop(run_id, None):
            segment.interrupted = interrupted
            segment.failure = error
            segment.events.put_nowait(None)

    async def _deliver_ordered(
        self, previous: asyncio.Task[None] | None, segment: ReplySegment
    ) -> None:
        if previous is not None:
            await asyncio.gather(previous, return_exceptions=True)
        await self._deliver(segment)

    def _finished_task(self, run_id: str, task: asyncio.Task[None]) -> None:
        if self._tasks.get(run_id) is task:
            del self._tasks[run_id]
        if not task.cancelled() and task.exception() is not None:
            logger.error("IM segment delivery failed run_id=%s", run_id, exc_info=task.exception())
