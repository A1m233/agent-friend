"""``SessionManager`` —— 会话业务编排。

所有调用方（CLI / `agent_bridge` HTTP / 未来桌宠前端）通过本类访问会话能力：
**CRUD + 装配 Conversation**。Manager 不直接做文件 IO（委托 :class:`SessionStore`），
不直接调 LLM（委托 :class:`Conversation`）。

:meth:`start_conversation` 通过注入的 ``llm_client_factory`` /
``prompt_builder_factory`` / ``context_manager_factory`` 装配并返回
:class:`~agent.Conversation`。

详见 docs/requirements/002-engine-session-management/design.md §4.4。
"""

from __future__ import annotations

import builtins
import dataclasses
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

from llm_providers.responses.session import ResponsesSession

from llm_providers import (
    LanguageModelFactory,
    ModelRuntimeConfig,
    default_model_runtime_config,
    validate_model_runtime_config,
)

from ..approvals.models import SessionApprovalModeState
from ..errors import AgentError
from ..prompt_cache_trace import PromptCacheTraceTracker
from ..session_workspaces.cleanup_resolution import resolve_cleanup
from ..session_workspaces.coordination import WorkspaceConflict
from ..session_workspaces.manager import WorkspaceManager, workspace_name
from ..time_provider import SystemTimeProvider, TimeProvider
from .cache_epoch import SessionCacheEpoch
from .changes import SessionChangeBroker, session_mutation_context
from .checkpoint_migration import migrate_on_bind
from .deletion import CleanupSteps, DeletionPendingError, SessionDeletions
from .deletion_journal import DeleteOperation, DeleteTarget, DeletionJournal
from .delivery_expansion import is_expanded_delivery
from .errors import (
    HistoryRecoveryError,
    SessionCorruptError,
    SessionPersistError,
    SessionWriterConflictError,
)
from .events import Event
from .input_receipts import InputAlreadyReceivedError, confirm_journal_version
from .metadata import SessionMetadata, SessionMetadataStore
from .model_context import SessionModelContext
from .model_history import SessionModelHistory
from .mutations import ExecutionWriter, serialized_binding, serialized_mutation, serialized_session
from .navigation.service import SessionDirectory
from .preparation import ExecutionPreparation
from .query import (
    CancelCheck,
    SessionHistoryPage,
    SessionQuerySnapshot,
    check_cancel,
    load_session,
    query_session,
    query_session_page,
)
from .reading import SessionReader, session_reader
from .reading.maintenance import MaintenancePurpose, maintenance_session
from .recovery import ToolTransactionReconciler
from .residency import retained_bytes
from .rollout import SessionRolloutRecorder, finish_rollout_restore, restore_rollout
from .session import Session
from .store import (
    JsonlSessionStore,
    NotifyingSessionStore,
    SessionStore,
    SessionSummary,
    SessionWriterLease,
    acquire_session_writer_lease,
    append_session_events,
    delete_session_writer_lease,
    navigation_summaries,
    session_cleanup_guard,
)
from .store_types import SourceVersion
from .tool_execution_evidence import ToolExecutionEvidenceStore

if TYPE_CHECKING:
    from memory import Memory, MemorySourceOperations

    from ..context import ContextManager
    from ..conversation import (
        Conversation,
        MessageProjector,
        MessageRenderer,
        PostToolHook,
        PreToolHook,
        ToolHookInvoker,
    )
    from ..prompts import PromptBuilder
    from ..session_files.service import SessionFileService
    from ..session_workspaces.recovery import WorkspaceRecoveryService
    from ..skills import SkillCatalogService
    from ..tool_runtime import ToolRunContext, ToolRunPolicy
    from ..tools import ToolRegistry


TitleGenerator = Callable[[Session], str]
PromptBuilderFactory = Callable[[str], "PromptBuilder"]
ContextManagerFactory = Callable[[], "ContextManager"]
logger = logging.getLogger(__name__)


@dataclasses.dataclass
class _SessionRuntimeState:
    """Process-local execution state shared by reconstructed Conversations."""

    model_history: SessionModelHistory
    model_context: SessionModelContext
    context_manager: ContextManager
    prompt_cache_trace_tracker: PromptCacheTraceTracker
    cache_epoch: SessionCacheEpoch
    rollout_recorder: SessionRolloutRecorder
    writer_lease: SessionWriterLease
    recovery_disposition: str = "fresh"
    exact_continuation_candidate: bool = False
    runtime_instance_id: str = ""
    runtime_start_reason: str = "direct_start"
    responses_session: ResponsesSession = dataclasses.field(
        default_factory=ResponsesSession, repr=False, compare=False
    )
    retire_on_idle: bool = False
    # This token can remain in idle accounting without retaining the runtime.
    residency_generation: object = dataclasses.field(
        default_factory=object, repr=False, compare=False
    )

    def release(self) -> None:
        try:
            self.responses_session.close()
        finally:
            self.writer_lease.release()


@dataclasses.dataclass
class _MutationOwner:
    state: _SessionRuntimeState | None
    temporary: SessionWriterLease | None
    prepared: Session | None = None

    @property
    def session(self) -> Session | None:
        return self.state.rollout_recorder.session if self.state else None


def _default_title(now: datetime | None = None) -> str:
    """占位标题：``"会话 YYYY-MM-DD HH:MM"``（local time）。"""
    dt = now or datetime.now(UTC).astimezone()
    return f"会话 {dt:%Y-%m-%d %H:%M}"


def delivered_message_events(
    delivery_id: str,
    content: str,
    source_session_id: str,
    source_run_id: str,
    attachments: list[dict[str, Any]] | None = None,
) -> list[Event]:
    message_id = f"delivery-{delivery_id}"
    source = {
        "kind": "agent_initiated",
        "delivery_id": delivery_id,
        "source_session_id": source_session_id,
        "source_run_id": source_run_id,
    }
    now = datetime.now(UTC)
    return [
        Event(
            type="system_trigger",
            uuid=f"delivery-source-{delivery_id}",
            ts=now,
            payload={
                "source_kind": "cross_session_message",
                "presentation": "conversation",
                "output_visibility": "user",
            },
            meta={"run_id": message_id, "message_source": source},
        ),
        Event(
            type="assistant_message",
            uuid=message_id,
            ts=now,
            payload={
                "content": content,
                "partial": False,
                "phase": "final_answer",
                "attachments": attachments or [],
            },
            meta={"run_id": message_id, "message_source": source},
        ),
    ]


