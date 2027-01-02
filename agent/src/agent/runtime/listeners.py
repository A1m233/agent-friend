"""014 · 主动轮事件 fan-out 给订阅者的注册表（thread→asyncio 桥接）。

:class:`AgentRuntime` 每次 dispatch 时把 :class:`ConversationEvent` 喂给
:class:`ListenerRegistry`，注册表按 turn 边界（看到 :class:`TurnDone`）打包成
:class:`PushEnvelope`，通过有界待投递回调跨 thread 推送
给每个订阅者的 asyncio 队列。

bridge 的 ``/push/subscribe`` 端点对接订阅者；dev CLI 通过该端点订阅。

详见 docs/requirements/014-engine-main-loop-and-bridge-push/design.md §8.3。
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import threading
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Literal
from uuid import uuid4

from ..conversation_events import CommandProgressReply, ConversationEvent, TurnDone
from ..sessions.changes import SessionChange
from .inbox import AgentEvent, SystemTriggerEvent, UserEvent
from .models import RunSnapshot

logger = logging.getLogger(__name__)


EnvelopeKind = Literal[
    "user_turn",
    "agent_turn",
    "run_event",
    "session_changed",
    "session_directory_changed",
    "run_changed",
    "notification_changed",
    "scheduled_tasks_changed",
    "app_update_requested",
    "filesystem_approval_changed",
    "approval_changed",
    "command_process_changed",
    "sandbox_capability_changed",
    "heartbeat",
]


@dataclass(frozen=True)
class PushEnvelope:
    """推给订阅者的一轮 turn 打包。

    Attributes:
        kind: ``"user_turn"`` = 由 ``UserEvent`` 触发的轮 / ``"agent_turn"`` =
            由 ``SystemTriggerEvent`` 触发的主动轮 / ``"heartbeat"`` = 长 SSE
            keep-alive。
        session_id: 来源 session（heartbeat 时为 ``""``）。
        seq: 同一订阅者视角下的单调递增序号（按订阅者维护，断流可观测）。
        source_kind: 仅 agent_turn 有；user_turn / heartbeat 为 ``None``。
        events: 序列化后的 ConversationEvent 列表（heartbeat 时为 ``[]``）。
    """

    kind: EnvelopeKind
    session_id: str
    seq: int
    source_kind: str | None
    events: list[dict[str, Any]]
    run_id: str | None = None
    outcome: str | None = None
    reason_code: str = ""
    revision: int | None = None
    change_kind: str | None = None
    origin: str | None = None
    channel: str | None = None
    run: RunSnapshot | None = None
    presentation: str | None = None
    filesystem_approval: dict[str, Any] | None = None
    approval: dict[str, Any] | None = None
    command_process: dict[str, Any] | None = None
    sandbox_capability: dict[str, Any] | None = None
    runtime_instance_id: str | None = None
    run_event_seq: int | None = None
    notification: dict[str, Any] | None = None
    # Transient live-arrival signal; never reconstructed from a snapshot.
    notification_sound: bool = False
    # Opaque directory progress, independent of per-session revisions and SSE seq.
    watermark: str | None = None


@dataclass(frozen=True)
class RunEventRecord:
    event_seq: int
    event: dict[str, Any]


@dataclass(frozen=True)
class RunEventJournalSnapshot:
    runtime_instance_id: str
    run_id: str
    session_id: str
    first_seq: int
    next_seq: int
    truncated: bool
    gap_before_requested_seq: bool
    events: tuple[RunEventRecord, ...]


@dataclass
class _RunJournal:
    session_id: str
    next_seq: int = 1
    first_seq: int = 1
    truncated: bool = False
    total_bytes: int = 0
    events: list[tuple[RunEventRecord, int]] = field(default_factory=list)


def _serialize_conversation_event(cev: ConversationEvent) -> dict[str, Any]:
    """ConversationEvent dataclass → 可 JSON 化 dict（自带 ``type`` discriminator）。"""
    if isinstance(cev, CommandProgressReply):
        # Live push and journal catch-up must share one sequence number and the
        # same message identity as persisted history.
        cev = cev.as_text_delta()
    payload = asdict(cev)
    for key in ("assistant_segment_id", "reply_to_user_message_id", "session_created_at"):
        if payload.get(key) is None:
            payload.pop(key, None)
    if payload.get("type") == "text_delta" and payload.get("message_id") is None:
        # Host-generated notifications are not model items. Preserve their
        # legacy wire shape; model-originated text always has an explicit ID.
        payload.pop("message_id", None)
        payload.pop("item_index", None)
        payload.pop("phase", None)
    return payload


class Subscriber:
    """订阅者：异步队列 + 它所属的 event loop + 接受的 kind 过滤。

    bridge 的 ``/push/subscribe`` handler 构造一个 Subscriber 后调用
    :meth:`ListenerRegistry.register`；handler 内 ``await sub.queue.get()`` 拉
    envelope；disconnect 时调 :meth:`ListenerRegistry.unregister`。
    """

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        accept_kinds: frozenset[str],
        queue_maxsize: int = 256,
        sub_id: str | None = None,
    ) -> None:
        self.id = sub_id or str(uuid4())
        self.queue: asyncio.Queue[PushEnvelope] = _EnvelopeQueue(maxsize=queue_maxsize)
        self.loop = loop
        self.accept_kinds = accept_kinds
        self.disconnected = threading.Event()
        self.delivery_lock = threading.Lock()
        self.pending_count = 0
        self.pending_bytes = 0


_SUBSCRIBER_MAX_BYTES = 8 * 1024**2


def _envelope_size(env: PushEnvelope) -> int:
    return len(json.dumps(asdict(env), ensure_ascii=False, default=str).encode("utf-8"))


class _EnvelopeQueue(asyncio.Queue[PushEnvelope]):
    def __init__(self, *, maxsize: int) -> None:
        super().__init__(maxsize=maxsize)
        self._bytes = 0
        self._sizes: deque[int] = deque()

    def put_nowait(self, item: PushEnvelope) -> None:
        size = _envelope_size(item)
        if self._bytes + size > _SUBSCRIBER_MAX_BYTES:
            raise asyncio.QueueFull
        super().put_nowait(item)
        self._sizes.append(size)
        self._bytes += size

    def _get(self) -> PushEnvelope:
        item = super()._get()
        self._bytes -= self._sizes.popleft()
        return item


class ListenerRegistry:
    """订阅者注册表 + 按 turn 边界 fan-out。

    线程安全：``register`` / ``unregister`` / ``fan_out_event`` 用同一把 lock
    保护 ``_subs`` / ``_turn_buffers`` 一致性。fan_out 把 envelope 通过
    有界 callback 推到订阅者所属 loop——队列满或
    loop closed 时 log warning 后丢弃，**绝不阻塞 dispatch thread**。
    """

    def __init__(
        self,
        *,
        runtime_instance_id: str = "",
        journal_max_events: int = 2048,
        journal_max_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        if journal_max_events <= 0 or journal_max_bytes <= 0:
            raise ValueError("run event journal limits must be positive")
        self._subs: dict[str, Subscriber] = {}
        self._seq: dict[str, int] = {}
        # (sub_id, session_id, run_id) → 累积 events；新 Runtime 在 terminal 时 flush。
        self._turn_buffers: dict[tuple[str, str, str | None], list[dict[str, Any]]] = {}
        self._turn_buffer_bytes: dict[tuple[str, str, str | None], int] = {}
        self._runtime_instance_id = runtime_instance_id
        self._journal_max_events = journal_max_events
        self._journal_max_bytes = journal_max_bytes
        self._run_journals: dict[str, _RunJournal] = {}
        self._lock = threading.RLock()
        self._managed_ambient = False

    def manage_ambient_notifications(self) -> None:
        """The host notification manager owns ambient presentation from now on."""
        self._managed_ambient = True

    def run_event_journal(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
    ) -> RunEventJournalSnapshot | None:
        if after_seq < 0:
            raise ValueError("after_seq must be non-negative")
        with self._lock:
            journal = self._run_journals.get(run_id)
            if journal is None:
                return None
            records = tuple(
                RunEventRecord(record.event_seq, copy.deepcopy(record.event))
                for record, _size in journal.events
                if record.event_seq > after_seq
            )
            return RunEventJournalSnapshot(
                runtime_instance_id=self._runtime_instance_id,
                run_id=run_id,
                session_id=journal.session_id,
                first_seq=journal.first_seq,
                next_seq=journal.next_seq,
                truncated=journal.truncated,
                gap_before_requested_seq=after_seq < journal.first_seq - 1,
                events=records,
            )

    def drop_run_journal(self, run_id: str) -> None:
        with self._lock:
            self._run_journals.pop(run_id, None)

    def ensure_run_journal(self, run_id: str, session_id: str) -> None:
        """Admission owns a journal even while history preparation has no events."""
        with self._lock:
            journal = self._run_journals.setdefault(run_id, _RunJournal(session_id=session_id))
            if journal.session_id != session_id:
                raise RuntimeError(f"run {run_id!r} journal session changed")

    def _record_run_event_locked(
        self,
        *,
        session_id: str,
        run_id: str,
        event: dict[str, Any],
    ) -> int:
        journal = self._run_journals.get(run_id)
        if journal is None:
            journal = _RunJournal(session_id=session_id)
            self._run_journals[run_id] = journal
        elif journal.session_id != session_id:
            raise RuntimeError(f"run {run_id!r} journal session changed")
        event_seq = journal.next_seq
        journal.next_seq += 1
        size = len(
            json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=str).encode(
                "utf-8"
            )
        )
        journal.events.append(
            (RunEventRecord(event_seq=event_seq, event=copy.deepcopy(event)), size)
        )
        journal.total_bytes += size
        while (
            len(journal.events) > self._journal_max_events
            or journal.total_bytes > self._journal_max_bytes
        ):
            removed, removed_size = journal.events.pop(0)
            journal.total_bytes -= removed_size
            journal.first_seq = removed.event_seq + 1
            journal.truncated = True
        return event_seq

    def register(self, sub: Subscriber) -> None:
        with self._lock:
            self._subs[sub.id] = sub
            self._seq[sub.id] = 0

    def unregister(self, sub_id: str) -> None:
        with self._lock:
            sub = self._subs.pop(sub_id, None)
            if sub is not None:
                sub.disconnected.set()
            self._seq.pop(sub_id, None)
            # 清理该订阅者的所有 in-progress turn 累积
            for key in list(self._turn_buffers):
                if key[0] == sub_id:
                    del self._turn_buffers[key]
                    self._turn_buffer_bytes.pop(key, None)

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)

    def record_replay(self, session_id: str, run_id: str, event: ConversationEvent) -> None:
        """Retain the request stream for polling without announcing a new reply."""
        with self._lock:
            self._record_run_event_locked(
                session_id=session_id,
                run_id=run_id,
                event=_serialize_conversation_event(event),
            )

    def fan_out_event(
        self,
        agent_event: AgentEvent,
        cev: ConversationEvent,
        *,
        run_id: str | None = None,
    ) -> None:
        """每个 :class:`ConversationEvent` 调一次；累积到 :class:`TurnDone`
        时打包一次性推送给订阅者。

        桌面 user run 与 ``presentation=conversation`` 的主动 run 还会额外逐事件
        发送 ``run_event``；最终的 ``user_turn`` / ``agent_turn`` 仍保留完整 turn
        envelope。

        silent turn（``output_visibility="memory_only"``）的
        :meth:`Conversation.dispatch_system_turn` **不 yield 任何 event**——
        本方法因此自然不会被调，silent turn 对订阅者完全不可见。
        """
        if isinstance(agent_event, UserEvent):
            kind: EnvelopeKind = "user_turn"
            source_kind: str | None = None
        elif isinstance(agent_event, SystemTriggerEvent):
            kind = "agent_turn"
            source_kind = agent_event.source_kind
        else:  # pragma: no cover - future event types
            return

        serialized = _serialize_conversation_event(cev)
        serialized_bytes = len(
            json.dumps(serialized, ensure_ascii=False, default=str).encode("utf-8")
        )
        is_turn_done = isinstance(cev, TurnDone)

        with self._lock:
            run_event_seq = (
                self._record_run_event_locked(
                    session_id=agent_event.session_id,
                    run_id=run_id,
                    event=serialized,
                )
                if run_id is not None
                else None
            )
            for sub in list(self._subs.values()):
                if (
                    run_id is not None
                    and (
                        isinstance(agent_event, UserEvent)
                        or (
                            isinstance(agent_event, SystemTriggerEvent)
                            and agent_event.presentation == "conversation"
                        )
                    )
                    and "run_event" in sub.accept_kinds
                ):
                    self._seq[sub.id] += 1
                    self._safe_push(
                        sub,
                        PushEnvelope(
                            kind="run_event",
                            session_id=agent_event.session_id,
                            seq=self._seq[sub.id],
                            source_kind=source_kind,
                            events=[serialized],
                            run_id=run_id,
                            presentation=(
                                agent_event.presentation
                                if isinstance(agent_event, SystemTriggerEvent)
                                else "conversation"
                            ),
                            runtime_instance_id=self._runtime_instance_id,
                            run_event_seq=run_event_seq,
                        ),
                    )
                if kind not in sub.accept_kinds:
                    continue
                if sub.disconnected.is_set():
                    continue
                key = (sub.id, agent_event.session_id, run_id)
                total = sum(
                    size for entry, size in self._turn_buffer_bytes.items() if entry[0] == sub.id
                )
                if total + serialized_bytes > _SUBSCRIBER_MAX_BYTES:
                    # No partial turn is advertised as complete. The transport
                    # closes, and existing reconnect/snapshot recovery applies.
                    self.unregister(sub.id)
                    continue
                self._turn_buffer_bytes[key] = (
                    self._turn_buffer_bytes.get(key, 0) + serialized_bytes
                )
                buf = self._turn_buffers.setdefault(key, [])
                buf.append(serialized)
                if is_turn_done and run_id is None:
                    self._seq[sub.id] += 1
                    envelope = PushEnvelope(
                        kind=kind,
                        session_id=agent_event.session_id,
                        seq=self._seq[sub.id],
                        source_kind=source_kind,
                        events=list(buf),
                        presentation=(
                            agent_event.presentation
                            if isinstance(agent_event, SystemTriggerEvent)
                            else None
                        ),
                        runtime_instance_id=self._runtime_instance_id,
                    )
                    del self._turn_buffers[key]
                    self._turn_buffer_bytes.pop(key, None)
                    self._safe_push(sub, envelope)

    def finish_run(
        self,
        agent_event: AgentEvent,
        *,
        run_id: str,
        outcome: str,
        reason_code: str = "",
    ) -> None:
        """按 Runtime terminal flush；失败/取消也清理本轮 buffer。"""
        kind: EnvelopeKind = "user_turn" if isinstance(agent_event, UserEvent) else "agent_turn"
        source_kind = (
            agent_event.source_kind if isinstance(agent_event, SystemTriggerEvent) else None
        )
        with self._lock:
            for sub in list(self._subs.values()):
                if kind not in sub.accept_kinds:
                    continue
                key = (sub.id, agent_event.session_id, run_id)
                events = self._turn_buffers.pop(key, [])
                self._turn_buffer_bytes.pop(key, None)
                if (
                    self._managed_ambient
                    and isinstance(agent_event, SystemTriggerEvent)
                    and agent_event.presentation == "ambient"
                ):
                    continue
                self._seq[sub.id] += 1
                self._safe_push(
                    sub,
                    PushEnvelope(
                        kind=kind,
                        session_id=agent_event.session_id,
                        seq=self._seq[sub.id],
                        source_kind=source_kind,
                        events=events,
                        run_id=run_id,
                        outcome=outcome,
                        reason_code=reason_code,
                        presentation=(
                            agent_event.presentation
                            if isinstance(agent_event, SystemTriggerEvent)
                            else None
                        ),
                        runtime_instance_id=self._runtime_instance_id,
                    ),
                )

    def publish_fixed_ambient(
        self,
        *,
        source_kind: str,
        text: str,
        occurrence_id: str,
    ) -> None:
        """Push one deterministic ambient message without starting an LLM turn."""
        events: list[dict[str, Any]] = [
            {"type": "text_delta", "text": text},
            {"type": "done", "stop_reason": "fixed_reminder", "total_tool_calls": 0},
        ]
        with self._lock:
            for sub in list(self._subs.values()):
                if "agent_turn" not in sub.accept_kinds:
                    continue
                self._seq[sub.id] += 1
                self._safe_push(
                    sub,
                    PushEnvelope(
                        kind="agent_turn",
                        session_id="",
                        seq=self._seq[sub.id],
                        source_kind=source_kind,
                        events=events,
                        run_id=occurrence_id,
                        outcome="completed",
                        presentation="ambient",
                    ),
                )

    def publish_session_change(self, change: SessionChange) -> None:
        """Immediately publish a persistence invalidation without turn buffering."""
        with self._lock:
            for sub in list(self._subs.values()):
                if "session_changed" not in sub.accept_kinds:
                    continue
                self._seq[sub.id] += 1
                self._safe_push(
                    sub,
                    PushEnvelope(
                        kind="session_changed",
                        session_id=change.session_id,
                        seq=self._seq[sub.id],
                        source_kind=None,
                        events=[],
                        revision=change.revision,
                        change_kind=change.change_kind,
                        origin=change.origin,
                        channel=change.channel,
                    ),
                )

    def publish_run_change(self, snapshot: RunSnapshot) -> None:
        """Immediately publish one authoritative run lifecycle snapshot."""
        with self._lock:
            for sub in list(self._subs.values()):
                if "run_changed" not in sub.accept_kinds:
                    continue
                self._seq[sub.id] += 1
                self._safe_push(
                    sub,
                    PushEnvelope(
                        kind="run_changed",
                        session_id=snapshot.session_id,
                        seq=self._seq[sub.id],
                        source_kind=None,
                        events=[],
                        run=snapshot,
                        runtime_instance_id=snapshot.runtime_instance_id,
                    ),
                )

    def publish_session_directory_changed(self, watermark: str) -> None:
        """Wake directory readers after publication without forwarding any session data."""
        self._publish_hint("session_directory_changed", watermark=watermark)

    def publish_scheduled_tasks_change(self) -> None:
        """Invalidate task views after a committed management operation."""
        self._publish_hint("scheduled_tasks_changed")

    def publish_app_update_request(self) -> None:
        """Wake the native host. Authorized commands are only returned by claim."""
        self._publish_hint("app_update_requested")

    def _publish_hint(self, kind: EnvelopeKind, *, watermark: str | None = None) -> None:
        with self._lock:
            for sub in list(self._subs.values()):
                if kind not in sub.accept_kinds:
                    continue
                self._seq[sub.id] += 1
                self._safe_push(
                    sub,
                    PushEnvelope(
                        kind=kind,
                        session_id="",
                        seq=self._seq[sub.id],
                        source_kind=None,
                        events=[],
                        runtime_instance_id=self._runtime_instance_id,
                        watermark=watermark,
                    ),
                )

    def publish_notification_change(
        self, notification: dict[str, Any], sound: bool = False
    ) -> None:
        """Publish a durable notification revision, never an Agent turn."""
        with self._lock:
            for sub in list(self._subs.values()):
                if "notification_changed" not in sub.accept_kinds:
                    continue
                self._seq[sub.id] += 1
                self._safe_push(
                    sub,
                    PushEnvelope(
                        kind="notification_changed",
                        session_id=notification.get("sessionId") or "",
                        seq=self._seq[sub.id],
                        source_kind=None,
                        events=[],
                        notification=notification,
                        notification_sound=sound,
                    ),
                )

    def publish_filesystem_approval_change(self, approval: dict[str, object]) -> None:
        """Immediately publish a broker-owned filesystem approval lifecycle fact."""
        session_id = str(approval.get("session_id") or "")
        with self._lock:
            for sub in list(self._subs.values()):
                if "filesystem_approval_changed" not in sub.accept_kinds:
                    continue
                self._seq[sub.id] += 1
                self._safe_push(
                    sub,
                    PushEnvelope(
                        kind="filesystem_approval_changed",
                        session_id=session_id,
                        seq=self._seq[sub.id],
                        source_kind=None,
                        events=[],
                        run_id=str(approval.get("run_id") or "") or None,
                        filesystem_approval=dict(approval),
                    ),
                )

    def publish_approval_change(self, approval: dict[str, object]) -> None:
        """Publish the common lifecycle while retaining the filesystem compatibility event."""

        if approval.get("kind") == "filesystem":
            self.publish_filesystem_approval_change(approval)
            return
        session_id = str(approval.get("session_id") or "")
        with self._lock:
            for sub in list(self._subs.values()):
                if "approval_changed" not in sub.accept_kinds:
                    continue
                self._seq[sub.id] += 1
                self._safe_push(
                    sub,
                    PushEnvelope(
                        kind="approval_changed",
                        session_id=session_id,
                        seq=self._seq[sub.id],
                        source_kind=None,
                        events=[],
                        run_id=str(approval.get("run_id") or "") or None,
                        approval=dict(approval),
                    ),
                )

    def publish_command_process_change(self, process: dict[str, object]) -> None:
        """Push one bounded command process snapshot without scheduling a model turn."""

        session_id = str(process.get("session_id") or "")
        with self._lock:
            for sub in list(self._subs.values()):
                if "command_process_changed" not in sub.accept_kinds:
                    continue
                self._seq[sub.id] += 1
                self._safe_push(
                    sub,
                    PushEnvelope(
                        kind="command_process_changed",
                        session_id=session_id,
                        seq=self._seq[sub.id],
                        source_kind=None,
                        events=[],
                        run_id=str(process.get("run_id") or "") or None,
                        command_process=dict(process),
                    ),
                )

    def publish_sandbox_capability_change(self, capability: dict[str, object]) -> None:
        """Push one global command-sandbox readiness fact without a model turn."""

        with self._lock:
            for sub in list(self._subs.values()):
                if "sandbox_capability_changed" not in sub.accept_kinds:
                    continue
                self._seq[sub.id] += 1
                self._safe_push(
                    sub,
                    PushEnvelope(
                        kind="sandbox_capability_changed",
                        session_id="",
                        seq=self._seq[sub.id],
                        source_kind=None,
                        events=[],
                        sandbox_capability=dict(capability),
                    ),
                )

    def _safe_push(self, sub: Subscriber, env: PushEnvelope) -> None:
        """跨 thread 做 put_nowait；overflow 断开慢订阅者。"""

        size = _envelope_size(env)
        with sub.delivery_lock:
            if sub.disconnected.is_set():
                return
            overflow = (
                sub.pending_count >= sub.queue.maxsize
                or sub.pending_bytes + size > _SUBSCRIBER_MAX_BYTES
            )
            if not overflow:
                sub.pending_count += 1
                sub.pending_bytes += size
        if overflow:
            self.unregister(sub.id)
            return

        def delivered() -> None:
            with sub.delivery_lock:
                sub.pending_count -= 1
                sub.pending_bytes -= size

        def _put_nowait() -> None:
            try:
                if not sub.disconnected.is_set():
                    sub.queue.put_nowait(env)
            except asyncio.QueueFull:
                logger.warning("subscriber %s queue overflow，断开订阅", sub.id)
                self.unregister(sub.id)
            finally:
                delivered()

        try:
            sub.loop.call_soon_threadsafe(_put_nowait)
        except RuntimeError:
            delivered()
            self.unregister(sub.id)
            # loop closed 或其他 loop 状态异常
            logger.warning(
                "push envelope to subscriber %s 失败 (loop closed?)", sub.id, exc_info=True
            )
        except Exception:
            delivered()
            self.unregister(sub.id)
            logger.warning("push envelope to subscriber %s 失败", sub.id, exc_info=True)
