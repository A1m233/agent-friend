"""Session-bound Conversation API and its long-lived configuration."""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from llm_providers import (
    LanguageModel,
    LanguageModelFactory,
    ModelRuntimeConfig,
    default_model_runtime_config,
    validate_model_runtime_config,
)
from memory import (
    Memory,
    MemoryContext,
)

from .approvals.models import SessionApprovalModeState
from .attachments import AttachmentRef
from .context import (
    ContextManager,
)
from .conversation_events import (
    ConversationEvent,
    TextDelta,
    TurnDone,
)
from .errors import AgentError
from .latency import (
    RunLatencyContext,
    VoiceLatencyContext,
)
from .message_references import (
    QuotedTextReference,
)
from .messages import Message
from .personas import PersonaCatalog
from .prompt_cache_trace import (
    PromptCacheTraceTracker,
)
from .prompts import PromptBuilder
from .sessions import (
    Event,
    Session,
    SessionCacheEpoch,
    SessionModelContext,
    SessionModelHistory,
    SessionRolloutRecorder,
    SessionStore,
    ToolExecutionEvidenceStore,
)
from .sessions.events import run_terminal_event
from .sessions.mutations import append_to_session
from .skills import (
    SkillCatalogService,
    SkillSelection,
    SkillTurnSnapshot,
)
from .system_prompt.sections import PromptChannel
from .system_prompt.surfaces import (
    InteractionSurfaceId,
)
from .time_provider import SystemTimeProvider, TimeProvider
from .tool_runtime import (
    ToolBatchExecutor,
    ToolRunContext,
    ToolRunPolicy,
)
from .tools import ToolRegistry, ToolResult

if TYPE_CHECKING:
    from llm_providers.responses.session import ResponsesSession

    from memory import MemorySourceOperations

    from .runtime.steering import RunInputBuffer
    from .session_files.service import SessionFileService

    PromptBuilderFactory = Callable[[str], PromptBuilder]
from .conversation_engine.execution import Execution
from .conversation_engine.run import RunScope
from .conversation_engine.skills import SkillIntent
from .conversation_engine.usage import SessionMeasurements, Usage

logger = logging.getLogger("agent.conversation")


ToolHookInvoker = Callable[[str, dict[str, Any], Callable[[], ToolResult]], ToolResult]


PreToolHook = Callable[[str, dict[str, Any]], ToolResult | None]


PostToolHook = Callable[[str, dict[str, Any], ToolResult], None]


MessageRenderer = Callable[[Message, LanguageModel], dict[str, Any]]


MessageProjector = Callable[[Message], Message]


MAX_TOOL_TURNS_DEFAULT = 5


def _resolve_tool_run_policy() -> ToolRunPolicy:
    """Resolve optional process defaults without inventing task-length limits."""

    def optional_int(name: str) -> int | None:
        raw_value = os.environ.get(name)
        if raw_value is None or not raw_value.strip():
            return None
        try:
            value = int(raw_value)
        except ValueError:
            logger.warning("忽略无效的 %s=%r", name, raw_value)
            return None
        if value <= 0:
            logger.warning("忽略非正数的 %s=%r", name, raw_value)
            return None
        return value

    def optional_float(name: str) -> float | None:
        raw_value = os.environ.get(name)
        if raw_value is None or not raw_value.strip():
            return None
        try:
            value = float(raw_value)
        except ValueError:
            logger.warning("忽略无效的 %s=%r", name, raw_value)
            return None
        if not math.isfinite(value) or value <= 0:
            logger.warning("忽略非正数的 %s=%r", name, raw_value)
            return None
        return value

    max_continuations = optional_int("AGENT_TOOL_MAX_MODEL_CONTINUATIONS")
    legacy = optional_int("AGENT_MAX_TOOL_TURNS")
    if max_continuations is None and legacy is not None:
        logger.warning("AGENT_MAX_TOOL_TURNS 已弃用，请改用 AGENT_TOOL_MAX_MODEL_CONTINUATIONS")
        max_continuations = legacy
    return ToolRunPolicy(
        max_model_continuations=max_continuations,
        max_total_tool_calls=optional_int("AGENT_TOOL_MAX_TOTAL_CALLS"),
        max_elapsed_seconds=optional_float("AGENT_TOOL_MAX_ELAPSED_SECONDS"),
        default_tool_timeout_seconds=optional_float("AGENT_TOOL_DEFAULT_TIMEOUT_SECONDS") or 60.0,
        max_parallel_read_tools=optional_int("AGENT_TOOL_MAX_PARALLEL_READS") or 4,
        no_progress_advisory_threshold=optional_int("AGENT_TOOL_NO_PROGRESS_LIMIT") or 3,
    )


