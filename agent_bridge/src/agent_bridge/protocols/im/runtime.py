"""IM Runtime(022 起):进程级 IM 长连管理者。

跟 :class:`agent.runtime.AgentRuntime` 同构:在 :class:`agent_bridge.assembly.build_runtime`
装配,挂到 :attr:`BridgeRuntime.im_runtime`,FastAPI lifespan 启动期调
:meth:`IMRuntime.start`,退出期调 :meth:`IMRuntime.stop`。

职责:

- 启动时从 :class:`CredentialStore` 加载所有已绑定凭据,逐个建 :class:`IMProvider`
  并启动
- 持有 (im_type, bind_id) → IMProvider 的 dict
- onboard 完成后通过 :meth:`register_after_onboard` 即时启动新 provider(不需要重启
  bridge)
- :meth:`unbind` 停止 provider + 删凭据
- :meth:`list_status` 给 ``GET /v1/im/providers`` 返回脱敏的绑定列表

详见 docs/requirements/022-im-channel-and-qq-adapter/design.md §3.4。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import portalocker
from agent.attachments import AttachmentError
from agent.session_requests.errors import InputTargetChanged, SessionRequestError
from portalocker.exceptions import LockException

from ...errors import map_exception
from ...presence import IMPresenceSnapshot
from .adapters.qq import QQAdapter
from .approvals import IMApprovalService
from .coalescing import CoalescingDecision, QQAttachmentTextCoalescer, combine_events
from .content import OutboundContent, OutboundImage, OutboundTextFormat
from .coordinator import IMBindingCoordinator
from .credentials import CredentialStore, ImCredential
from .dedupe import MessageDedupeKey, RecentMessageDeduper
from .dispatch_guard import dispatch_guard
from .event import InboundEvent, InboundInteraction, platform_timestamp
from .inbound_resolver import InboundResolver, InboundResolveResult, NoopInboundResolver
from .inbox import RECOVERY_SECONDS, Inbox, Intake
from .intake import IntakeWorker
from .provider import IMProvider, OutboundSendResult, ProviderStatus
from .reference_aliases import IMReferenceAliasIndex
from .reply_segments import platform_message_keys, user_message_id
from .reply_style import Bubble, IMReplyStyle, send_bubbles
from .state import ControlCapability, IMBindingKey, IMSessionBinding, IMStateStore
from .update_guard import INTERACTION_GRACE_SECONDS, IMUpdateGuard

if TYPE_CHECKING:
    from .control import IMControlService
    from .router import IMRouter

__all__ = [
    "IMDesiredOnlineSnapshot",
    "IMProviderAlreadyRegisteredError",
    "IMRuntime",
    "ProviderInfo",
]

logger = logging.getLogger(__name__)


class IMProviderAlreadyRegisteredError(RuntimeError):
    """Raised when add-only onboarding collides with an existing binding."""


@dataclass(frozen=True)
class ProviderInfo:
    """:meth:`IMRuntime.list_status` 返回的 provider 状态(给 GET /v1/im/providers)。

    Attributes:
        im_type: 平台标识
        bind_id: 原始绑定 id(QQ = user_openid);前端 DELETE /v1/im/providers/...
            需要用 raw id 调用,所以 wire 上暴露 raw,UI 自己脱敏展示。openid 本身
            不算敏感(QQ 内部 id,不是 phone/email)。
        bind_id_masked: 脱敏(头 4 字符 + ... + 尾 4 字符)便利字段,前端可直接渲染。
        status: 当前通道状态。
    """

    im_type: str
    bind_id: str
    bind_id_masked: str
    status: ProviderStatus
    binding_status: Literal["unbound", "bound", "invalid"]
    session_id: str | None
    controls_capability: ControlCapability


@dataclass(frozen=True)
class IMDesiredOnlineSnapshot:
    """用户仍要求持续在线的 IM 绑定快照。

    该状态独立于 provider 的瞬时连接健康；断线重连或启动失败不会把已保存绑定
    误判成“不再需要在线”。
    """

    active: bool
    binding_count: int


class IMRuntime:
    """进程级 IM 长连管理者。

    Args:
        router: :class:`IMRouter` 实例(IM ↔ agent 的转发层)。
        credentials: 凭据存储,启动时 ``list_all()`` 加载所有已绑定凭据。
        resume_base_dir: 透传给 :class:`QQAdapter`(SDK Resume token 落盘根目录)。
    """

    def __init__(
        self,
        router: IMRouter,
        credentials: CredentialStore,
        resume_base_dir: Path,
        inbound_resolver: InboundResolver | None = None,
        deduper: RecentMessageDeduper | None = None,
        lock_base_dir: Path | None = None,
        state_store: IMStateStore | None = None,
        coordinator: IMBindingCoordinator | None = None,
        control_service: IMControlService | None = None,
        session_exists: Callable[[str], bool] | None = None,
        inbound_coalescer: QQAttachmentTextCoalescer | None = None,
        approvals: IMApprovalService | None = None,
        reply_style: IMReplyStyle | None = None,
        reference_aliases: IMReferenceAliasIndex | None = None,
        lookup_input_source: Callable[..., object | None] | None = None,
        inbox_path: Path | None = None,
    ) -> None:
        self._router = router
        self._reply_style = reply_style
        self._reference_aliases = reference_aliases
        self._lookup_input_source = lookup_input_source
        self._inbox_path = inbox_path
        self._inbox: Inbox | None = None
        self._workers: dict[tuple[str, str], IntakeWorker] = {}
        self._updates = IMUpdateGuard()
        self._credentials = credentials
        self._resume_base_dir = resume_base_dir
        self._lock_base_dir = lock_base_dir or resume_base_dir.parent / "im_provider_locks"
        self._inbound_resolver = inbound_resolver or NoopInboundResolver()
        self._deduper = deduper
        self._state = state_store or IMStateStore(resume_base_dir.parent / "im_state.json")
        self._coordinator = coordinator or IMBindingCoordinator()
        self._control_service = control_service
        self._session_exists = session_exists or (lambda _session_id: False)
        self._inbound_coalescer = inbound_coalescer
        self._approvals = approvals
        self._providers: dict[tuple[str, str], IMProvider] = {}
        self._provider_locks: dict[tuple[str, str], Any] = {}
        self._desired_bindings: set[tuple[str, str]] = set()
        self._desired_bindings_lock = threading.RLock()
        # 持有 fire-and-forget stop tasks 引用,防 GC 提前回收(RUF006)
        self._background_stops: set[asyncio.Task[None]] = set()
        self._event_loop: asyncio.AbstractEventLoop | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    @property
    def router(self) -> IMRouter:
        return self._router

    def start(self) -> None:
        """加载所有已绑定凭据 + 启动每个 provider 长连。

        调用前提:必须在 asyncio event loop 内调用(provider 内部用
        :func:`asyncio.get_running_loop`)。
        """
        self._event_loop = asyncio.get_running_loop()
        creds = self._credentials.list_all()
        with self._desired_bindings_lock:
            self._desired_bindings = {(cred.im_type, _provider_bind_id(cred)) for cred in creds}
        logger.info("IMRuntime starting: %d credential(s) loaded", len(creds))
        for cred in creds:
            try:
                self._reconcile_legacy_binding(cred)
                self._spawn_provider(cred)
            except Exception:
                logger.exception(
                    "IMRuntime: failed to spawn provider (im_type=%s, bind_id=%s)",
                    cred.im_type,
                    cred.bind_id,
                )

    async def stop(self, timeout: float = 5.0) -> None:
        """并发停止所有 provider;每个 provider 各自 ``timeout`` 秒兜底。

        幂等:无 provider 时静默 return。
        """
        jobs = [job for worker in self._workers.values() for job in worker.halt()]
        self._workers.clear()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        if self._inbound_coalescer is not None:
            cancelled = await self._inbound_coalescer.cancel_all()
            if cancelled:
                logger.info(
                    "IM inbound pending cancelled reason=runtime_stop message_ids=%s",
                    ",".join(cancelled),
                )

        records = [
            (key, provider, self._provider_locks.get(key))
            for key, provider in self._providers.items()
        ]
        self._providers.clear()
        self._provider_locks.clear()
        if self._lookup_input_source is not None:
            await self._router.stop_delivery()
        if self._approvals is not None:
            for _key, provider, _lock in records:
                self._approvals.deactivate(provider)

        async def _stop_one(p: IMProvider, lock: Any | None) -> None:
            try:
                await asyncio.wait_for(p.stop(), timeout=timeout)
            except TimeoutError:
                logger.warning(
                    "IM provider stop timeout (im_type=%s, bind_id=%s)",
                    p.type,
                    p.bind_id,
                )
            except Exception:
                logger.exception(
                    "IM provider stop failed (im_type=%s, bind_id=%s)",
                    p.type,
                    p.bind_id,
                )
            finally:
                self._release_provider_lock(lock, p.type, p.bind_id)

        if records:
            await asyncio.gather(*(_stop_one(p, lock) for _key, p, lock in records))
        self._event_loop = None

    def is_current(self, binding: IMSessionBinding) -> bool:
        """Recheck the exact owner binding, even after the original reply has finished."""
        key = binding.key
        return (
            key == self._primary_binding_key("qq", key.provider_bind_id)
            and (key.im_type, key.provider_bind_id) in self._providers
            and self._state.matches_binding(binding)
        )

    def update_blocker(self, *, automatic: bool) -> str | None:
        """Read activity, not presence. Idle QQ connections can remain online."""
        try:
            if self._inbox_path is not None:
                with self._desired_bindings_lock:
                    if any(key not in self._workers for key in self._desired_bindings):
                        return "im_unavailable"
            if (
                self._background_stops
                or self._router.pending_for_update()
                or (self._approvals is not None and self._approvals.pending_for_update())
                or (
                    self._inbound_coalescer is not None
                    and self._inbound_coalescer.pending_for_update()
                )
                or (self._inbox is not None and self._inbox.pending_for_update())
            ):
                return "im_busy"
            if automatic:
                now = datetime.now(UTC)
                for binding in self._state.list_bindings():
                    if (
                        binding.key == self._primary_binding_key("qq", binding.key.provider_bind_id)
                        and binding.last_interaction_at is not None
                        and (now - binding.last_interaction_at).total_seconds()
                        < INTERACTION_GRACE_SECONDS
                    ):
                        return "recent_interaction"
            with self._updates.lock:
                if self._update_busy_locked():
                    return "im_busy"
                if automatic and self._updates.recent():
                    return "recent_interaction"
        except Exception:
            # State or inbox read failures cannot be treated as an empty queue.
            return "im_unavailable"
        return None

    def _update_busy_locked(self) -> bool:
        return bool(
            self._updates.invalidated
            or self._updates.in_flight
            or any(worker.pending_for_update() for worker in tuple(self._workers.values()))
        )

    def reserve_update(self, attempt_id: str) -> bool:
        """Pause new claims only. Bridge checks durable state before and after this point."""
        with self._updates.lock:
            if self._updates.owner is not None or self._update_busy_locked():
                return False
            self._updates.owner = attempt_id
            return True

    def release_update(self, attempt_id: str) -> None:
        with self._updates.lock:
            if self._updates.owner != attempt_id:
                return
            self._updates.owner = None
            self._updates.invalidated = False
        for worker in tuple(self._workers.values()):
            worker.resume_after_update()

    def presence_snapshots(self) -> tuple[IMPresenceSnapshot, ...]:
        result: list[IMPresenceSnapshot] = []
        for binding in self._state.list_bindings():
            if not self._state.session_matches(binding):
                continue
            key = binding.key
            provider = self._providers.get((key.im_type, key.provider_bind_id))
            result.append(
                IMPresenceSnapshot(
                    im_type=key.im_type,
                    provider_bind_id=key.provider_bind_id,
                    chat_scope=key.chat_scope,
                    chat_id=key.chat_id,
                    session_id=binding.session_id,
                    online=provider is not None and provider.status() == "active",
                    last_interaction_at=binding.last_interaction_at,
                    binding_updated_at=binding.updated_at,
                    binding_id=binding.binding_id,
                    session_created_at=binding.session_created_at,
                )
            )
        return tuple(result)

    @contextmanager
    def continuation_route(
        self,
        *,
        session_id: str,
        destination_id: str,
        origin_binding: tuple[str, datetime],
        run_id: str,
        cancel: Callable[[], object],
    ) -> Iterator[None]:
        """Reopen approval delivery for a new run only on the original binding."""
        parts = destination_id.split("|", 4)
        if len(parts) != 5 or parts[4] != session_id:
            raise InputTargetChanged()
        key = IMBindingKey(*parts[:4])
        binding = self._state.get_binding(key)
        provider = self._providers.get((key.im_type, key.provider_bind_id))
        loop = self._event_loop
        if (
            binding is None
            or binding.session_id != session_id
            or (binding.binding_id, binding.session_created_at) != origin_binding
            or provider is None
            or provider.status() != "active"
            or loop is None
            or self._approvals is None
        ):
            raise InputTargetChanged()
        with self._approvals.continuation_route(provider, binding, run_id, loop) as active:
            if not active:
                raise InputTargetChanged()
            self._approvals.attach_cancel(session_id, run_id, cancel)
            yield

    def send_proactive(
        self,
        destination_id: str,
        text: str,
        *,
        text_format: OutboundTextFormat = "plain_text",
        timeout: float = 20.0,
        can_send: Callable[[], bool] | None = None,
        image: OutboundImage | None = None,
        prepared_event_uuid: str | None = None,
        expected_binding_id: str | None = None,
        expected_created_at: datetime | None = None,
    ) -> OutboundSendResult:
        parts = destination_id.split("|", 4)
        if len(parts) != 5:
            return OutboundSendResult("failed", error_kind="invalid_destination")
        im_type, provider_bind_id, chat_scope, chat_id, session_id = parts
        provider = self._providers.get((im_type, provider_bind_id))
        if provider is None or provider.status() != "active":
            return OutboundSendResult("failed", error_kind="provider_unavailable")
        binding = self._state.get_binding(
            IMBindingKey(im_type, provider_bind_id, chat_scope, chat_id)
        )
        if (
            binding is None
            or binding.session_id != session_id
            or (expected_binding_id is not None and binding.binding_id != expected_binding_id)
            or (
                expected_created_at is not None
                and binding.session_created_at != expected_created_at
            )
            or (
                binding.session_created_at is not None
                and (not expected_binding_id or expected_created_at is None)
            )
            or not self._state.matches_binding(binding)
        ):
            return OutboundSendResult("failed", error_kind="binding_changed")
        loop = self._event_loop
        if loop is None or loop.is_closed():
            return OutboundSendResult("failed", error_kind="runtime_stopped")

        bubbles = [Bubble(text, 0, len(text))]
        if (
            prepared_event_uuid
            and image is None
            and self._reply_style
            and self._reply_style.enabled()
        ):
            bubbles = self._reply_style.prepare(session_id, text, proactive=True)

        def eligible() -> bool:
            return (
                self._providers.get((im_type, provider_bind_id)) is provider
                and provider.status() == "active"
                and self._state.matches_binding(binding)
            )

        async def dispatch_part(_index: int, bubble: Bubble) -> OutboundSendResult | None:
            # Recheck on the sending loop, after any queued work or binding change.
            if can_send is not None and not await asyncio.to_thread(can_send):
                return OutboundSendResult("failed", error_kind="contact_paused")
            if not self._state.matches_binding(binding):
                return OutboundSendResult("failed", error_kind="binding_changed")
            if (
                self._providers.get((im_type, provider_bind_id)) is not provider
                or provider.status() != "active"
            ):
                return OutboundSendResult("failed", error_kind="provider_unavailable")
            with dispatch_guard(eligible, storage_check=can_send):
                receipt = await provider.send(
                    OutboundContent(
                        chat_id=chat_id,
                        chat_scope=chat_scope,
                        text=bubble.text,
                        reply_to_message_id=None,
                        text_format=text_format,
                        image=image,
                    )
                )

            if (
                prepared_event_uuid
                and self._reference_aliases
                and receipt
                and receipt.outcome == "delivered"
                and receipt.provider_message_id
            ):
                try:
                    await asyncio.to_thread(
                        self._reference_aliases.put,
                        im_type=im_type,
                        provider_bind_id=provider_bind_id,
                        chat_scope=chat_scope,
                        chat_id=chat_id,
                        message_aliases=[receipt.provider_message_id],
                        session_id=session_id,
                        event_uuid=prepared_event_uuid,
                        source_role="assistant",
                        source_span=(bubble.start, bubble.end),
                    )
                except Exception:
                    logger.warning("IM proactive alias registration failed")
            return receipt

        async def send() -> OutboundSendResult | None:
            with self._updates.activity():
                return await send_bubbles(bubbles, dispatch_part)

        future = asyncio.run_coroutine_threadsafe(send(), loop)
        try:
            result = future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            return OutboundSendResult("unknown", error_kind="send_timeout")
        except Exception:
            logger.exception("IM proactive send failed (im_type=%s)", im_type)
            return OutboundSendResult("unknown", error_kind="send_exception")
        return result or OutboundSendResult("unknown", error_kind="provider_no_receipt")

    # ------------------------------------------------------------------
    # External API(给 routes / onboard 用)
    # ------------------------------------------------------------------

    def register_after_onboard(
        self,
        cred: ImCredential,
        *,
        replace_existing: bool = True,
    ) -> None:
        """onboard 完成后:落盘凭据 + 立即建 provider 启动。

        默认沿用历史行为:如果同 ``(im_type, bind_id)`` 的 provider 已存在,
        **覆盖**旧连接。``replace_existing=False`` 用于安全追加账号:冲突时会在
        凭据落盘和 provider stop 之前抛错,确保原连接完全不受影响。
        """
        key = (cred.im_type, _provider_bind_id(cred))
        if not replace_existing and self._binding_exists(key):
            raise IMProviderAlreadyRegisteredError(
                "IM binding already exists; add-only onboarding refused to replace it: "
                f"im_type={cred.im_type}, bind_id={_mask(key[1])}"
            )

        self._credentials.save(cred)
        with self._desired_bindings_lock:
            self._desired_bindings.add(key)
        old = self._providers.pop(key, None)
        if old is not None:
            self._cancel_provider_pending(old, reason="provider_replaced")
            # 旧 provider 异步 stop;不 block onboard 调用方
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._stop_one_silent(old))
            self._background_stops.add(task)
            task.add_done_callback(self._background_stops.discard)
        self._spawn_provider(cred)

    def _binding_exists(self, key: tuple[str, str]) -> bool:
        """Check runtime and persisted desired state before an add-only write."""
        if key in self._providers:
            return True
        with self._desired_bindings_lock:
            if key in self._desired_bindings:
                return True
        return any(
            (cred.im_type, _provider_bind_id(cred)) == key for cred in self._credentials.list_all()
        )

    async def unbind(self, im_type: str, bind_id: str) -> bool:
        """解绑:stop provider + 删凭据。

        Returns:
            ``True`` 表示找到并解绑;``False`` 表示原本就未绑定(幂等)。
        """
        key = (im_type, bind_id)
        previous = self._state.snapshot()
        self._state.delete_provider(im_type, bind_id)
        try:
            self._credentials.delete(im_type, bind_id)
        except OSError:
            if self._state.snapshot() != previous:
                self._state.replace(previous)
            raise
        provider = self._providers.pop(key, None)
        lock = self._provider_locks.pop(key, None)
        if provider is not None:
            self._cancel_provider_pending(provider, reason="provider_unbound")
            try:
                await self._stop_one_silent(provider)
                if self._inbox is not None:
                    try:
                        await asyncio.to_thread(self._inbox.retire, im_type, bind_id)
                    except Exception:
                        # The route is already gone. Its old token is invalid even
                        # when cleanup has to wait for a subsequent restart.
                        logger.warning("IM unbound intake cleanup deferred", exc_info=True)
            finally:
                self._release_provider_lock(lock, provider.type, provider.bind_id)
        with self._desired_bindings_lock:
            self._desired_bindings.discard(key)
        return provider is not None

    def list_status(self) -> list[ProviderInfo]:
        """provider 列表,给 ``GET /v1/im/providers`` 序列化。

        wire 暴露 raw ``bind_id``(给前端 unbind 用)+ ``bind_id_masked``(展示用)。
        """
        result: list[ProviderInfo] = []
        for provider in self._providers.values():
            key = self._primary_binding_key(provider.type, provider.bind_id)
            binding = self._state.get_binding(key)
            binding_status: Literal["unbound", "bound", "invalid"] = "unbound"
            session_id: str | None = None
            if binding is not None:
                session_id = binding.session_id
                binding_status = (
                    "bound"
                    if self._session_exists(session_id) and self._state.matches_binding(binding)
                    else "invalid"
                )
            result.append(
                ProviderInfo(
                    im_type=provider.type,
                    bind_id=provider.bind_id,
                    bind_id_masked=_mask(provider.bind_id),
                    status=provider.status(),
                    binding_status=binding_status,
                    session_id=session_id,
                    controls_capability=provider.controls_capability(),
                )
            )
        return result

    async def bind_session(self, im_type: str, bind_id: str, session_id: str) -> ProviderInfo:
        """Bind the provider's primary chat to an existing Agent session."""
        provider = self._providers.get((im_type, bind_id))
        if provider is None:
            raise KeyError((im_type, bind_id))
        if not self._session_exists(session_id):
            from agent import SessionNotFoundError

            raise SessionNotFoundError(session_id)
        key = self._primary_binding_key(im_type, bind_id)
        async with self._coordinator.try_mutation(key):
            self._state.set_binding(key, session_id)
        return next(
            info
            for info in self.list_status()
            if info.im_type == im_type and info.bind_id == bind_id
        )

    def desired_online_snapshot(self) -> IMDesiredOnlineSnapshot:
        """返回期望持续在线的绑定数，而非当前成功连接的 provider 数。"""
        with self._desired_bindings_lock:
            count = len(self._desired_bindings)
        return IMDesiredOnlineSnapshot(active=count > 0, binding_count=count)

    def migration_snapshot_credentials(self) -> list[ImCredential]:
        """返回可跨设备重新加密的凭据对象，仅供 owner-only 迁移控制面。"""
        return self._credentials.migration_snapshot()

    def migration_snapshot_state(self) -> dict[str, Any]:
        """Return non-secret IM routing/capability state for device migration."""
        return self._state.snapshot()

    async def migration_replace_credentials(
        self,
        credentials: list[ImCredential],
        state: dict[str, Any] | None = None,
    ) -> None:
        """替换凭据并保持原启停状态。迁移管理实例不得启动长连接。"""
        was_running = self._event_loop is not None
        await self.stop()
        rollback_state = None
        try:
            if state is not None:
                previous = self._state.snapshot()
                self._state.replace(state)
                rollback_state = previous
            self._credentials.replace_all(credentials)
        except Exception:
            if rollback_state is not None:
                self._state.replace(rollback_state)
            if was_running:
                self.start()
            raise
        if was_running:
            self.start()

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    def _spawn_provider(self, cred: ImCredential) -> None:
        provider = self._build_provider(cred)
        key = (provider.type, provider.bind_id)
        lock = self._provider_locks.get(key)
        if lock is None:
            lock = self._acquire_provider_lock(provider.type, provider.bind_id)
            self._provider_locks[key] = lock
        on_inbound = self._make_inbound_cb(provider)
        on_interaction = self._make_interaction_cb(provider)
        try:
            self._providers[key] = provider
            if isinstance(provider, QQAdapter) and self._inbox_path is not None:
                self._attach_inbox(provider)
            provider.start(on_inbound=on_inbound, on_interaction=on_interaction)
        except Exception:
            if worker := self._workers.pop(key, None):
                worker.halt()
            self._providers.pop(key, None)
            self._provider_locks.pop(key, None)
            self._release_provider_lock(lock, provider.type, provider.bind_id)
            raise
        if self._approvals is not None:
            self._approvals.activate(provider)
        logger.info(
            "IM provider spawned (im_type=%s, bind_id=%s)",
            provider.type,
            _mask(provider.bind_id),
        )

    def _acquire_provider_lock(self, im_type: str, bind_id: str) -> Any:
        self._lock_base_dir.mkdir(parents=True, exist_ok=True)
        path = self._lock_base_dir / f"{im_type}_{_stable_hash(bind_id)}.lock"
        lock = portalocker.Lock(path, "a", timeout=0)
        try:
            lock.acquire()
        except LockException as e:
            raise RuntimeError(
                f"IM provider already active in another process: im_type={im_type}, "
                f"bind_id={_mask(bind_id)}, lock={path}"
            ) from e
        logger.info(
            "IM provider lock acquired (im_type=%s, bind_id=%s, lock=%s)",
            im_type,
            _mask(bind_id),
            path,
        )
        return lock

    @staticmethod
    def _release_provider_lock(lock: Any | None, im_type: str, bind_id: str) -> None:
        if lock is None:
            return
        try:
            lock.release()
        except Exception:
            logger.warning(
                "IM provider lock release failed (im_type=%s, bind_id=%s)",
                im_type,
                _mask(bind_id),
                exc_info=True,
            )

    def _build_provider(self, cred: ImCredential) -> IMProvider:
        """工厂:按 ``cred.im_type`` 实例化对应 adapter。

        未来扩展:加 ``elif cred.im_type == "feishu": return FeishuAdapter(...)``
        即可,IMRuntime / Router / Routes 零改动。
        """
        if cred.im_type == "qq":
            return QQAdapter(
                cred=cred,
                resume_base_dir=self._resume_base_dir,
                state_store=self._state,
                update_guard=self._updates,
            )
        raise ValueError(f"unsupported IM type: {cred.im_type}")

    def _attach_inbox(self, provider: QQAdapter) -> None:
        assert self._inbox_path is not None
        if self._inbox is None:
            self._inbox = Inbox(self._inbox_path)
        key = (provider.type, provider.bind_id)

        def current() -> bool:
            return self._providers.get(key) is provider

        worker = IntakeWorker(
            self._inbox,
            provider,
            self._state,
            self._coordinator,
            current,
            lambda item: self._admit_durable(provider, item),
            lambda: self._router.recover_replies(
                provider, lambda binding: current() and self._state.matches_binding(binding)
            ),
            update_guard=self._updates,
        )
        self._workers[key] = worker
        provider.set_durable_inbound(worker.accept)
        provider.set_online_callback(worker.online)

    async def _admit_durable(self, provider: IMProvider, item: Intake) -> str:
        """The provider worker owns the turn lock. Resolve only uncommitted components."""
        inbox = self._inbox
        lookup = self._lookup_input_source
        assert inbox is not None and lookup is not None
        binding = self._state.get_binding(item.key)
        if not item.matches(binding):
            return "binding_changed"
        if item.phase == "feedback":
            return "feedback_unknown"
        if binding is None:
            if not 0 <= inbox.clock() - item.arrived < RECOVERY_SECONDS:
                return "expired"
            await asyncio.to_thread(inbox.before_feedback, item.id)
            with dispatch_guard(
                lambda: (
                    self._providers.get((provider.type, provider.bind_id)) is provider
                    and self._state.get_binding(item.key) is None
                )
            ):
                await self._handle_bound_inbound(
                    provider, item.events[-1], item.key, expected_binding=None
                )
            return "unbound"
        if not self._state.matches_binding(binding):
            return "target_invalid"

        def current() -> bool:
            return self._providers.get(
                (provider.type, provider.bind_id)
            ) is provider and self._state.matches_binding(binding)

        fresh = []
        for event in item.events:
            keys = platform_message_keys(binding, (event.message_id,))
            if keys:
                confirmed = await asyncio.to_thread(
                    lookup,
                    binding.session_id,
                    keys[0],
                    expected_session_created_at=binding.session_created_at,
                    message_id=user_message_id(keys[0])
                    if (item.phase == "checking" and event is item.events[-1])
                    else None,
                )
                if confirmed is not None:
                    continue
            sent = platform_timestamp(event)
            if not keys or sent is None or sent < binding.updated_at:
                if event.message_id and current():
                    await asyncio.to_thread(inbox.before_feedback, item.id)
                    with dispatch_guard(current):
                        await self._accept_platform_event(provider, event, binding)
                return "unattributed"
            fresh.append(event)
        if not fresh:
            return "received"
        if not current():
            return "binding_changed"
        if not 0 <= inbox.clock() - item.arrived < RECOVERY_SECONDS:
            return "expired"
        with dispatch_guard(current):
            try:
                return await self._handle_bound_inbound(
                    provider,
                    combine_events(fresh),
                    item.key,
                    expected_binding=binding,
                    source_message_ids=tuple(event.message_id for event in fresh),
                    intake=item,
                )
            except InputTargetChanged:
                return "binding_changed"
            except (SessionRequestError, AttachmentError) as exc:
                # A definitive rejection must not starve subsequent inputs or
                # repeatedly download the same unsupported attachment.
                await asyncio.to_thread(inbox.before_feedback, item.id)
                if current():
                    await provider.send(
                        OutboundContent(
                            chat_id=item.key.chat_id,
                            chat_scope=item.key.chat_scope,
                            text=map_exception(exc).message,
                            reply_to_message_id=fresh[-1].message_id,
                        )
                    )
                return "rejected"

    def _make_inbound_cb(self, provider: IMProvider) -> Callable[[InboundEvent], Awaitable[None]]:
        """构造 provider 用的 on_inbound 回调:转发到 router。

        闭包绑定 provider 实例,让 router 通过 ``send_fn=lambda c: provider.send(c)``
        回写到正确的 provider(避免多个 provider 同时绑定时回写到错误的 adapter)。
        """

        async def cb(event: InboundEvent) -> None:
            logger.info(
                "IM inbound received im_type=%s provider_bind=%s chat_scope=%s chat_id=%s "
                "message_id=%s content_len=%d stripped_content_len=%d attachment_count=%d "
                "dedupe_enabled=%s",
                provider.type,
                provider.bind_id,
                event.chat_scope,
                event.chat_id,
                event.message_id,
                _text_len(event.content),
                _text_len((event.content or "").strip()),
                _attachment_count(event),
                self._deduper is not None,
            )
            key = None
            if self._deduper is not None:
                key = self._deduper.key_for(provider.type, event, provider_bind_id=provider.bind_id)
                if self._deduper.seen_or_mark(key):
                    logger.info(
                        "IM inbound duplicate ignored (im_type=%s, chat_scope=%s, "
                        "chat_id=%s, message_id=%s, content_len=%d, attachment_count=%d)",
                        provider.type,
                        event.chat_scope,
                        event.chat_id,
                        event.message_id,
                        _text_len(event.content),
                        _attachment_count(event),
                    )
                    return

            binding_key = IMBindingKey(
                im_type=provider.type,
                provider_bind_id=provider.bind_id,
                chat_scope=event.chat_scope,
                chat_id=event.chat_id,
            )
            try:
                with self._updates.activity():
                    await self._handle_or_coalesce_inbound(provider, event, binding_key)
            except BaseException:
                if self._deduper is not None and key is not None:
                    self._deduper.forget(key)
                raise

        return cb

    async def _handle_or_coalesce_inbound(
        self,
        provider: IMProvider,
        event: InboundEvent,
        binding_key: IMBindingKey,
    ) -> None:
        if self._lookup_input_source is not None:
            # Order disk lookups and admission together; concurrent lookups may
            # otherwise complete in the reverse order of gateway deliveries.
            async with self._coordinator.turn(binding_key):
                await self._route_received(provider, event, binding_key, locked=True)
            return
        await self._route_received(provider, event, binding_key, locked=False)

    async def _route_received(
        self, provider: IMProvider, event: InboundEvent, binding_key: IMBindingKey, *, locked: bool
    ) -> None:
        coalescer = self._inbound_coalescer
        binding = self._state.get_binding(binding_key)
        if (
            self._lookup_input_source is not None
            and binding is not None
            and not await self._accept_platform_event(provider, event, binding)
        ):
            return
        if coalescer is None or binding is None or not self._session_exists(binding.session_id):
            if locked:
                await self._handle_bound_inbound(
                    provider, event, binding_key, expected_binding=binding
                )
                return
            async with self._coordinator.turn(binding_key):
                await self._handle_bound_inbound(
                    provider, event, binding_key, expected_binding=binding
                )
            return

        session_id = binding.session_id
        decision = coalescer.offer(
            provider=provider,
            binding_key=binding_key,
            session_id=session_id,
            binding_version=binding.updated_at.isoformat(),
            event=event,
            on_timeout=lambda key, token: self._handle_coalescing_timeout(
                provider,
                key,
                binding,
                token,
            ),
        )
        apply = (
            self._apply_coalescing_decision if locked else self._apply_coalescing_decision_ordered
        )
        await apply(
            provider,
            binding_key,
            expected_binding=binding,
            decision=decision,
        )

    async def _accept_platform_event(
        self, provider: IMProvider, event: InboundEvent, binding: IMSessionBinding
    ) -> bool:
        """Check the raw platform identity before resolving or downloading attachments."""
        lookup = self._lookup_input_source
        assert lookup is not None
        keys = platform_message_keys(binding, (event.message_id,))
        if keys and await asyncio.to_thread(lookup, binding.session_id, keys[0]) is not None:
            return False
        sent_at = platform_timestamp(event)
        if keys and sent_at is not None and sent_at >= binding.updated_at:
            return True
        # An alias is a hint about where to check a committed receipt. Expiration
        # cannot authorize delivery of an old or unidentifiable message into a new session.
        if keys and self._reference_aliases is not None:
            previous = await asyncio.to_thread(
                self._reference_aliases.resolve,
                im_type=provider.type,
                provider_bind_id=provider.bind_id,
                chat_scope=event.chat_scope,
                chat_id=event.chat_id,
                message_aliases=(event.message_id,),
            )
            if (
                previous is not None
                and previous.session_id != binding.session_id
                and await asyncio.to_thread(lookup, previous.session_id, keys[0]) is not None
            ):
                return False
        logger.warning("IM input not attributable to current binding im_type=%s", provider.type)
        if (
            self._providers.get((provider.type, provider.bind_id)) is provider
            and self._state.matches_binding(binding)
            and event.message_id
        ):
            await provider.send(
                OutboundContent(
                    chat_id=event.chat_id,
                    chat_scope=event.chat_scope,
                    reply_to_message_id=event.message_id,
                    text="无法确认这条消息属于当前绑定的会话。要在当前会话继续，请重新发送。",
                )
            )
        return False

    async def _handle_coalescing_timeout(
        self,
        provider: IMProvider,
        binding_key: IMBindingKey,
        binding: IMSessionBinding,
        token: str,
    ) -> None:
        coalescer = self._inbound_coalescer
        if coalescer is None:
            return
        decision = coalescer.expire(
            provider=provider,
            binding_key=binding_key,
            session_id=binding.session_id,
            binding_version=binding.updated_at.isoformat(),
            token=token,
        )
        await self._apply_coalescing_decision_ordered(
            provider,
            binding_key,
            expected_binding=binding,
            decision=decision,
        )

    async def _apply_coalescing_decision_ordered(
        self,
        provider: IMProvider,
        binding_key: IMBindingKey,
        *,
        expected_binding: IMSessionBinding,
        decision: CoalescingDecision,
    ) -> None:
        """Log short state changes immediately and serialize only ready user turns."""

        if not decision.dispatches:
            await self._apply_coalescing_decision(
                provider,
                binding_key,
                expected_binding=expected_binding,
                decision=decision,
            )
            return
        async with self._coordinator.turn(binding_key):
            await self._apply_coalescing_decision(
                provider,
                binding_key,
                expected_binding=expected_binding,
                decision=decision,
            )

    async def _apply_coalescing_decision(
        self,
        provider: IMProvider,
        binding_key: IMBindingKey,
        *,
        expected_binding: IMSessionBinding,
        decision: CoalescingDecision,
    ) -> None:
        coalescer = self._inbound_coalescer
        if decision.dropped_message_ids:
            logger.info(
                "IM inbound pending cancelled reason=owner_changed im_type=%s "
                "provider_bind=%s chat_id=%s message_ids=%s",
                provider.type,
                provider.bind_id,
                binding_key.chat_id,
                ",".join(decision.dropped_message_ids),
            )
        if decision.held_message_id is not None and coalescer is not None:
            hard_limit_ms = (
                "none"
                if coalescer.max_batch_seconds is None
                else str(round(coalescer.max_batch_seconds * 1000))
            )
            logger.info(
                "IM inbound pending held im_type=%s provider_bind=%s chat_id=%s "
                "message_id=%s reason=%s source_count=%d attachment_count=%d "
                "batch_basis=arrival_silence idle_window_ms=%d hard_limit_ms=%s",
                provider.type,
                provider.bind_id,
                binding_key.chat_id,
                decision.held_message_id,
                decision.held_reason or "unknown",
                len(decision.held_source_message_ids),
                decision.held_attachment_count,
                round(coalescer.window_seconds * 1000),
                hard_limit_ms,
            )
        for dispatch in decision.dispatches:
            if dispatch.reason != "direct":
                logger.info(
                    "IM inbound pending settled im_type=%s provider_bind=%s chat_id=%s "
                    "reason=%s source_message_ids=%s source_count=%d attachment_count=%d "
                    "reply_message_id=%s waited_ms=%d",
                    provider.type,
                    provider.bind_id,
                    binding_key.chat_id,
                    dispatch.reason,
                    ",".join(dispatch.source_message_ids),
                    len(dispatch.source_message_ids),
                    _attachment_count(dispatch.event),
                    dispatch.event.message_id,
                    round((dispatch.waited_seconds or 0.0) * 1000),
                )
            await self._handle_bound_inbound(
                provider,
                dispatch.event,
                binding_key,
                expected_binding=expected_binding,
                source_message_ids=dispatch.source_message_ids,
            )

    async def _handle_bound_inbound(
        self,
        provider: IMProvider,
        event: InboundEvent,
        binding_key: IMBindingKey,
        *,
        expected_binding: IMSessionBinding | None,
        source_message_ids: tuple[str, ...] = (),
        intake: Intake | None = None,
    ) -> str:
        # Replays found in either the gateway inbox or the session never reach here.
        if (
            provider.type == "qq"
            and event.chat_scope == "c2c"
            and event.user_id == event.chat_id == provider.bind_id
        ):
            self._updates.arrival(human=True)
        binding = self._state.get_binding(binding_key)
        if binding is None:
            await provider.send(
                OutboundContent(
                    chat_id=event.chat_id,
                    chat_scope=event.chat_scope,
                    text="还没有选择会话，请先在 agent-friend 的“接入 IM”窗口完成选择。",
                    reply_to_message_id=event.message_id,
                )
            )
            return "unbound"
        if expected_binding is None or not self._state.matches_binding(expected_binding):
            logger.info(
                "IM inbound stale binding ignored im_type=%s provider_bind=%s chat_id=%s "
                "message_id=%s expected_session_id=%s actual_session_id=%s",
                provider.type,
                provider.bind_id,
                event.chat_id,
                event.message_id,
                expected_binding.session_id if expected_binding else None,
                binding.session_id,
            )
            return "binding_changed"
        if not self._session_exists(binding.session_id):
            await provider.send(
                OutboundContent(
                    chat_id=event.chat_id,
                    chat_scope=event.chat_scope,
                    text="当前绑定的会话已经不存在，请在 agent-friend 中重新选择。",
                    reply_to_message_id=event.message_id,
                )
            )
            return "target_missing"

        observed_at = (
            datetime.fromisoformat(event.timestamp.replace("Z", "+00:00"))
            if isinstance(event.timestamp, str)
            else event.timestamp
        )
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=UTC)
        self._state.record_interaction(binding_key, observed_at)

        if intake is not None:
            result = await self._inbound_resolver.resolve(
                provider.type, event, provider_bind_id=provider.bind_id
            )
        else:
            result = await self._resolve_inbound(provider, event)
        resolved_event = result.event or event
        logger.info(
            "IM inbound resolver result im_type=%s action=%s reason=%s "
            "message_id=%s resolved_message_id=%s content_len=%d resolved_content_len=%d "
            "resolved_attachment_count=%d media_count=%d media_fidelities=%s media_reasons=%s",
            provider.type,
            result.action,
            result.reason,
            event.message_id,
            resolved_event.message_id,
            _text_len(event.content),
            _text_len(resolved_event.content),
            _attachment_count(resolved_event),
            len(result.media),
            ",".join(item.fidelity for item in result.media) or "none",
            ",".join(item.reason for item in result.media if item.reason) or "none",
        )
        if result.action == "ignore":
            logger.info(
                "IM inbound ignored (im_type=%s, reason=%s, message_id=%s, content_len=%d)",
                provider.type,
                result.reason,
                event.message_id,
                _text_len(event.content),
            )
            return "ignored"
        if result.action == "reply":
            if result.reply is not None:
                logger.info(
                    "IM inbound direct reply im_type=%s reason=%s message_id=%s reply_len=%d",
                    provider.type,
                    result.reason,
                    event.message_id,
                    _text_len(result.reply.text),
                )
                if intake is not None and self._inbox is not None:
                    await asyncio.to_thread(self._inbox.before_feedback, intake.id)
                await provider.send(result.reply)
            return "direct_reply"

        if (
            not (resolved_event.content or "").strip()
            and not result.attachments
            and not result.references
        ):
            logger.warning(
                "IM inbound empty content ignored after resolver "
                "(im_type=%s, chat_scope=%s, chat_id=%s, message_id=%s, "
                "original_content_len=%d, attachment_count=%d)",
                provider.type,
                resolved_event.chat_scope,
                resolved_event.chat_id,
                resolved_event.message_id,
                _text_len(event.content),
                _attachment_count(resolved_event),
            )
            return "empty"

        logger.info(
            "IM inbound routing to router im_type=%s chat_scope=%s chat_id=%s "
            "message_id=%s content_len=%d stripped_content_len=%d attachment_count=%d",
            provider.type,
            resolved_event.chat_scope,
            resolved_event.chat_id,
            resolved_event.message_id,
            _text_len(resolved_event.content),
            _text_len((resolved_event.content or "").strip()),
            _attachment_count(resolved_event),
        )
        source_ids = source_message_ids or (event.message_id,)
        if intake is not None and self._inbox is not None:
            if not 0 <= self._inbox.clock() - intake.arrived < RECOVERY_SECONDS:
                return "expired"
            await asyncio.to_thread(self._inbox.before_submit, intake.id)
        try:
            await self._router.handle_inbound(
                provider.type,
                resolved_event,
                provider_or_send=provider,
                attachments=result.attachments,
                media=result.media,
                references=result.references,
                session_id=binding.session_id,
                source_message_ids=source_ids,
                binding=binding,
                durable=intake is not None,
                binding_current=lambda: (
                    self._providers.get((provider.type, provider.bind_id)) is provider
                    and self._state.matches_binding(binding)
                ),
            )
            return "received"
        except Exception:
            if intake is not None:
                raise
            if self._deduper is not None:
                for source_id in source_ids:
                    self._deduper.forget(
                        MessageDedupeKey(
                            provider.type,
                            event.chat_scope,
                            event.chat_id,
                            source_id,
                            provider.bind_id,
                        )
                    )
            logger.exception("IM input admission failed im_type=%s", provider.type)
            return "rejected"

    def _cancel_provider_pending(self, provider: IMProvider, *, reason: str) -> None:
        if worker := self._workers.pop((provider.type, provider.bind_id), None):
            worker.halt()
        if self._approvals is not None:
            self._approvals.deactivate(provider)
        coalescer = self._inbound_coalescer
        if coalescer is None:
            return
        cancelled = coalescer.cancel_provider(provider)
        if cancelled:
            logger.info(
                "IM inbound pending cancelled reason=%s im_type=%s provider_bind=%s message_ids=%s",
                reason,
                provider.type,
                provider.bind_id,
                ",".join(cancelled),
            )

    def _make_interaction_cb(
        self,
        provider: IMProvider,
    ) -> Callable[[InboundInteraction], Awaitable[None]] | None:
        control_service = self._control_service
        if control_service is None:
            return None

        async def cb(event: InboundInteraction) -> None:
            def active() -> bool:
                return self._providers.get((provider.type, provider.bind_id)) is provider

            if active():
                self._updates.arrival(
                    human=provider.type == "qq"
                    and event.chat_scope == "c2c"
                    and event.operator_id == event.chat_id == provider.bind_id
                )
                with self._updates.activity(), dispatch_guard(active):
                    await control_service.handle(provider, event)

        return cb

    def _reconcile_legacy_binding(self, cred: ImCredential) -> None:
        if self._state.snapshot().get("legacy_lookup_disabled"):
            return
        bind_id = _provider_bind_id(cred)
        key = self._primary_binding_key(cred.im_type, bind_id)
        if self._state.get_binding(key) is not None:
            return
        legacy_session_id = f"im:{cred.im_type}:{bind_id}"
        if self._session_exists(legacy_session_id):
            self._state.set_binding(key, legacy_session_id)

    @staticmethod
    def _primary_binding_key(im_type: str, bind_id: str) -> IMBindingKey:
        return IMBindingKey(
            im_type=im_type,
            provider_bind_id=bind_id,
            chat_scope="c2c",
            chat_id=bind_id,
        )

    async def _resolve_inbound(
        self,
        provider: IMProvider,
        event: InboundEvent,
    ) -> InboundResolveResult:
        try:
            return await self._inbound_resolver.resolve(
                provider.type,
                event,
                provider_bind_id=provider.bind_id,
            )
        except Exception:
            logger.exception(
                "IM inbound resolver failed (im_type=%s, chat_scope=%s, message_id=%s)",
                provider.type,
                event.chat_scope,
                event.message_id,
            )
            if (event.content or "").strip():
                return InboundResolveResult.route(event)
            return InboundResolveResult.direct_reply(
                OutboundContent(
                    chat_id=event.chat_id,
                    chat_scope=event.chat_scope,
                    text="这条消息我暂时没处理好，可以再发一次或改发文字。",
                    reply_to_message_id=event.message_id,
                ),
                reason="resolver_error",
            )

    @staticmethod
    async def _stop_one_silent(p: IMProvider) -> None:
        try:
            await p.stop()
        except Exception:
            logger.exception(
                "IM provider silent stop failed (im_type=%s, bind_id=%s)",
                p.type,
                p.bind_id,
            )


def _mask(s: str) -> str:
    """脱敏 bind_id:头 4 字符 + ... + 尾 4 字符;短串走全保留。"""
    if len(s) <= 8:
        return s
    return f"{s[:4]}...{s[-4:]}"


def _stable_hash(s: str) -> str:
    import hashlib

    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def _provider_bind_id(cred: ImCredential) -> str:
    if cred.im_type == "qq":
        return cred.user_openid or cred.bind_id
    return cred.bind_id


def _text_len(value: object) -> int:
    return len(value) if isinstance(value, str) else 0


def _attachment_count(event: InboundEvent) -> int:
    attachments = getattr(event, "attachments", None)
    return len(attachments) if isinstance(attachments, list) else 0