class SessionManager:
    """会话业务编排。

    Args:
        store: 持久化实现（如 :class:`JsonlSessionStore`）。
        llm_client_factory: 接 model 名 → :class:`LanguageModel`。M2.1 阶段可不传，
            M2.2 接 Conversation 后必须注入。
        prompt_builder_factory: 接 persona 名 → :class:`PromptBuilder`。同上。
        context_manager_factory: 接 0 参 → :class:`ContextManager`，**每个会话独立
            产一个实例**（009 起从单例改工厂，与 ``llm_client_factory`` /
            ``prompt_builder_factory`` 邻居一致）。摘要策略需持会话级 circuit breaker
            状态，单例会串话；FIFO / Naive 虽无状态，统一走工厂便于按里程碑切换默认。
            无状态策略可直接传类本身（如 ``context_manager_factory=NaiveContextManager``）。
        title_generator: 可选；若提供，:meth:`create` 在未显式传 ``title`` 时
            会调用它，否则用 :func:`_default_title` 兜底。
        tool_registry: 可选；若提供，:meth:`start_conversation` 装配出的
            :class:`Conversation` 会挂上同一个 registry，让 AI 能调用其中的工具。
            005 起新增。``None``（默认）等价于"不开放任何工具"，行为与 002~004
            完全一致。
        memory: 可选；若提供，:meth:`start_conversation` 装配出的
            :class:`Conversation` 会挂上**同一个** memory 实例（记忆是 user 维度的
            全局单例，跨会话共享）。008 起新增。``None``（默认）等价于"不启用记忆"，
            行为与 002~007 完全一致。
    """

    def __init__(
        self,
        store: SessionStore,
        llm_client_factory: LanguageModelFactory | None = None,
        prompt_builder_factory: PromptBuilderFactory | None = None,
        context_manager_factory: ContextManagerFactory | None = None,
        title_generator: TitleGenerator | None = None,
        tool_registry: ToolRegistry | None = None,
        memory: Memory | None = None,
        metadata_store: SessionMetadataStore | None = None,
        session_change_broker: SessionChangeBroker | None = None,
        message_renderer: MessageRenderer | None = None,
        message_budget_renderer: MessageRenderer | None = None,
        message_projector: MessageProjector | None = None,
        session_file_service: SessionFileService | None = None,
        skill_service: SkillCatalogService | None = None,
        command_workspaces_root: Path | None = None,
        workspace_manager: WorkspaceManager | None = None,
        workspace_recovery: WorkspaceRecoveryService | None = None,
        time_provider: TimeProvider | None = None,
        transaction_reconciler: ToolTransactionReconciler | None = None,
        tool_execution_evidence_store: ToolExecutionEvidenceStore | None = None,
        runtime_instance_id: str = "",
        runtime_start_reason: str = "direct_start",
        source_operations: MemorySourceOperations | None = None,
    ) -> None:
        self.creation_lock = threading.RLock()
        self._store = store
        self.approval_mode_provider: Callable[[str], SessionApprovalModeState] | None = None
        self._llm_client_factory = llm_client_factory
        self._prompt_builder_factory = prompt_builder_factory
        self._context_manager_factory = context_manager_factory
        self._title_generator = title_generator
        self._tool_registry = tool_registry
        self._memory = memory
        self._source_operations = source_operations
        self._memory_sources = memory if memory is not None else source_operations
        self._metadata_store = metadata_store
        self._session_change_broker = session_change_broker
        self.directory: SessionDirectory | None = None
        source = store.inner if isinstance(store, NotifyingSessionStore) else store
        if isinstance(source, JsonlSessionStore):
            self.directory = SessionDirectory(source, metadata_store)
            source.directory = self.directory
        self._message_renderer = message_renderer
        self._message_budget_renderer = message_budget_renderer
        self._message_projector = message_projector
        self._session_file_service = session_file_service
        self._skill_service = skill_service
        self._time_provider = time_provider or SystemTimeProvider()
        self._runtime_states: dict[str, _SessionRuntimeState] = {}
        self._verified_mutation_version: tuple[str, SourceVersion] | None = None
        self._preparation = ExecutionPreparation(
            lambda sid, check: self._load_for_preparation(sid, check),
            lambda sid: acquire_session_writer_lease(self._store, sid),
            lambda session: bool(
                getattr(self._store, "can_reuse_loaded", lambda _: False)(session)
            ),
            resident=lambda sid: sid in self._runtime_states,
        )
        self._transaction_reconciler = transaction_reconciler
        self._tool_execution_evidence_store = tool_execution_evidence_store
        self._runtime_instance_id = runtime_instance_id
        self._runtime_start_reason = runtime_start_reason
        if (
            workspace_manager is not None
            and command_workspaces_root is not None
            and (workspace_manager.workspaces_root != command_workspaces_root.absolute())
        ):
            raise ValueError("session and workspace managers must share one workspace root")
        self._workspace_manager = workspace_manager or (
            WorkspaceManager(command_workspaces_root)
            if command_workspaces_root is not None
            else None
        )
        self._workspace_recovery = workspace_recovery
        self._resume_pending_edits()

    def _resume_pending_edits(self) -> None:
        """Do not infer that a live editor has aborted from a missing marker."""
        pending = getattr(self._memory_sources, "all_pending_source_operations", None)
        if not callable(pending) or not callable(getattr(self._store, "edit_published", None)):
            return
        try:
            session_ids = {sid for sid, kind, _ in pending() if kind == "rewrite"}
        except Exception:
            logger.exception("cannot enumerate interrupted session edits")
            return
        for sid in session_ids:
            try:
                lease = acquire_session_writer_lease(self._store, sid)
                try:
                    self._reconcile_edit_memory(sid)
                finally:
                    lease.release()
            except Exception:
                # A concurrent owner, unavailable file or busy database must leave
                # the source protection in place. Retry under the next owner.
                logger.warning("session edit recovery deferred sid=%s", sid, exc_info=True)

    def _reconcile_edit_memory(self, session_id: str) -> None:
        memory = self._memory_sources
        published = getattr(self._store, "edit_published", None)
        if (
            memory is None
            or not callable(published)
            or not hasattr(memory, "pending_source_operations")
        ):
            return
        for kind, operation in memory.pending_source_operations(session_id):
            if kind == "rewrite":
                if published(session_id, operation):
                    memory.finish_source_rewrite(session_id, operation)
                else:
                    memory.abort_source_rewrite(session_id, operation)

    def runtime_state_diagnostics(self, session_id: str) -> dict[str, object] | None:
        """Return content-free process-local state for desktop reattachment."""

        state = self._runtime_states.get(session_id)
        if state is None:
            return None
        return {
            "resident": True,
            "modelHistoryGeneration": state.model_history.generation,
            "providerRequestCount": state.model_history.provider_request_count,
            "cacheEpochGeneration": state.cache_epoch.generation,
            "cacheEpochId": state.cache_epoch.epoch_id,
            "cacheEpochReason": state.cache_epoch.reason,
            "recoveryDisposition": state.recovery_disposition,
            "exactContinuationCandidate": state.exact_continuation_candidate,
            "runtimeInstanceId": state.runtime_instance_id,
            "runtimeStartReason": state.runtime_start_reason,
        }

    def close(self) -> None:
        """Release resident transports and writer leases during a clean Bridge shutdown."""

        self._preparation.close()
        if self.directory is not None:
            self.directory.close()
        cancel_read = getattr(self._store, "cancel_receipt_execution", None)
        if callable(cancel_read):
            cancel_read()
        states = tuple(self._runtime_states.values())
        self._runtime_states.clear()
        for state in states:
            state.release()
        if self._source_operations is not None:
            self._source_operations.close()
            self._source_operations = None

    def resident_states(self) -> dict[str, object]:
        return dict(self._runtime_states)

    def trim_recovery_caches(self, budget: int) -> int:
        """Charge speculative reads and immutable query snapshots to the idle pool."""
        prepared = self._preparation.trim(budget)
        trim = getattr(self._store, "trim_query_cache", None)
        return prepared + (int(trim(max(0, budget - prepared))) if callable(trim) else 0)

    @staticmethod
    def resident_is_background(state: object) -> bool:
        return (
            isinstance(state, _SessionRuntimeState)
            and state.rollout_recorder.session.origin_kind == "inner_world"
        )

    @staticmethod
    def retire_on_idle(state: object) -> bool:
        return isinstance(state, _SessionRuntimeState) and state.retire_on_idle

    def has_unresolved_tool_transactions(self, session_id: str) -> bool:
        state = self._runtime_states.get(session_id)
        return (
            state is not None and state.rollout_recorder.session.has_unresolved_tool_transactions()
        )

    @staticmethod
    def resident_revision(state: object) -> object:
        if not isinstance(state, _SessionRuntimeState):
            raise TypeError("not a session runtime")
        return (
            state.residency_generation,
            state.rollout_recorder.commit_id,
            len(state.rollout_recorder.session.events),
            state.retire_on_idle,
        )

    @staticmethod
    def resident_size(state: object) -> int:
        if not isinstance(state, _SessionRuntimeState):
            raise TypeError("not a session runtime")
        recorder = state.rollout_recorder
        return retained_bytes(
            (
                recorder.session,
                state.model_history,
                state.model_context,
                state.cache_epoch,
                recorder._committed_serialized,
                recorder._pending,
                recorder._pending_witness,
                recorder._pending_cache_diagnostics,
                recorder.restored,
                recorder.latest_commit,
                vars(recorder._encoder),
                getattr(state.context_manager, "__dict__", {}),
                getattr(state.prompt_cache_trace_tracker, "__dict__", {}),
            )
        )

    @serialized_mutation
    def release_idle_runtime(
        self, session_id: str, expected: object, *, revision: object | None = None
    ) -> bool:
        """Caller owns the run/turn mutation reservation and current-use guard."""
        state = self._runtime_states.get(session_id)
        if state is None or state is not expected:
            return False
        if revision is not None and self.resident_revision(state) != revision:
            return False
        state.release()
        if self._runtime_states.get(session_id) is not state:
            return False
        del self._runtime_states[session_id]
        return True

    @serialized_mutation
    def retire_unconfirmed_writer(self, session_id: str) -> None:
        """The next execution owner can reload a proven local incomplete write."""
        state = self._runtime_states.get(session_id)
        if state is None:
            return
        unconfirmed = getattr(self._store, "has_unconfirmed_write", None)
        if callable(unconfirmed) and unconfirmed(session_id):
            self.release_idle_runtime(session_id, state)

    # ----- 会话 CRUD -----

    def current_revision(self, session_id: str) -> int:
        if self._session_change_broker is None:
            return 0
        return self._session_change_broker.current_revision(session_id)

    def approval_mode_state(
        self, session: Session | SessionQuerySnapshot | SessionHistoryPage
    ) -> SessionApprovalModeState:
        """Read optional metadata for an already-bound persistent or transient session."""

        if self.approval_mode_provider is not None:
            return self.approval_mode_provider(session.session_id)
        if self._metadata_store is None:
            return SessionApprovalModeState()
        metadata = self._metadata_store.get(session.session_id)
        return SessionApprovalModeState(
            metadata.approval_mode,
            metadata.approval_mode_version,
        )

    def create(
        self,
        persona: str,
        model: str,
        title: str | None = None,
        *,
        reasoning_preset: str | None = None,
        persona_id: str | None = None,
        session_id: str | None = None,
        channel: str = "text",
        origin_kind: str | None = None,
        origin_id: str | None = None,
        origin_occurrence_id: str | None = None,
        initial_events: tuple[Event, ...] = (),
        created_at: datetime | None = None,
    ) -> Session:
        """创建新会话并落盘首行 ``session_meta`` 事件。

        Args:
            persona: 初始 persona 名（slug；显示用）。
            model: 初始 model 名。
            title: 可选；不传则按以下顺序回落：
                ``title_generator(session)`` → :func:`_default_title`。
            persona_id: 初始 persona 的 UUID（003 起的主键）。``None`` 时为兼容
                老调用方接受，session_meta 不写 ``initial_persona_id`` 字段，
                效果与 002 完全一致。**新调用方推荐显式传**。
            session_id: 可选指定 session id（uuid 字符串）。``None``（默认）时
                由 :meth:`Session.new` 自动生成 uuid4。
                006 起新增以支持 ``agent-bridge`` 的 AG-UI 协议出口需要
                ``thread_id`` 与 ``session_id`` 一一对应的场景；该出口收到一个
                未知 ``thread_id`` 时会用它作为 ``session_id`` 创建新会话。
                **本参数仅当调用方有跨进程 / 跨协议的稳定 id 来源时使用**——
                CLI / 普通脚本继续不传，行为与 002 完全一致。
            channel: 初始 channel（007 起新增）。``"text"`` / ``"voice"``。
                ``"text"`` 时与 002~006 行为完全字节兼容（不写入 ``initial_channel``）。

        Returns:
            已落盘的新 Session 实例。

        Raises:
            SessionPersistError: 落盘失败（包括 ``session_id`` 已存在）。
            ValueError: ``channel`` 不在 ``("voice", "text")`` 中。
        """
        if channel not in ("voice", "text"):
            raise ValueError(f"channel 必须是 voice / text，实际: {channel!r}")
        if reasoning_preset is not None:
            runtime_config = ModelRuntimeConfig(model, reasoning_preset)
        else:
            try:
                runtime_config = default_model_runtime_config(model)
            except ValueError:
                runtime_config = ModelRuntimeConfig(model, "none")
        session = Session.new(
            title=title or _default_title(),
            persona=persona,
            model=runtime_config.model_id,
            reasoning_preset=runtime_config.reasoning_preset,
            persona_id=persona_id,
            session_id=session_id,
            created_at=created_at,
            channel=channel,  # type: ignore[arg-type]
            origin_kind=origin_kind,
            origin_id=origin_id,
            origin_occurrence_id=origin_occurrence_id,
        )
        if title is None and self._title_generator is not None:
            generated = self._title_generator(session)
            if isinstance(generated, str) and generated.strip():
                session.initial_title = generated
                head = session.events[0]
                new_payload: dict[str, Any] = {**head.payload, "initial_title": generated}
                session.events[0] = type(head)(
                    type=head.type,
                    uuid=head.uuid,
                    ts=head.ts,
                    payload=new_payload,
                    meta=head.meta,
                )
        for event in initial_events:
            session.append(event)
        with self.creation_lock:
            self._store.create(session)
        return session

    @property
    def reader(self) -> SessionReader:
        return session_reader(self._store)

    def maintenance(
        self, session_id: str, *, purpose: MaintenancePurpose, cancel_check: CancelCheck = None
    ) -> Session:
        return maintenance_session(
            self._store, session_id, purpose=purpose, cancel_check=cancel_check
        )

    def summary(self, session_id: str) -> SessionSummary:
        return self._summary(session_id)

    def exists(self, session_id: str) -> bool:
        """Check persistence without loading or validating conversation history."""
        return self._store.exists(session_id)

    def is_inner(self, session_id: str) -> bool:
        reader = getattr(self._store, "reader", None)
        if isinstance(reader, SessionReader):
            return reader.origin_kind(session_id) == "inner_world"
        head = getattr(self._store, "session_head", None)
        if callable(head):
            return bool(head(session_id).origin_kind == "inner_world")
        return self._summary(session_id).origin_kind == "inner_world"

    def open(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        """完整加载指定会话。

        Raises:
            SessionNotFoundError: 不存在。
            SessionCorruptError: 文件损坏。
        """
        return load_session(self._store, session_id, cancel_check=cancel_check)

    def query_page(
        self,
        session_id: str,
        *,
        turn_limit: int,
        before: str | None = None,
        history_epoch: str | None = None,
        cancel_check: CancelCheck = None,
    ) -> SessionHistoryPage:
        return query_session_page(
            self._store,
            session_id,
            turn_limit=turn_limit,
            before=before,
            history_epoch=history_epoch,
            cancel_check=cancel_check,
        )

    def query(self, session_id: str, *, cancel_check: CancelCheck = None) -> SessionQuerySnapshot:
        return query_session(self._store, session_id, cancel_check=cancel_check)

    def diagnostic_stream(
        self, session_id: str, *, turn_limit: int | None, cancel_check: CancelCheck = None
    ) -> Any:
        method = getattr(self._store, "diagnostic_stream", None)
        if method is None:
            raise NotImplementedError("store does not support streaming diagnostic export")
        return method(session_id, turn_limit=turn_limit, cancel_check=cancel_check)

    def diagnostic_export(self, session_id: str, *, turn_limit: int | None) -> dict[str, Any]:
        method = getattr(self._store, "diagnostic_export", None)
        if method is None:
            raise NotImplementedError("store does not support bounded diagnostic export")
        return cast(dict[str, Any], method(session_id, turn_limit=turn_limit))

    def open_for_execution(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        """Acquire the session used by the serialized execution owner.

        A resident runtime owns its writer lease for its entire lifetime. Reading
        persistence before looking it up both wastes work and supplies stale
        configuration to attachment/client preparation. Explicit history reads
        continue to use ``open``.
        """
        check_cancel(cancel_check)
        self.retire_unconfirmed_writer(session_id)
        state = self._runtime_states.get(session_id)
        if state is not None:
            validate = getattr(state.writer_lease, "validate", None)
            if callable(validate):
                validate()
            return state.rollout_recorder.session
        prepared = self._preparation.peek(session_id)
        if prepared is not None:
            return prepared
        # Voice, companionship and other direct callers need the same startup
        # handoff as human input. Leave the guard even if the reader is cancelled:
        # only a verified source or a bound runtime can discharge the check.
        with self._preparation.direct_read(session_id):
            loader = getattr(self._store, "load_execution", None)
            if callable(loader):
                return cast(Session, loader(session_id, cancel_check=cancel_check))
            return self.open(session_id, cancel_check=cancel_check)

    def _load_for_preparation(self, session_id: str, cancel_check: CancelCheck) -> Session:
        loader = getattr(self._store, "load_execution", None)
        session = (
            cast(Session, loader(session_id, cancel_check=cancel_check))
            if callable(loader)
            else self.open(session_id, cancel_check=cancel_check)
        )
        restored = session.restored_rollout
        if restored is not None:
            if restored.disposition in {"corrupt_committed_history", "incompatible_rollout_schema"}:
                raise SessionCorruptError("会话历史无法恢复，请检查会话状态")
            if restored.runtime_blocked:
                raise HistoryRecoveryError(restored.reason)
        return session

    def foreground_execution(self, session_id: str) -> AbstractContextManager[None]:
        return self._preparation.foreground(session_id)

    def startup_recovery_status(
        self, reconciler: ToolTransactionReconciler, sid: str, created_at: datetime
    ) -> Literal["idle", "binding", "resident"]:
        # Only _restore_runtime_state with this very reconciler can take
        # over the startup check. A speculative read can temporarily defer
        # it, but never takes over orphan reconciliation.
        if self._transaction_reconciler is not reconciler:
            return "idle"
        binding = self._preparation.reading_execution(sid)
        state = self._runtime_states.get(sid)
        if state is not None and state.rollout_recorder.session.created_at == created_at:
            return "resident"
        return "binding" if binding else "idle"

    def prepare_execution(self, session_id: str, *, owner_id: str | None = None) -> str:
        return self._preparation.request(session_id, owner_id=owner_id)

    def preparation_status(self, session_id: str) -> str:
        return self._preparation.status(session_id)

    def cancel_preparation(self, session_id: str) -> None:
        self._preparation.cancel(session_id)

    def release_preparation(self, session_id: str, *, owner_id: str | None) -> str:
        return self._preparation.release_owner(session_id, owner_id)

    def composer_session(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        loader = getattr(self._store, "composer_session", None)
        if callable(loader):
            return cast(Session, loader(session_id, cancel_check=cancel_check))
        raise NotImplementedError("store does not support configuration reads")

    def composer_visibility_and_approval(
        self, session: Session
    ) -> tuple[bool, SessionApprovalModeState]:
        metadata_store = self._metadata_store
        with (
            metadata_store.read_item(session.session_id)
            if metadata_store is not None
            else nullcontext(SessionMetadata())
        ) as metadata:
            visible = metadata.archived_at is None and session.origin_kind not in {
                "inner_world",
                "scheduled_task",
            }
            return visible, self.approval_mode_state(session)

    @contextmanager
    def _mutation_owner(
        self, session_id: str, *, prepared: Literal["take", "append"] | None = None
    ) -> Iterator[_MutationOwner]:
        """One foreground writer, including handoff of a repaired lease to residency."""
        with serialized_session(session_id), ExitStack() as resources:
            state = self._runtime_states.get(session_id)
            if state is not None:
                validate = getattr(state.writer_lease, "validate", None)
                if callable(validate):
                    validate()
                if state.recovery_disposition in {
                    "corrupt_committed_history",
                    "incompatible_rollout_schema",
                }:
                    raise SessionCorruptError("会话历史未通过完整性校验")
            owner = _MutationOwner(state, None)
            borrowed = (
                resources.enter_context(self._preparation.writer_for_append(session_id))
                if state is None and prepared == "append"
                else None
            )
            if borrowed is not None:
                owner.prepared, owner.temporary = borrowed.session, borrowed.lease
                if borrowed.reacquired and owner.prepared is not None:
                    revalidate = getattr(self._store, "revalidate_execution_snapshot", None)
                    if not callable(revalidate) or not revalidate(owner.prepared):
                        owner.prepared = None
                        self._verified_mutation_version = None
            elif state is None:
                session = self._preparation.peek(session_id) if prepared else None
                if session is not None:
                    owner.temporary, current = self._preparation.acquire_for_execution(session)
                    if current:
                        owner.prepared = session
                else:
                    owner.temporary = self._preparation.acquire_for_mutation(session_id)
            try:
                yield owner
            finally:
                if borrowed is not None:
                    borrowed.lease = owner.temporary
                    borrowed.session = owner.prepared
                elif owner.temporary is not None:
                    owner.temporary.release()

    def _recover_tail(self, owner: _MutationOwner, session: Session) -> None:
        if owner.temporary is None:
            raise SessionCorruptError("运行中会话的写入边界已损坏")
        _, state = self._restore_runtime_state(session, owner.temporary, prepared_under_lease=True)
        self._runtime_states[session.session_id] = owner.state = state
        owner.temporary = None

    @contextmanager
    def mutation(
        self,
        session_id: str,
        *,
        expected_created_at: datetime | None = None,
        delivery: bool = False,
    ) -> Iterator[Session | None]:
        """Guard an idle or owner-authorized change. Never hold across a model request."""
        with self._verified_mutation(
            session_id, expected_created_at=expected_created_at, delivery=delivery, prepared="take"
        ) as owner:
            yield owner.session

    @contextmanager
    def _verified_mutation(
        self,
        session_id: str,
        *,
        expected_created_at: datetime | None,
        delivery: bool,
        prepared: Literal["take", "append"],
    ) -> Iterator[_MutationOwner]:
        with self._mutation_owner(session_id, prepared=prepared) as owner:
            if delivery:
                if self.is_archived(session_id):
                    raise AgentError("target_session_archived")
                if self.is_inner(session_id):
                    raise AgentError("target_session_read_only")
            if expected_created_at is not None:
                current = owner.session
                created_at = (
                    current.created_at
                    if current is not None
                    else self.reader.identity(session_id).created_at
                )
                if created_at != expected_created_at:
                    raise SessionWriterConflictError("会话已重建，旧操作不能继续")
            if owner.state is None:
                if owner.prepared is not None:
                    if owner.prepared.load_diagnostics.unhandled_tail_corruption:
                        self._recover_tail(owner, owner.prepared)
                else:
                    with self.reader.snapshot(session_id) as read:
                        torn = read.diagnostics.unhandled_tail_corruption
                        verify = (
                            self._verified_mutation_version != (session_id, read.source_version)
                            and read.has_rollout()
                        )
                    if torn or verify:
                        loaded = self._load_for_preparation(session_id, None)
                        if torn:
                            self._recover_tail(owner, loaded)
                        elif (
                            prepared == "append"
                            and loaded.execution_snapshot_digest is not None
                            and loaded.execution_snapshot_digest.startswith("edges-v1:")
                        ):
                            owner.prepared = loaded
            yield owner
            if owner.temporary is not None:
                self._remember_verified(session_id, owner.temporary)

    def _remember_verified(self, session_id: str, lease: SessionWriterLease) -> None:
        """Only reuse a version that still belongs to the verified writer."""
        try:
            validate = getattr(lease, "validate", None)
            if callable(validate):
                version = self.reader.version(session_id)
                validate()
                self._verified_mutation_version = (session_id, version)
        except Exception:
            self._verified_mutation_version = None
            logger.debug("unable to retain verified version sid=%s", session_id, exc_info=True)

    def _append_owned_event(self, owner: _MutationOwner, session_id: str, event: Event) -> None:
        resident = owner.session
        prepared = owner.prepared if resident is None else None
        version = prepared.loaded_source_version if prepared is not None else None
        append = getattr(self._store, "append_prepared_event", None)
        if prepared is not None and version is not None and callable(append):
            # The store observes both versions under the file lock of this exact fsync.
            committed = append(session_id, event, version)
            prepared.append(event)
            if committed is not None:
                prepared.loaded_source_version, prepared.execution_snapshot_digest = committed
        else:
            self._store.append_event(session_id, event)
            if resident is not None:
                resident.append(event)
            elif prepared is not None:
                # Stores without exact append evidence fall back to a fresh execution read.
                prepared.loaded_source_version = None

    def update_model_config(
        self,
        session_id: str,
        *,
        model: str | None,
        reasoning_preset: str | None,
        expected_created_at: datetime | None = None,
    ) -> ModelRuntimeConfig:
        """Persist next-turn settings without constructing or restoring a Conversation.

        The caller owns the session mutation reservation. A cold session also needs
        the cross-process writer lease; resident state already owns that lease.
        """
        with (
            self.foreground_execution(session_id),
            self._verified_mutation(
                session_id,
                expected_created_at=expected_created_at,
                delivery=expected_created_at is not None,
                prepared="append",
            ) as owner,
        ):
            session = owner.session or owner.prepared
            current = (
                session.current_model_config
                if session is not None
                else self.composer_session(session_id).current_model_config
            )
            target = validate_model_runtime_config(
                ModelRuntimeConfig(model or current.model_id, reasoning_preset)
                if reasoning_preset is not None
                else default_model_runtime_config(model or current.model_id)
            )
            if current == target:
                return current
            if self._llm_client_factory is None:
                raise AgentError("model configuration requires llm_client_factory")
            self._llm_client_factory(target)
            event = Event(
                type="model_config_change",
                uuid=str(uuid4()),
                ts=datetime.now(UTC),
                payload={
                    "from": {
                        "model": current.model_id,
                        "reasoningPreset": current.reasoning_preset,
                    },
                    "to": {"model": target.model_id, "reasoningPreset": target.reasoning_preset},
                },
            )
            self._append_owned_event(owner, session_id, event)
            if owner.state is not None:
                owner.state.responses_session.reset()
            return target

    def append_received_input(
        self,
        session_id: str,
        event: Event,
        *,
        require_new: bool = False,
        expected_created_at: datetime | None = None,
    ) -> Event:
        """Called by the session owner, or under the caller's idle mutation reservation."""
        if event.type != "user_input_received" or not event.meta.get("request_fingerprint"):
            raise ValueError("expected a fingerprinted human input")
        return self._append_input_fact(
            session_id, event, require_new=require_new, expected_created_at=expected_created_at
        )

    def append_applied_inputs(self, session_id: str, event: Event) -> Event:
        """Persist a model-bound batch only after all of its inputs have been received."""
        if event.type != "input_applied":
            raise ValueError("expected an input application checkpoint")
        return self._append_input_fact(session_id, event)

    def append_unbound_input_terminal(
        self, session_id: str, message_id: str, terminal: Event
    ) -> None:
        """Record the owner's outcome if its first receipt survived a failure before binding."""
        if terminal.type != "run_terminal":
            raise ValueError("expected a run terminal")
        run_id = terminal.meta["run_id"]
        with self._mutation_owner(session_id) as owner:
            with self.reader.input_snapshot(session_id) as read:
                if read.diagnostics.unhandled_tail_corruption:
                    raise SessionCorruptError("会话尾部需要恢复，暂时不能确认运行终态")
                receipt = read.event(message_id, active=False)
                if (
                    receipt is None
                    or receipt.type != "user_input_received"
                    or receipt.meta.get("run_id") != run_id
                    or receipt.meta.get("owner_runtime_instance_id")
                    != terminal.meta["owner_runtime_instance_id"]
                ):
                    raise AgentError("input_receipt_missing")
                previous = read.latest("run_terminal", run_id=run_id, active=False)
                version = read.source_version
            confirm_journal_version(self._store, session_id, version)
            if previous is None:
                self._store.append_event(session_id, terminal)
                if owner.session is not None:
                    owner.session.append(terminal)

    def _append_input_fact(
        self,
        session_id: str,
        event: Event,
        *,
        require_new: bool = False,
        expected_created_at: datetime | None = None,
    ) -> Event:
        from ..session_requests.errors import InputTargetChanged
        from ..session_requests.target import require_creation
        from .steering import platform_message_keys

        with self._mutation_owner(session_id, prepared="append") as owner:
            with ExitStack() as snapshots:
                read = snapshots.enter_context(self.reader.input_snapshot(session_id))
                source = event.meta.get("input_source") or {}
                desktop = source.get("desktop_input")
                expected = event.meta.get("input_session_created_at")
                if desktop is not None:
                    expected = desktop["target"].get("createdAt")
                if desktop is not None or expected is not None or expected_created_at is not None:
                    creation = datetime.fromisoformat(expected) if expected else expected_created_at
                    if creation is None or self.is_archived(session_id):
                        raise InputTargetChanged()
                    if expected_created_at is not None and creation != expected_created_at:
                        raise InputTargetChanged()
                    head = require_creation(read, session_id, creation)
                    if head.payload.get("origin_kind") == "inner_world":
                        raise InputTargetChanged()
                    event = dataclasses.replace(
                        event, meta={**event.meta, "input_session_created_at": head.ts.isoformat()}
                    )
                if read.diagnostics.unhandled_tail_corruption:
                    # Only the cold execution owner can recover a torn journal. Release
                    # the pinned read before writing, then derive receipt provenance
                    # from the repaired journal under the same writer lease.
                    snapshots.close()
                    self._recover_tail(
                        owner, owner.prepared or self._load_for_preparation(session_id, None)
                    )
                    read = snapshots.enter_context(self.reader.input_snapshot(session_id))
                existing = read.event(event.uuid, active=False)
                if existing is not None:
                    if (
                        existing.type == event.type
                        and existing.payload == event.payload
                        and (
                            event.type == "input_applied"
                            or all(
                                existing.meta.get(key) == event.meta.get(key)
                                for key in ("request_fingerprint", "input_source", "input_route")
                            )
                        )
                    ):
                        if existing.type == "user_input_received":
                            snapshots.close()
                            confirm_journal_version(self._store, session_id, read.source_version)
                            if require_new:
                                raise InputAlreadyReceivedError("input_already_received")
                        return existing
                    raise AgentError("input_identity_conflict")
                if event.type == "user_input_received":
                    if any(
                        read.received_input_by_source(key) for key in platform_message_keys(event)
                    ):
                        raise AgentError("input_source_conflict")
                    run_id = event.meta["run_id"]
                    starts_run = event.meta.get("input_starts_run", True) and (
                        read.latest("user_message", "user_input_received", run_id=run_id) is None
                    )
                    event = dataclasses.replace(
                        event,
                        meta={
                            **event.meta,
                            "previous_event_id": read.last_journal_id(),
                            "input_starts_run": starts_run,
                        },
                    )
                elif event.type == "input_applied":
                    ids = event.payload["message_ids"]
                    started = read.latest("run_started", run_id=event.meta["run_id"])
                    allowed = {event.meta["run_id"]}
                    if started is not None and isinstance(
                        source_run_id := started.payload.get("source_run_id"), str
                    ):
                        allowed.add(source_run_id)
                    for uid in ids:
                        receipt = read.event(uid)
                        if receipt is None or receipt.type != "user_input_received":
                            raise AgentError("input_receipt_missing")
                        if receipt.meta.get("run_id") not in allowed:
                            raise AgentError("input_run_mismatch")
                        if read.applied_checkpoint_id(uid) is not None:
                            raise AgentError("input_already_applied")
            self._append_owned_event(owner, session_id, event)
            return event

    def append_delivered_message(
        self,
        session_id: str,
        *,
        delivery_id: str,
        content: str,
        source_session_id: str,
        source_run_id: str,
        attachments: list[dict[str, Any]] | None = None,
        during_execution: bool = False,
        receipt_guard: Callable[[], AbstractContextManager[None]] = nullcontext,
    ) -> str:
        """Called under an idle reservation or by the active execution's writer."""
        with self.mutation(session_id, delivery=True) as session:
            events = delivered_message_events(
                delivery_id, content, source_session_id, source_run_id, attachments
            )
            trigger, message = events
            with self.reader.snapshot(session_id) as read:
                if read.diagnostics.unhandled_tail_corruption:
                    raise SessionCorruptError("目标会话历史需要恢复，暂不追加主动消息。")
                marker = read.event(trigger.uuid, active=False)
                existing = read.event(message.uuid, active=False)
                last_run = (
                    read.latest("run_started", "run_terminal", "run_error")
                    if not during_execution
                    else None
                )
                stopped_or_unfinished = last_run is not None and (
                    last_run.type != "run_terminal" or last_run.payload.get("status") != "completed"
                )
            for saved, expected in ((marker, trigger), (existing, message)):
                if saved and (
                    saved.type != expected.type
                    or saved.payload != expected.payload
                    or saved.meta.get("message_source") != expected.meta["message_source"]
                    or saved.meta.get("run_id") != expected.meta["run_id"]
                ):
                    raise AgentError("delivery_content_conflict")
            with receipt_guard():
                if existing:
                    if marker is None:
                        raise AgentError("delivery_source_missing")
                    return message.uuid
                if marker is not None:
                    events = [message]
                if (
                    during_execution
                    or stopped_or_unfinished
                    or (marker and marker.meta.get("deferred_delivery"))
                ):
                    events = [
                        dataclasses.replace(e, meta={**e.meta, "deferred_delivery": True})
                        for e in events
                    ]
                with session_mutation_context(origin="prepared_message"):
                    append_session_events(self._store, session_id, events)
                if session is not None:
                    for event in events:
                        session.append(event)
                    if not during_execution:
                        state = self._runtime_states[session_id]
                        try:
                            state.model_history.reconcile(session)
                        except HistoryRecoveryError as exc:
                            # The destination has already durably received the
                            # message. Keep the last good prefix; execution will
                            # revalidate the gap before its next model call.
                            logger.warning(
                                "delivery_history_pending session_id=%s reason=%s",
                                session_id,
                                exc.reason,
                            )
                        state.cache_epoch.advance("external_message")
                return message.uuid

    def append_external_event(
        self,
        session_id: str,
        event: Event,
        *,
        if_absent: bool = False,
        source_message_id: str | None = None,
        expected_created_at: datetime | None = None,
    ) -> None:
        """Commit a host observation and advance the resident session under one owner."""
        with self.mutation(session_id, expected_created_at=expected_created_at) as resident:
            if if_absent or source_message_id is not None:
                with self.reader.snapshot(session_id) as read:
                    if if_absent:
                        saved = read.event(event.uuid, active=False)
                        if saved is not None:
                            if saved.type != event.type:
                                raise AgentError("external_event_id_conflict")
                            return
                    # An image send may finish after a rewrite. Its original
                    # message must still belong to this journal, even if inactive.
                    if source_message_id is not None:
                        original = read.event(source_message_id, active=False)
                        if original is None or original.type != "assistant_message":
                            raise AgentError("delivery_source_missing")
            self._store.append_event(session_id, event)
            if resident is not None:
                resident.append(event)

    def list(
        self,
        *,
        archived: bool = False,
        query: str | None = None,
        include_scheduled: bool = False,
        navigation: bool = False,
    ) -> list[SessionSummary]:
        """列出会话摘要（按 ``updated_at`` 倒序）。

        Args:
            archived: ``False`` 返回普通列表，``True`` 返回已归档列表。
            query: 可选标题搜索。搜索在合成后的展示标题上执行。
        """
        metadata_for = None
        if self._metadata_store is not None:
            metadata_for = (
                self._metadata_store.navigation_metadata()
                if navigation
                else self._metadata_store.load_all().get
            )
        query_text = query.strip().casefold() if query else ""

        def project(summary: SessionSummary) -> SessionSummary | None:
            if summary.origin_kind == "inner_world":
                return None
            if not include_scheduled and summary.origin_kind == "scheduled_task":
                return None
            item = metadata_for(summary.session_id) if metadata_for is not None else None
            if item is not None:
                summary = dataclasses.replace(
                    summary,
                    title=item.display_title or summary.title,
                    archived_at=item.archived_at,
                    approval_mode=item.approval_mode,
                    approval_mode_version=item.approval_mode_version,
                )
            if (summary.archived_at is not None) != archived:
                return None
            if query_text and query_text not in summary.title.casefold():
                return None
            return summary

        if navigation:
            return navigation_summaries(self._store, project)
        return [row for item in self._store.list() if (row := project(item)) is not None]

    @serialized_mutation
    def rename(self, session_id: str, title: str) -> SessionSummary:
        """更新会话展示标题，不修改 JSONL 首行。"""
        normalized = title.strip()
        if not normalized:
            raise ValueError("title 不能为空")
        if len(normalized) > 80:
            raise ValueError("title 不能超过 80 个字符")
        check = self._metadata_change_check(session_id)
        if self._metadata_store is not None:
            self._metadata_store.set_display_title(session_id, normalized, check=check)
            if self.directory is not None:
                self.directory.committed(session_id)
        if self._session_change_broker is not None:
            self._session_change_broker.record_change(
                session_id, change_kind="metadata", origin="session_management"
            )
        return self._summary(session_id)

    def is_archived(self, session_id: str) -> bool:
        return (
            self._metadata_store is not None
            and self._metadata_store.get(session_id).archived_at is not None
        )

    @serialized_mutation
    def archive(self, session_id: str) -> SessionSummary:
        """归档会话。"""
        check = self._metadata_change_check(session_id)
        if self._metadata_store is not None:
            self._metadata_store.set_archived_at(session_id, datetime.now(UTC), check=check)
            if self.directory is not None:
                self.directory.committed(session_id)
        self._preparation.cancel(session_id)
        state = self._runtime_states.get(session_id)
        if state is not None:
            state.retire_on_idle = True
        if self._session_change_broker is not None:
            self._session_change_broker.record_change(
                session_id, change_kind="archived", origin="session_management"
            )
        return self._summary(session_id)

    @serialized_mutation
    def unarchive(self, session_id: str) -> SessionSummary:
        """取消归档会话。"""
        check = self._metadata_change_check(session_id)
        if self._metadata_store is not None:
            self._metadata_store.set_archived_at(session_id, None, check=check)
            if self.directory is not None:
                self.directory.committed(session_id)
        state = self._runtime_states.get(session_id)
        if state is not None:
            state.retire_on_idle = False
        if self._session_change_broker is not None:
            self._session_change_broker.record_change(
                session_id, change_kind="unarchived", origin="session_management"
            )
        return self._summary(session_id)

    def _metadata_change_check(self, session_id: str) -> Callable[[], None]:
        original = self.reader.identity(session_id)
        if self.directory is not None:
            self.directory.before_write(session_id)

        def check() -> None:
            if self.deletions.journal.blocks_creation(session_id):
                raise SessionWriterConflictError("会话正在删除，请刷新后重试")
            current = self.reader.identity(session_id)
            if (
                current.created_at != original.created_at
                or current.source_version[:2] != original.source_version[:2]
            ):
                raise SessionWriterConflictError("会话已被替换，请刷新后重试")

        return check

    def reserve_delete_selection(
        self,
        operation_id: str,
        targets: builtins.list[DeleteTarget],
    ) -> dict[str, SessionMetadata]:
        metadata = self._metadata_store
        with metadata.mutation_lock() if metadata else nullcontext():
            self.deletions.journal.reserve_selection(operation_id)
            return metadata.get_many(t.session_id for t in targets) if metadata else {}

    @property
    def deletions(self) -> SessionDeletions:
        base_dir = getattr(self._store, "base_dir", None)
        if base_dir is None:
            raise SessionPersistError("会话存储不支持持久删除记录")
        return SessionDeletions(self, DeletionJournal(base_dir))

    def delete(self, session_id: str) -> None:
        """Permanently delete this session, retaining a durable cleanup receipt."""
        self.deletions.run("single", session_id)

    @contextmanager
    def deletion_writer(self, session_id: str) -> Iterator[SessionWriterLease]:
        with self._mutation_owner(session_id) as owner:
            lease = owner.state.writer_lease if owner.state is not None else owner.temporary
            assert lease is not None
            yield lease

    @serialized_mutation
    def _delete_body(
        self,
        session_id: str,
        operation: DeleteOperation,
        target: DeleteTarget,
        lease: SessionWriterLease,
    ) -> None:
        service = self.deletions
        journal = service.journal
        operation_id = operation.operation_id
        workspaces = self._workspace_manager
        started = False
        try:
            with (
                workspaces.deleting_session(
                    session_id,
                    session_exists=lambda: self._store.exists(session_id),
                    grant_for_cleanup=self._workspace_recovery.grant_for_cleanup
                    if self._workspace_recovery is not None
                    else None,
                )
                if workspaces is not None
                else nullcontext()
            ):
                validate = getattr(lease, "validate", None)
                if callable(validate):
                    validate()
                service.verify_identity(target)
                journal.set_phase(operation_id, session_id, "started")
                started = True
                if "memory" in operation.steps:
                    if self._memory_sources is None:
                        raise DeletionPendingError("记忆库暂不可用")
                    self._memory_sources.prepare_session_delete(
                        session_id, operation_id, target.created_at
                    )
                self._store.delete(session_id)
        except Exception:
            # A store subscriber or workspace finalizer can fail *after* unlink.
            # Only a verified original allows us to release its memory fence.
            if not started:
                raise
            if self._store.exists(session_id):
                service.verify_identity(target)
                self.abort_delete_memory(operation, session_id)
                journal.set_phase(operation_id, session_id, "selected")
            else:
                self._release_deleted_runtime(session_id, lease)
            raise
        self._release_deleted_runtime(session_id, lease)
        journal.set_phase(operation_id, session_id, "deleted")

    def _release_deleted_runtime(self, session_id: str, lease: SessionWriterLease) -> None:
        state = self._runtime_states.pop(session_id, None)
        if state is None:
            lease.release()
        else:
            state.release()

    def abort_delete_memory(self, operation: DeleteOperation, session_id: str) -> None:
        if "memory" in operation.steps:
            if self._memory_sources is None:
                raise DeletionPendingError("记忆库暂不可用")
            self._memory_sources.abort_session_delete(session_id, operation.operation_id)

    def deletion_cleanup_steps(self) -> CleanupSteps:
        steps: CleanupSteps = {}
        if self._memory_sources is not None:
            steps["memory"] = self._memory_sources.finish_session_delete
        cleanup = getattr(self._store, "retry_deleted_projections", None)
        if cleanup is not None:
            steps["session_projections"] = lambda sid, _: cleanup(sid)
        steps["writer_lease"] = lambda sid, _: delete_session_writer_lease(self._store, sid)
        if metadata := self._metadata_store:
            steps["session_metadata"] = lambda sid, _: metadata.delete(sid)
        if evidence := self._tool_execution_evidence_store:
            steps["tool_evidence"] = lambda sid, _: evidence.delete_session(sid)
        return steps

    def resolve_workspace_cleanup(
        self, session_id: str, case_id: str, *, action: Literal["retain", "retry_cleanup"]
    ) -> dict[str, object]:
        """Caller reserves the idle turn. Keep the host-selected session stable throughout."""
        manager = self._workspace_manager
        if manager is None:
            raise WorkspaceConflict("workspace_state_unavailable")
        state = self._runtime_states.get(session_id)
        lease = state.writer_lease if state else None
        if action == "retain" and lease is None:
            lease = acquire_session_writer_lease(self._store, session_id)

        def exists(sid: str) -> bool:
            if sid != session_id:
                raise WorkspaceConflict("workspace_scope_mismatch")
            if self._store.exists(sid):
                session_reader(self._store).identity(sid)
                return True
            if state is not None:
                raise WorkspaceConflict("workspace_session_changed")
            return False

        try:
            with session_cleanup_guard(self._store, session_id):
                validate = getattr(lease, "validate", None)
                if validate is not None:
                    validate()
                return resolve_cleanup(
                    manager,
                    case_id,
                    action=action,
                    session_exists=exists,
                    session_ids=(session_id,),
                )
        finally:
            if lease is not None and state is None:
                lease.release()

    def workspace_cleanup_status(self, session_id: str) -> dict[str, object]:
        """Reconcile retained facts and report the outcome without starting cleanup."""
        if self._workspace_manager is None:
            return {"status": "not_managed"}
        try:
            if self._workspace_recovery is not None:
                self._workspace_recovery.reconcile_cleanup(session_id)
            return self._workspace_manager.store.cleanup_status(workspace_name(session_id)) or {
                "status": "not_requested"
            }
        except WorkspaceConflict as exc:
            if exc.code != "workspace_state_unavailable":
                raise
            return {"status": "unavailable", "error": exc.code}

    def delete_archived(
        self,
        *,
        query: str | None = None,
        reserve: Callable[[str], None] | None = None,
    ) -> builtins.list[str]:
        """固定归档删除范围。调用方持有各会话的操作锁，直到删除和关联清理结束。"""
        operation = self.deletions.run(
            "archived", (query or "").strip().casefold(), reserve=reserve
        )
        return [target.session_id for target in operation.targets]

    def latest(self) -> Session | None:
        """最近活跃会话的执行投影；无会话则 ``None``。

        Note:
            CLI 的 ``--resume`` 默认值用，流式验证历史并恢复当前模型状态。
            列表展示场景请用 :meth:`list`（O(1) per 文件）。
        """
        if self.directory is not None:
            sid = self.directory.latest_non_scheduled_id()
            if sid is not None and self.reader.identity(sid).origin_kind != "scheduled_task":
                return self.open_for_execution(sid)
            return None
        for summary in self._store.list():
            if summary.origin_kind != "scheduled_task":
                return self.open_for_execution(summary.session_id)
        return None

    def _summary(self, session_id: str) -> SessionSummary:
        return self._apply_metadata(session_reader(self._store).summary(session_id))

    def _apply_metadata(self, summary: SessionSummary) -> SessionSummary:
        if self._metadata_store is None:
            return summary
        metadata = self._metadata_store.get(summary.session_id)
        title = metadata.display_title or summary.title
        return dataclasses.replace(
            summary,
            title=title,
            archived_at=metadata.archived_at,
            approval_mode=metadata.approval_mode,
            approval_mode_version=metadata.approval_mode_version,
        )

    # ----- 装配 Conversation -----

    @serialized_binding
    def start_conversation(
        self,
        session: Session,
        *,
        tool_hook_invoker: ToolHookInvoker | None = None,
        tool_pre_hook: PreToolHook | None = None,
        tool_post_hook: PostToolHook | None = None,
        tool_run_policy: ToolRunPolicy | None = None,
        tool_run_context_factory: Callable[[str], ToolRunContext] | None = None,
        post_turn_external: bool = False,
        cancel_check: CancelCheck = None,
        allow_inner: bool = False,
    ) -> Conversation:
        """根据 ``session.current_persona_id / current_model`` 装配 :class:`Conversation`。

        Args:
            session: 目标 session（用 :meth:`create` 或 :meth:`open` 拿到）。
            tool_hook_invoker: 014 起新增；非 ``None`` 时 :meth:`Conversation._invoke_tool_safely`
                会把 tool 调用路由到 invoker（让 PreToolUse / PostToolUse hook 介入）。
                默认 ``None`` 保留 002~013 行为。
            post_turn_external: 014 起新增；``True`` 时 :meth:`Conversation.stream`
                finally 块不再调硬编码的 ``_observe_turn``——由外部（``AgentRuntime``
                的默认 PostTurn hook）接管 ``memory.observe``。默认 ``False`` 保留
                002~013 行为。

        Returns:
            完全装配好的 Conversation 实例，可直接调用 ``send`` / ``stream`` /
            ``switch_persona`` / ``switch_model``。

        Raises:
            AgentError: ``llm_client_factory`` / ``prompt_builder_factory`` /
                ``context_manager_factory`` 任一未注入。
            LLMAuthError / ValueError: ``llm_client_factory`` 抛出。
            PersonaNotFoundError: 当前 persona id（或老 session name fallback）
                在 catalog 找不到。
        """
        check_cancel(cancel_check)
        if session.origin_kind == "inner_world" and not allow_inner:
            raise AgentError("内心活动会话只读，不能通过普通会话入口执行。")
        state = self._runtime_states.get(session.session_id)
        if state is not None:
            current = self.open_for_execution(session.session_id, cancel_check=cancel_check)
            if current.created_at != session.created_at:
                raise SessionWriterConflictError("会话已被替换，不能使用旧会话")
            session = current
        if (
            self._llm_client_factory is None
            or self._prompt_builder_factory is None
            or self._context_manager_factory is None
        ):
            raise AgentError(
                "start_conversation 需要 llm_client_factory / prompt_builder_factory / "
                "context_manager_factory 全部注入；当前 SessionManager 未配置完整。"
            )
        from ..conversation import Conversation  # 避免顶层循环 import
        from ..personas import PersonaCatalog  # 同上

        opened_here = session.session_id not in self._runtime_states
        runtime_state = self._runtime_states.get(session.session_id)
        if runtime_state is None:
            writer_lease, prepared_under_lease = self._preparation.acquire_for_execution(session)
            try:
                session, runtime_state = self._restore_runtime_state(
                    session,
                    writer_lease,
                    cancel_check=cancel_check,
                    prepared_under_lease=prepared_under_lease,
                )
                check_cancel(cancel_check)
                validate = getattr(writer_lease, "validate", None)
                if callable(validate):
                    validate()
            except BaseException:
                writer_lease.release()
                raise
        else:
            session = runtime_state.rollout_recorder.session
        try:
            catalog = PersonaCatalog()

            # 解析当前 persona id：优先 session.current_persona_id；老 session（None）
            # fallback：按 current_persona_name 查 user 优先
            persona_id = session.current_persona_id
            if persona_id is None:
                from ..errors import PersonaNotFoundError

                try:
                    info = catalog.find_by_name(session.current_persona_name)
                    persona_id = info.id
                except PersonaNotFoundError:
                    # 老 session 引用的 persona 已不存在 → fallback 到 builtin default
                    import warnings

                    from ..personas import BUILTIN_DEFAULT_PERSONA_ID

                    warnings.warn(
                        f"老 session 引用的 persona name "
                        f"{session.current_persona_name!r} 在 catalog 找不到；"
                        f"fallback 到 builtin default",
                        stacklevel=2,
                    )
                    persona_id = BUILTIN_DEFAULT_PERSONA_ID

            check_cancel(cancel_check)
            llm_client = self._llm_client_factory(session.current_model_config)

            # 007 起：把 factory 包一层，让返回的 PromptBuilder 实例绑当前 session。
            # 动态 channel 已移出稳定 system prompt，但自定义 builder 仍可能依赖
            # ``with_session``，因此保留兼容绑定。
            base_factory = self._prompt_builder_factory

            def _session_aware_factory(pid: str) -> PromptBuilder:
                builder = base_factory(pid)
                with_session = getattr(builder, "with_session", None)
                if callable(with_session):
                    bound: PromptBuilder = with_session(session)
                    return bound
                return builder

            def receive_owned_input(sid: str, event: Event) -> Event:
                with serialized_session(sid):
                    if self._runtime_states.get(sid) is not runtime_state:
                        raise SessionWriterConflictError("会话执行者已变化")
                    return self.append_received_input(sid, event)

            prompt_builder = _session_aware_factory(persona_id)
            check_cancel(cancel_check)
            conversation = Conversation(
                session=session,
                store=runtime_state.rollout_recorder.store,
                llm_client=llm_client,
                context_manager=runtime_state.context_manager,
                prompt_builder=prompt_builder,
                llm_client_factory=self._llm_client_factory,
                prompt_builder_factory=_session_aware_factory,
                catalog=catalog,
                memory=self._memory,
                source_operations=self._source_operations,
                tool_registry=self._tool_registry,
                tool_hook_invoker=tool_hook_invoker,
                tool_pre_hook=tool_pre_hook,
                tool_post_hook=tool_post_hook,
                tool_run_policy=tool_run_policy,
                tool_run_context_factory=tool_run_context_factory,
                post_turn_external=post_turn_external,
                message_renderer=self._message_renderer,
                message_budget_renderer=self._message_budget_renderer,
                message_projector=self._message_projector,
                session_file_service=self._session_file_service,
                skill_service=self._skill_service,
                append_received_input=receive_owned_input,
                session_model_history=runtime_state.model_history,
                session_model_context=runtime_state.model_context,
                responses_session=runtime_state.responses_session,
                prompt_cache_trace_tracker=runtime_state.prompt_cache_trace_tracker,
                cache_epoch=runtime_state.cache_epoch,
                rollout_recorder=runtime_state.rollout_recorder,
                time_provider=self._time_provider,
                approval_mode_provider=lambda: self.approval_mode_state(session),
                tool_execution_evidence_store=self._tool_execution_evidence_store,
            )
            check_cancel(cancel_check)
        except BaseException:
            if opened_here:
                runtime_state.release()
            raise
        self._runtime_states[session.session_id] = runtime_state
        return conversation

    def _restore_runtime_state(
        self,
        session: Session,
        writer_lease: SessionWriterLease,
        *,
        cancel_check: CancelCheck = None,
        prepared_under_lease: bool = False,
    ) -> tuple[Session, _SessionRuntimeState]:
        context_manager_factory = self._context_manager_factory
        check_cancel(cancel_check)
        self._reconcile_edit_memory(session.session_id)
        if context_manager_factory is None:  # guarded by start_conversation
            raise AgentError("context_manager_factory 未配置")
        can_reuse = getattr(self._store, "can_reuse_loaded", None)
        revalidate_snapshot = getattr(self._store, "revalidate_execution_snapshot", None)
        source_unchanged = not callable(can_reuse) or can_reuse(session)
        if source_unchanged and not prepared_under_lease and callable(revalidate_snapshot):
            source_unchanged = revalidate_snapshot(session, cancel_check=cancel_check)
        if not source_unchanged:
            # Opening may precede the writer lease. Revalidate every cold source,
            # including conversations with no tool transactions to reconcile.
            current = self.open_for_execution(session.session_id, cancel_check=cancel_check)
            if current.created_at != session.created_at:
                raise SessionWriterConflictError("会话已被替换，不能使用旧会话")
            session = current
        if session.restored_rollout is None:
            session.restored_rollout = restore_rollout(session, cancel_check=cancel_check)
        if session.restored_rollout.disposition in {
            "corrupt_committed_history",
            "incompatible_rollout_schema",
        }:
            # Even transaction reconciliation can append events. Reject a broken
            # journal before invoking any writer, not just before the model call.
            raise SessionCorruptError(
                f"会话 {session.session_id} 的历史未通过完整性校验，"
                f"无法建立可写 runtime: {session.restored_rollout.reason}"
            )
        if session.restored_rollout.runtime_blocked and not (
            session.restored_rollout.reason == "unverified_response"
            and self._transaction_reconciler is not None
            and session.has_unresolved_tool_transactions()
        ):
            raise HistoryRecoveryError(session.restored_rollout.reason)
        if is_expanded_delivery(session, session.restored_rollout.commit):
            raise HistoryRecoveryError("expanded_delivery")
        # Reconciliation may append tool results or terminals. Establish the
        # recovery segment before giving any writer access to a truncated journal.
        tail_restore = None
        recovery_recorder = None
        if session.restored_rollout.disposition == "truncated_tail":
            tail_restore = session.restored_rollout
            recovery_recorder = SessionRolloutRecorder(
                store=self._store,
                session=session,
                restored=tail_restore.commit,
                recovery_reason=tail_restore.reason,
                starts_after_corruption=True,
            )
            session.load_diagnostics = dataclasses.replace(
                session.load_diagnostics, unhandled_tail_corruption=False
            )
        if (
            self._transaction_reconciler is not None
            and self._transaction_reconciler.needs_reconciliation(session, cancel_check)
        ):
            session = self._transaction_reconciler.reconcile_session(
                session.session_id, cancel_check=cancel_check, loaded_session=session
            ).session
        check_cancel(cancel_check)
        restored = tail_restore or session.restored_rollout
        session.restored_rollout = None
        if restored is None:
            restored = restore_rollout(session, cancel_check=cancel_check)
        elif restored.disposition not in {
            "incompatible_rollout_schema",
            "corrupt_committed_history",
        }:
            restored = finish_rollout_restore(session, restored.commit, cancel_check=cancel_check)
            if tail_restore is not None and not restored.runtime_blocked:
                # The reconciler may have closed an orphaned transaction after
                # fencing the torn tail. Keep its verified suffix, but never
                # carry forward the previous provider's exact continuation.
                restored = dataclasses.replace(tail_restore, history=restored.history)
        check_cancel(cancel_check)
        if restored.disposition in {
            "corrupt_committed_history",
            "incompatible_rollout_schema",
        }:
            raise SessionCorruptError(
                f"会话 {session.session_id} 的历史未通过完整性校验，"
                f"无法建立可写 runtime: {restored.reason}"
            )
        if restored.runtime_blocked:
            raise HistoryRecoveryError(restored.reason)
        bind_projection = getattr(self._store, "bind_execution_projection", None)
        if callable(bind_projection):
            bind_projection(session)
        trace_tracker = PromptCacheTraceTracker()
        if restored.commit is not None and restored.commit.cache_diagnostics is not None:
            cache_diagnostics = restored.commit.cache_diagnostics
            finished_at = cache_diagnostics.get("finished_at_unix_ms")
            trace_tracker.restore(
                cache_diagnostics,
                finished_at_unix_ms=(finished_at if isinstance(finished_at, int) else 0),
            )
        if (
            restored.exact_continuation_candidate
            and restored.commit is not None
            and restored.commit.final_wire_witness is not None
        ):
            trace_tracker.restore_committed_witness(
                restored.commit.final_wire_witness,
                restored.commit.cache_diagnostics or {},
                inner_world=session.origin_kind == "inner_world",
            )
        recorder = recovery_recorder or SessionRolloutRecorder(
            store=self._store,
            session=session,
            restored=restored.commit,
            recovery_reason=restored.reason,
        )
        recorder.session = session
        recorder.store = ExecutionWriter(self._store, session.session_id, writer_lease)
        recovery_disposition = restored.disposition
        if restored.migration_required:
            recorder.commit_legacy_migration(
                history=restored.history,
                model_context=restored.model_context,
                cache_epoch=restored.cache_epoch,
            )
            recovery_disposition = "legacy_migrated"
        migrate_on_bind(self._store, recorder, restored, writer_lease, cancel_check)
        restored.cache_epoch.recovery_disposition = recovery_disposition
        restored.cache_epoch.exact_continuation_candidate = restored.exact_continuation_candidate
        return session, _SessionRuntimeState(
            model_history=restored.history,
            model_context=restored.model_context,
            context_manager=context_manager_factory(),
            prompt_cache_trace_tracker=trace_tracker,
            cache_epoch=restored.cache_epoch,
            rollout_recorder=recorder,
            writer_lease=writer_lease,
            recovery_disposition=recovery_disposition,
            exact_continuation_candidate=restored.exact_continuation_candidate,
            runtime_instance_id=self._runtime_instance_id,
            runtime_start_reason=self._runtime_start_reason,
        )