class Conversation:
    """绑定 :class:`Session` 的对话执行器。

    Args:
        session: 已加载或新建的会话。历史从 ``session.events`` 派生。
        store: 持久化实现，每次 send / stream / switch_* 都会写盘。
        llm_client: 当前激活 model 对应的 :class:`LanguageModel`。
        context_manager: 上下文管理策略，如 :class:`agent.NaiveContextManager`。
        prompt_builder: 当前激活 persona 对应的 :class:`PromptBuilder`。
            **构造时立刻 build 一次**并缓存；切换 persona 时会通过工厂重建。
        llm_client_factory: 接 model 名 → :class:`LanguageModel`，用于 :meth:`switch_model`。
            未注入时调 :meth:`switch_model` 会抛 :class:`AgentError`。
        prompt_builder_factory: 接 **persona_id** → :class:`PromptBuilder`，用于
            :meth:`switch_persona`。未注入时调 :meth:`switch_persona` 会抛 :class:`AgentError`。
        catalog: 用于 ``switch_persona`` 时通过 id 反查 name 写双字段事件 hint。
            ``None`` 时新建一个默认的（孵化期接受）。
        memory: 可选的 :class:`memory.Memory` 实现，阶段 1 不传（占位）。
        tool_run_context_factory: 每 turn 创建可信运行时快照的工厂；默认读取本地
            aware 当前时间。测试可注入固定时钟，模型上下文和隐藏工具参数共用产物。

    Note:
        典型构造方式是用 :meth:`SessionManager.start_conversation` 装配，
        手工构造仅用于测试。
    """

    def __init__(
        self,
        session: Session,
        store: SessionStore,
        llm_client: LanguageModel,
        context_manager: ContextManager,
        prompt_builder: PromptBuilder,
        llm_client_factory: LanguageModelFactory | None = None,
        prompt_builder_factory: PromptBuilderFactory | None = None,
        catalog: PersonaCatalog | None = None,
        memory: Memory | None = None,
        tool_registry: ToolRegistry | None = None,
        tool_hook_invoker: ToolHookInvoker | None = None,
        tool_pre_hook: PreToolHook | None = None,
        tool_post_hook: PostToolHook | None = None,
        tool_run_policy: ToolRunPolicy | None = None,
        post_turn_external: bool = False,
        message_renderer: MessageRenderer | None = None,
        message_projector: MessageProjector | None = None,
        session_file_service: SessionFileService | None = None,
        tool_run_context_factory: Callable[[str], ToolRunContext] | None = None,
        skill_service: SkillCatalogService | None = None,
        append_received_input: Callable[[str, Event], Event] | None = None,
        session_model_history: SessionModelHistory | None = None,
        session_model_context: SessionModelContext | None = None,
        prompt_cache_trace_tracker: PromptCacheTraceTracker | None = None,
        cache_epoch: SessionCacheEpoch | None = None,
        rollout_recorder: SessionRolloutRecorder | None = None,
        time_provider: TimeProvider | None = None,
        approval_mode_provider: Callable[[], SessionApprovalModeState] | None = None,
        tool_execution_evidence_store: ToolExecutionEvidenceStore | None = None,
        message_budget_renderer: MessageRenderer | None = None,
        source_operations: MemorySourceOperations | None = None,
        responses_session: ResponsesSession | None = None,
    ):
        session.use_committed_history()
        self._session = session
        self._store = store
        self._append_received_input = append_received_input
        self._llm_client = llm_client
        self.model_guard: Callable[[LanguageModel], LanguageModel] | None = None
        self._context_manager = context_manager
        self._prompt_builder = prompt_builder
        self._llm_client_factory = llm_client_factory
        self._prompt_builder_factory = prompt_builder_factory
        self._catalog = catalog or PersonaCatalog()
        self._memory = memory
        self._source_operations = source_operations
        self._responses_session = responses_session
        self._tool_registry = tool_registry
        # 014: tool hook 与 PostTurn 外接（由 AgentRuntime 装配时打开）
        self._tool_hook_invoker = tool_hook_invoker
        self._tool_pre_hook = tool_pre_hook
        self._tool_post_hook = tool_post_hook
        self._post_turn_external = post_turn_external
        self._message_renderer = message_renderer
        self._message_budget_renderer = message_budget_renderer
        self._generated_image_store = session_file_service.assets if session_file_service else None
        from .attachments.input_projection import project_file_message
        from .session_files.inputs import SessionFileInputs

        self._session_file_inputs = (
            SessionFileInputs(session_file_service, session.session_id)
            if session_file_service
            else None
        )
        self._message_projector = (
            self._session_file_inputs.project
            if self._session_file_inputs
            else message_projector or project_file_message
        )
        self._time_provider = time_provider or SystemTimeProvider()
        self._tool_run_context_factory = tool_run_context_factory or (
            lambda user_input: ToolRunContext.create(
                user_input,
                time_provider=self._time_provider,
            )
        )
        self._skill_service = skill_service
        self.skill_intent = SkillIntent(session, skill_service)
        self._session_model_history = session_model_history or SessionModelHistory.from_session(
            session
        )
        self._session_model_context = session_model_context or SessionModelContext()
        self._approval_mode_provider = approval_mode_provider
        self._tool_execution_evidence_store = tool_execution_evidence_store
        self._tool_run_policy = tool_run_policy or _resolve_tool_run_policy()
        self._tool_batch_executor = ToolBatchExecutor(self._tool_run_policy.max_parallel_read_tools)
        self._run_usage_callback: Callable[[TurnDone], None] | None = None
        # Last observed session measurements survive direct calls.
        self._prompt_cache_trace_tracker = prompt_cache_trace_tracker or PromptCacheTraceTracker()
        self._cache_epoch = cache_epoch or SessionCacheEpoch()
        self._rollout_recorder = rollout_recorder
        self._run_latency_context: RunLatencyContext | None = None
        self._input_accepted_callback: Callable[[], None] | None = None
        self._control_event_callback: Callable[[ConversationEvent], None] | None = None
        self._voice_latency_context: VoiceLatencyContext | None = None
        self._voice_latency_short_reply_hint = ""
        self._voice_latency_llm_overrides: dict[str, Any] = {}
        self._voice_latency_disable_tools = False
        self._runtime_instance_id = ""
        self._runtime_start_reason = "direct_start"
        self.run_instruction = ""  # Host-owned instruction for this prepared Conversation only.
        # 007 起 ``_system_prompt`` 不再缓存；通道由本轮 override 优先决定。
        # ``__init__`` 时仍 build 一次做客户端预检（persona 不存在等错误尽早暴露）。
        prompt_builder.build()
        self.measurements = SessionMeasurements()
        Usage(self, RunScope(self)).restore_context_usage()

    def set_voice_latency_context(
        self,
        context: VoiceLatencyContext | None,
        *,
        short_reply_hint: str = "",
        llm_overrides: dict[str, Any] | None = None,
        disable_tools: bool = False,
    ) -> None:
        """Attach optional per-round voice latency context.

        Non-voice callers never set this, so the existing text / AG-UI paths do
        not emit voice latency logs.
        """
        self._voice_latency_context = context
        self._voice_latency_short_reply_hint = short_reply_hint if context is not None else ""
        self._voice_latency_llm_overrides = dict(llm_overrides or {}) if context is not None else {}
        self._voice_latency_disable_tools = disable_tools if context is not None else False

    def set_run_latency_context(self, context: RunLatencyContext | None) -> None:
        """Attach the runtime-owned, content-free timeline for the active run."""
        self._run_latency_context = context

    def set_run_usage_callback(self, callback: Callable[[TurnDone], None] | None) -> None:
        """Retain execution counts even when cancellation prevents a TurnDone event."""
        self._run_usage_callback = callback

    def set_input_accepted_callback(self, callback: Callable[[], None] | None) -> None:
        """Report durable input acceptance independently of run admission."""
        self._input_accepted_callback = callback

    def set_control_event_callback(
        self, callback: Callable[[ConversationEvent], None] | None
    ) -> None:
        self._control_event_callback = callback

    def set_runtime_identity(self, runtime_instance_id: str, start_reason: str) -> None:
        """Bind content-free process ownership for durable recovery metadata."""

        self._runtime_instance_id = runtime_instance_id
        self._runtime_start_reason = start_reason

    @property
    def session(self) -> Session:
        """绑定的会话实例（只读引用，请勿直接修改 events）。"""
        return self._session

    @property
    def cache_epoch_diagnostics(self) -> dict[str, object]:
        return {
            "generation": self._cache_epoch.generation,
            "epoch_id": self._cache_epoch.epoch_id,
            "reason": self._cache_epoch.reason,
            "recovery_disposition": self._cache_epoch.recovery_disposition,
            "runtime_start_reason": self._runtime_start_reason,
            "exact_process_continuation": self._cache_epoch.exact_continuation_candidate,
        }

    @property
    def history(self) -> list[Message]:
        """对话历史的只读视图，从 :attr:`Session.messages` 派生。

        每次访问都会遍历事件流（O(n)），孵化期 n < 1000，无性能问题。
        """
        return self._session.messages

    @property
    def current_persona(self) -> str:
        """当前激活 persona 名（从 session 派生）。"""
        return self._session.current_persona

    @property
    def current_model(self) -> str:
        """当前激活 model 名（从 session 派生）。"""
        return self._session.current_model

    @property
    def current_model_config(self) -> ModelRuntimeConfig:
        return self._session.current_model_config

    @property
    def last_memory_context(self) -> MemoryContext | None:
        """最近一轮 :meth:`memory.Memory.retrieve` 的结果（observability / 调试）。

        无 memory 或尚未对话时为 ``None``；空召回时是 ``MemoryContext.empty()``。
        """
        return self.measurements.last_memory_context

    @property
    def last_context_notes(self) -> dict[str, Any]:
        """最近一轮上下文组装的度量观测（009 M1；observability / 调试，AC-1.3）。

        每次发往 LLM 的上下文组装后刷新，含：

        - ``token_estimate`` — 本轮组装消息的保守 token 估算
        - ``effective_window`` — 当前 model 的有效输入窗口
        - ``trigger_threshold`` — 按窗口动态推导的触发阈值
        - ``last_input_tokens`` — 上轮真实 usage 锚点（无则 ``None``）
        - ``dropped_count`` — 本轮裁剪条数（Naive 恒 0）
        - 以及 context manager 经 ``BuildResult.notes`` 透出的其它字段（M2/M3）

        尚未发生任何组装时为空 dict。
        """
        return dict(self.measurements.last_context_notes)

    def send(self, user_input: str) -> str:
        """同步发送一轮对话，返回完整回复（含可能的工具调用循环结果）。

        本方法**内部消费 :meth:`stream`**，把所有 :class:`TextDelta` 拼起来
        作为最终回复——这意味着如果 AI 决定调工具，``send()`` 会等工具执行
        完毕、AI 整合工具结果生成最终文本后才返回。调用方拿不到工具调用的
        中间过程信息（按 ``send`` 这个方法名所代表的"问一句答一句"语义）。

        Args:
            user_input: 用户输入文本。

        Returns:
            AI 整合所有工具结果后的完整回复字符串。
            如果工具调用失败，返回的是 AI 拟人化兜底后的文案（不暴露技术错误）。

        Raises:
            llm_providers.LLMError: 任意子类。落盘语义同 :meth:`stream`。
            SessionPersistError: 事件落盘失败。

        Note:
            **如需观测工具调用过程**（CLI / 调试），改用 :meth:`stream`。
        """
        text_buf: list[str] = []
        for ev in self.stream(user_input):
            if isinstance(ev, TextDelta):
                text_buf.append(ev.text)
        return "".join(text_buf)

    def stream(
        self,
        user_input: str,
        *,
        attachments: list[AttachmentRef] | None = None,
        references: list[QuotedTextReference] | None = None,
        user_event_id: str | None = None,
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        interaction_destination_id: str | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
        skill_selections: tuple[SkillSelection, ...] = (),
        skill_turn_snapshot: SkillTurnSnapshot | None = None,
        turn_context: str | None = None,
        model_override: ModelRuntimeConfig | None = None,
        request_source: dict[str, Any] | None = None,
        approval_mode_override: SessionApprovalModeState | None = None,
        input_buffer: RunInputBuffer | None = None,
    ) -> Iterator[ConversationEvent]:
        """Stream one input, or return its previously completed reply."""
        if input_buffer is None and user_event_id is not None:
            replay = self.replay_if_known(
                user_input,
                user_event_id=user_event_id,
                attachments=attachments,
                references=references,
                run_id=run_id,
                cancel_check=cancel_check,
                skill_selections=skill_selections,
                skill_turn_snapshot=skill_turn_snapshot,
                request_source=request_source,
            )
            if replay is not None:
                yield from replay
                return

        yield from self.execution().stream(
            user_input=user_input,
            attachments=attachments,
            references=references,
            user_event_id=user_event_id,
            channel=channel,
            surface=surface,
            interaction_destination_id=interaction_destination_id,
            run_id=run_id,
            cancel_check=cancel_check,
            skill_selections=skill_selections,
            skill_turn_snapshot=skill_turn_snapshot,
            turn_context=turn_context,
            model_override=model_override,
            request_source=request_source,
            approval_mode_override=approval_mode_override,
            input_buffer=input_buffer,
        )

    def edit_resend_latest(
        self,
        user_input: str,
        *,
        attachments: list[AttachmentRef] | None = None,
        references: list[QuotedTextReference] | None = None,
        expected_user_uuid: str | None = None,
        expected_user_content: str | None = None,
        expected_reference_fingerprint: str | None = None,
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
        skill_selections: tuple[SkillSelection, ...] = (),
    ) -> Iterator[ConversationEvent]:
        """编辑并重发最后一条 active user 消息。

        原始事件流保持 append-only。校验后一起提交撤回标记、新输入和模型接受检查点，
        再构建模型请求。后续生成失败或取消时，重开会话仍可恢复新输入。
        """
        yield from self.execution().edit_resend_latest(
            user_input=user_input,
            attachments=attachments,
            references=references,
            expected_user_uuid=expected_user_uuid,
            expected_user_content=expected_user_content,
            expected_reference_fingerprint=expected_reference_fingerprint,
            channel=channel,
            surface=surface,
            run_id=run_id,
            cancel_check=cancel_check,
            skill_selections=skill_selections,
        )

    def continue_after_tool_error(
        self,
        *,
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        run_id: str | None = None,
        source_run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
        recovery_mode: Literal["automatic", "compact_then_resume"] = "automatic",
        input_buffer: RunInputBuffer | None = None,
    ) -> Iterator[ConversationEvent]:
        """Continue the original task using committed history and normal tools."""
        yield from self.execution().continue_after_tool_error(
            channel=channel,
            surface=surface,
            run_id=run_id,
            source_run_id=source_run_id,
            cancel_check=cancel_check,
            recovery_mode=recovery_mode,
            input_buffer=input_buffer,
        )

    def continue_after_external_action(
        self,
        *,
        source_kind: str,
        system_prompt_addendum: str,
        presentation: Literal["conversation", "none"],
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        interaction_destination_id: str | None = None,
        event_metadata: dict[str, Any] | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[ConversationEvent]:
        """Continue one trusted external action with the normal Agent tool loop."""

        yield from self.execution().continue_after_external_action(
            source_kind=source_kind,
            system_prompt_addendum=system_prompt_addendum,
            presentation=presentation,
            channel=channel,
            surface=surface,
            interaction_destination_id=interaction_destination_id,
            event_metadata=event_metadata,
            run_id=run_id,
            cancel_check=cancel_check,
        )

    def dispatch_system_turn(
        self,
        *,
        source_kind: str,
        system_prompt_addendum: str,
        output_visibility: Literal["user", "memory_only"] = "user",
        presentation: Literal["conversation", "ambient", "none"] = "ambient",
        tool_mode: Literal["disabled", "normal"] = "disabled",
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        interaction_destination_id: str | None = None,
        event_metadata: dict[str, Any] | None = None,
        recall_query: str | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[ConversationEvent]:
        """Run a system-triggered turn with a frozen model/client snapshot."""

        yield from self.execution().dispatch_system_turn(
            source_kind=source_kind,
            system_prompt_addendum=system_prompt_addendum,
            output_visibility=output_visibility,
            presentation=presentation,
            tool_mode=tool_mode,
            channel=channel,
            surface=surface,
            interaction_destination_id=interaction_destination_id,
            event_metadata=event_metadata,
            recall_query=recall_query,
            run_id=run_id,
            cancel_check=cancel_check,
        )

    def switch_persona(self, persona_id: str) -> None:
        """切换 persona：落盘 ``persona_change`` 事件（双字段 id+name）+ 重建 PromptBuilder。

        若新 persona 与当前相同则**无操作直接返回**（不写事件）。

        Args:
            persona_id: 目标 persona 的 UUID。

        Raises:
            AgentError: ``prompt_builder_factory`` 未注入。
            PersonaNotFoundError: 该 id 在 catalog 找不到。**此时事件未落盘**，
                状态完全不变。
            SessionPersistError: 事件落盘失败。**此时 PromptBuilder 已构造但未替换**，
                状态完全不变。

        Note:
            实施顺序：``catalog.get(id)`` 取 name → ``factory(id)`` + 预先 ``build()``
            （客户端预检）→ ``store.append_event`` → ``session.append`` → swap 内部依赖。
        """
        if self._prompt_builder_factory is None:
            raise AgentError(
                "switch_persona 需要 prompt_builder_factory 注入（请通过 SessionManager 装配）"
            )

        from_id = self._session.current_persona_id
        from_name = self._session.current_persona_name
        if from_id == persona_id:
            return

        new_info = self._catalog.get(persona_id)
        new_builder = self._prompt_builder_factory(persona_id)
        new_builder.build()  # 客户端预检：persona body 加载失败应在落事件前抛出

        event = Event(
            type="persona_change",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={
                "from_id": from_id,
                "from": from_name,
                "to_id": persona_id,
                "to": new_info.name,
            },
        )
        append_to_session(self._store, self._session, event)

        self._prompt_builder = new_builder
        if self._responses_session is not None:
            self._responses_session.reset()

    def switch_model(self, name: str) -> None:
        """切换 model：落盘 ``model_change`` 事件 + 重建 :class:`LanguageModel`。

        若新 model 与当前相同则**无操作直接返回**。

        Args:
            name: 目标 model 名（LiteLLM 风格，如 ``"deepseek/deepseek-v4-flash"``）。

        Raises:
            AgentError: ``llm_client_factory`` 未注入。
            LLMAuthError / ValueError: 工厂构造 LanguageModel 失败。**事件未落盘**，状态不变。
            SessionPersistError: 事件落盘失败。**LanguageModel 已构造但未替换**，状态不变。
        """
        if self._llm_client_factory is None:
            raise AgentError(
                "switch_model 需要 llm_client_factory 注入（请通过 SessionManager 装配）"
            )

        self.switch_model_config(default_model_runtime_config(name))

    def switch_model_config(self, target: ModelRuntimeConfig) -> None:
        """Atomically persist and activate one validated model runtime config."""

        if self._llm_client_factory is None:
            raise AgentError(
                "switch_model_config 需要 llm_client_factory 注入（请通过 SessionManager 装配）"
            )
        target = validate_model_runtime_config(target)
        current = self._session.current_model_config
        if current == target:
            return

        new_client = self._llm_client_factory(target)
        event = Event(
            type="model_config_change",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={
                "from": {
                    "model": current.model_id,
                    "reasoningPreset": current.reasoning_preset,
                },
                "to": {
                    "model": target.model_id,
                    "reasoningPreset": target.reasoning_preset,
                },
            },
        )
        append_to_session(self._store, self._session, event)
        self._llm_client = new_client
        if self._responses_session is not None:
            self._responses_session.reset()

    def switch_channel(self, to: str) -> None:
        """切换 channel：落盘 ``channel_change`` 事件（007 起新增）。

        若新 channel 与当前相同则**无操作直接返回**（幂等）。

        与 :meth:`switch_persona` / :meth:`switch_model` 不同，channel 切换不
        重建 LanguageModel 也不重建 PromptBuilder——通道差异化通过
        :class:`agent.system_prompt.ChannelSection` 在每轮 :class:`SystemPromptComposer`
        compose 时根据 ``session.current_channel`` 动态生效，无需 conversation
        持有的依赖动手术。

        Args:
            to: 目标 channel：``"voice"`` 或 ``"text"``。

        Raises:
            ValueError: ``to`` 不在 ``("voice", "text")`` 中。
            SessionPersistError: 事件落盘失败。
        """
        if to not in ("voice", "text"):
            raise ValueError(f"channel 必须是 voice / text，实际: {to!r}")

        from_channel = self._session.current_channel
        if from_channel == to:
            return

        event = Event(
            type="channel_change",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={"from": from_channel, "to": to},
        )
        append_to_session(self._store, self._session, event)

    def _messages_from_events(self, events: list[Event]) -> list[Message]:
        """按 ``Session.messages`` 规则投影指定事件前缀。"""
        if not events:
            return []
        return Session.from_events(list(events)).llm_messages

    @staticmethod
    def _validate_references_for_session(
        references: list[QuotedTextReference],
        *,
        events: list[Event],
    ) -> list[QuotedTextReference]:
        """Validate same-session anchors and derive roles from durable events."""

        from .message_references.validation import validate_reference_sources

        return validate_reference_sources(references, {event.uuid: event for event in events})

    def append_run_error_event(
        self,
        *,
        code: str,
        message: str,
        recoverable: bool,
        source: str,
        run_id: str | None = None,
        sanitize_failed_model_call: bool = False,
        reason: str | None = None,
        recovery_action: str | None = None,
    ) -> None:
        """持久化一轮运行失败状态，供 UI 刷新后恢复同一错误。

        这不是 assistant 正常回复，不进入 :attr:`Session.messages` / LLM history。
        """
        if run_id is not None and any(
            event.type == "run_error" and event.payload.get("run_id") == run_id
            for event in self._session.active_events
        ):
            return
        payload: dict[str, Any] = {
            "code": code,
            "message": message,
            "recoverable": recoverable,
            "source": source,
        }
        if run_id is not None:
            payload["run_id"] = run_id
        if sanitize_failed_model_call:
            payload["sanitize_failed_model_call"] = True
        if reason:
            payload["reason"] = reason
        if recovery_action:
            payload["recovery_action"] = recovery_action
        event = Event(
            type="run_error",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload=payload,
        )
        append_to_session(self._store, self._session, event)

    def append_run_started_event(
        self,
        *,
        run_id: str,
        started_at: datetime,
        owner_runtime_instance_id: str,
        source_kind: str | None = None,
        source_run_id: str | None = None,
        root_run_id: str | None = None,
        presentation: str = "conversation",
        output_visibility: str = "user",
    ) -> None:
        if any(
            event.type == "run_started" and event.payload.get("run_id") == run_id
            for event in self._session.events
        ):
            return
        event = Event(
            type="run_started",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={
                "run_id": run_id,
                **(
                    {"source_run_id": source_run_id, "root_run_id": root_run_id}
                    if source_run_id
                    else {}
                ),
                "started_at": started_at.isoformat(),
                "source_kind": source_kind,
                "presentation": presentation,
                "output_visibility": output_visibility,
            },
            meta={"run_id": run_id, "owner_runtime_instance_id": owner_runtime_instance_id},
        )
        append_to_session(self._store, self._session, event)

    def append_run_terminal_event(
        self,
        *,
        run_id: str,
        status: Literal["completed", "interrupted", "failed"],
        reason_code: str,
        owner_runtime_instance_id: str,
        source: Literal["runtime", "startup_reconciliation"] = "runtime",
        recovered: bool = False,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
    ) -> bool:
        """Append the unique durable run terminal without changing model history."""

        if any(
            event.type == "run_terminal" and event.payload.get("run_id") == run_id
            for event in self._session.events
        ):
            return False
        event = run_terminal_event(
            run_id=run_id,
            status=status,
            reason_code=reason_code,
            owner_runtime_instance_id=owner_runtime_instance_id,
            source=source,
            recovered=recovered,
            started_at=started_at,
            finished_at=finished_at,
        )
        append_to_session(self._store, self._session, event)
        if status == "completed":
            self.publish_execution_snapshot()
        return True

    def confirmed_terminal(self, run_id: str, owner_runtime_instance_id: str) -> Event | None:
        """Recheck an uncertain append against this exact session and synced journal."""
        from .sessions.input_receipts import confirm_journal_version
        from .sessions.reading import session_reader

        sid = self._session.session_id
        reader = session_reader(self._store)
        identity = reader.identity(sid)
        if identity.created_at != self._session.created_at:
            return None
        with reader.input_snapshot(sid) as read:
            if read.source_version != identity.source_version:
                return None
            event = read.latest("run_terminal", run_id=run_id, active=False)
        if (
            event is None
            or event.payload.get("run_id") != run_id
            or event.meta.get("owner_runtime_instance_id") != owner_runtime_instance_id
        ):
            return None
        confirm_journal_version(self._store, sid, identity.source_version)
        return event

    def publish_execution_snapshot(self) -> None:
        """Maintain a disposable snapshot only after the final durable boundary."""
        recorder = self._rollout_recorder
        publish = getattr(self._store, "publish_execution_snapshot", None)
        if recorder is None or not callable(publish):
            return
        try:
            publish(self._session, recorder.latest_commit)
        except Exception:
            # In particular this must never reach the runtime's terminal-event
            # persistence error handler and turn a completed run into a failure.
            logger.warning("execution snapshot maintenance failed", exc_info=True)

    def _commit_input_checkpoint(self, event: Event) -> None:
        append_to_session(self._store, self._session, event)
        self._session_model_history.reconcile(self._session)
        if delivered := event.payload.get("delivery_event_ids"):
            logger.info(
                "delivery_applied session_id=%s run_id=%s event_ids=%s",
                self._session.session_id,
                event.meta.get("run_id"),
                delivered,
            )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"Conversation(session_id={self._session.session_id[:8]}, "
            f"persona={self._session.current_persona!r}, "
            f"model={self._session.current_model!r}, "
            f"messages={len(self._session.messages)})"
        )

    def reset(self) -> None:
        """**已删除** —— 002 架构下与 ``/new`` 语义重复。

        Raises:
            AttributeError: 请改用 :meth:`SessionManager.create` 新建会话。
        """
        raise AttributeError(
            "Conversation.reset() 已在 002 移除（与 /new 语义重复）。"
            "请改用 SessionManager.create() 新建会话。"
        )

    def dump(self) -> dict[str, Any]:
        """**已删除** —— 持久化走 :class:`SessionStore`。

        Raises:
            AttributeError: 请改用 :meth:`Session.to_dict`。
        """
        raise AttributeError(
            "Conversation.dump() 已在 002 移除。"
            "持久化走 SessionStore；如需快照导出请用 conv.session.to_dict()。"
        )

    @classmethod
    def load(cls, *args: Any, **kwargs: Any) -> Conversation:
        """**已删除** —— 持久化走 :class:`SessionStore`。

        Raises:
            AttributeError: 请改用 :meth:`SessionManager.open` + :meth:`SessionManager.start_conversation`。
        """
        raise AttributeError(
            "Conversation.load() 已在 002 移除。"
            "请改用 SessionManager.open(session_id) + start_conversation(session)。"
        )

    def replay_if_known(
        self,
        user_input: str,
        *,
        user_event_id: str,
        attachments: list[AttachmentRef] | None = None,
        references: list[QuotedTextReference] | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
        skill_selections: tuple[SkillSelection, ...] = (),
        skill_turn_snapshot: SkillTurnSnapshot | None = None,
        request_source: dict[str, Any] | None = None,
    ) -> Iterator[ConversationEvent] | None:
        """Resolve a duplicate without allocating execution state or invoking a model."""
        from .sessions.replay import replay_if_known

        return replay_if_known(
            self.session,
            user_input,
            user_event_id=user_event_id,
            attachments=attachments,
            references=references,
            run_id=run_id,
            cancel_check=cancel_check,
            skill_selections=skill_selections,
            skill_turn_snapshot=skill_turn_snapshot,
            request_source=request_source,
            normalize_selections=self.skill_intent.normalize,
            resolve_selections=self.skill_intent.resolve,
            persisted_selections=self.skill_intent.persisted,
        )

    def execution(self) -> Execution:
        """Create an isolated driver. The session remains the owner of committed history."""
        return Execution(self)
