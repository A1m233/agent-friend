"""Bridge loop owner of a durable intake partition; no polling when idle."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import partial

from agent.session_requests.errors import InputTargetChanged

from .content import OutboundContent
from .coordinator import IMBindingCoordinator
from .delivery.recovery import send_observed
from .dispatch_guard import dispatch_guard
from .event import InboundEvent
from .inbox import RECOVERY_SECONDS, Inbox, Intake, MergeWindow
from .provider import IMProvider
from .state import IMBindingKey, IMSessionBinding, IMStateStore
from .update_guard import IMUpdateGuard

logger = logging.getLogger(__name__)


class IntakeWorker:
    def __init__(
        self,
        inbox: Inbox,
        provider: IMProvider,
        state: IMStateStore,
        coordinator: IMBindingCoordinator,
        current: Callable[[], bool],
        process: Callable[[Intake], Awaitable[str]],
        recover_replies: Callable[[], Awaitable[None]],
        *,
        update_guard: IMUpdateGuard | None = None,
    ) -> None:
        self._inbox = inbox
        self._provider = provider
        self._state = state
        self._coordinator = coordinator
        self._current = current
        self._process = process
        self._recover = recover_replies
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._outbound: asyncio.Task[None] | None = None
        self._stopped = False
        self._unsaved: InboundEvent | None = None
        self._arrival: tuple[float, float] | None = None
        self._selected: tuple[IMSessionBinding | None] | None = None
        self._updates = update_guard or IMUpdateGuard()
        self._deferred_online: bool | None = None

    def accept(self, event: InboundEvent) -> None:
        """Called on the gateway thread. Never wait on the Bridge event loop."""
        if self._stopped or not self._current():
            raise RuntimeError("retired IM connection")
        key = IMBindingKey(
            self._provider.type, self._provider.bind_id, event.chat_scope, event.chat_id
        )
        # The gateway retries the same object before allowing the cursor to move.
        # A storage outage must not refresh its deadline or reselect its target.
        if self._unsaved is not event:
            self._unsaved = event
            self._arrival = self._inbox.arrival()
            self._selected = None
        if self._selected is None:
            self._selected = (self._state.get_binding(key),)
        if self._inbox.append(key, self._selected[0], event, arrival=self._arrival):
            # A source new to this inbox may still be a replay in the session journal.
            self._updates.arrival(human=False)
        self._unsaved = None
        self._selected = None
        with suppress(RuntimeError):  # closing loop: the next owner will drain the journal
            self._loop.call_soon_threadsafe(self._start, False)

    def online(self) -> None:
        with suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._start, True)

    def _start(self, online: bool) -> None:
        if self._stopped or not self._current():
            return
        # Serialize claiming work with reservation, never pause the gateway's journal.
        with self._updates.lock:
            if self._updates.owner is not None:
                self._deferred_online = online or bool(self._deferred_online)
                return
            self._wake.set()
            if self._task is None or self._task.done():
                self._task = asyncio.create_task(self._drain())
            if online and (self._outbound is None or self._outbound.done()):
                self._outbound = asyncio.create_task(self._restore_replies())

    def pending_for_update(self) -> bool:
        return self._unsaved is not None or any(
            task is not None and not task.done() for task in (self._task, self._outbound)
        )

    def resume_after_update(self) -> None:
        with self._updates.lock:
            online, self._deferred_online = self._deferred_online, None
        if online is not None:
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._start, online)

    async def _restore_replies(self) -> None:
        try:
            await self._recover()
        except Exception:
            logger.exception("IM reply recovery unavailable")

    def halt(self) -> tuple[asyncio.Task[None], ...]:
        self._stopped = True
        jobs = tuple(task for task in (self._task, self._outbound) if task and not task.done())
        for job in jobs:
            job.cancel()
        return jobs

    async def _pending_notice(self, item: Intake) -> None:
        """Explain a prolonged outage once. A failed read is not proof of absence."""
        binding = self._state.get_binding(item.key)
        if binding is None or not item.matches(binding) or not item.events[-1].message_id:
            return

        def valid() -> bool:
            return self._current() and not self._stopped and self._state.matches_binding(binding)

        if not valid() or not await asyncio.to_thread(self._inbox.claim_notice, item.id):
            return
        with dispatch_guard(valid):
            if valid():
                await send_observed(
                    self._provider.send,
                    OutboundContent(
                        chat_id=item.key.chat_id,
                        chat_scope=item.key.chat_scope,
                        reply_to_message_id=item.events[-1].message_id,
                        text="这条消息已到达，但暂时无法核对处理状态。请先不要重复发送。",
                    ),
                )

    async def _drain(self) -> None:
        take = partial(self._inbox.take, self._provider.type, self._provider.bind_id)
        backoff = 0.1
        while self._current() and not self._stopped and self._provider.status() == "active":
            self._wake.clear()
            try:
                item = await asyncio.to_thread(take)
                if item is None:
                    if self._wake.is_set():
                        continue
                    return
                if isinstance(item, MergeWindow):
                    held = self._coordinator.reserve_pending_turn(item.key)
                    try:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(self._wake.wait(), item.seconds)
                    finally:
                        self._coordinator.release_pending_turn(held)
                    continue
                async with self._coordinator.turn(item.key):
                    if not self._current() or self._stopped:
                        return
                    try:
                        result = await self._process(item)
                    except InputTargetChanged:
                        result = "binding_changed"
                    except Exception as exc:
                        age = self._inbox.clock() - item.arrived
                        if 0 <= age < RECOVERY_SECONDS:
                            if age >= 15:
                                await self._pending_notice(item)
                            raise
                        # Report uncertainty separately from a definite pre-admission failure.
                        result = "unknown" if item.phase == "checking" else "expired"
                        logger.warning("IM intake %s ended: %s", item.id, type(exc).__name__)
                    await asyncio.to_thread(self._inbox.finish, item.id, result)
                    if result not in {"received", "direct_reply"}:
                        logger.info("IM intake id=%s result=%s", item.id, result)
                backoff = 0.1
            except Exception as exc:
                logger.warning("IM intake temporarily unavailable: %s", type(exc).__name__)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10.0)
