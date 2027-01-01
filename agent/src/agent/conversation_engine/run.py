"""Per-execution model binding, cancellation and reply identity."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypedDict, cast
from uuid import uuid4

from llm_providers.errors import ModelSamplingInterrupted

from llm_providers import (
    LanguageModel,
    ModelRuntimeConfig,
    get_model_capabilities,
)

from ..approvals.models import SessionApprovalModeState
from ..assistant_phase import PhaseRun
from ..prompts import PromptBuilder
from ..sessions.errors import SessionWriterConflictError
from ..system_prompt.assistant_phase import phase_instruction
from ..system_prompt.sections import PromptChannel
from ..system_prompt.surfaces import (
    InteractionSurfaceId,
)
from ..tool_runtime import (
    ToolRunContext,
    ToolRunState,
)

if TYPE_CHECKING:
    from llm_providers.responses.session import ResponsesRun

    from ..conversation import Conversation
    from ..prompt_cache_trace import ComparisonSource
    from ..steering.conversation import ConversationInputs


def _is_explicit_run_cancellation(exc: BaseException | None) -> bool:
    """识别 runtime cooperative cancellation，避免 Conversation 反向依赖 runtime 包。

    ``agent.runtime`` 的包入口会导入 :class:`Conversation`，这里不能直接 import
    ``RunCancelled``，否则会形成循环依赖。异常通过稳定的 ``cancellation.reason``
    结构暴露原因；只有用户明确点击停止的 ``explicit_request`` 需要持久化空
    assistant partial，transport 断开和真实失败继续沿用既有落盘语义。
    """

    cancellation = getattr(exc, "cancellation", None)
    return getattr(cancellation, "reason", None) == "explicit_request"


def _interruption_reason_code(exc: BaseException | None) -> str | None:
    if exc is None:
        return None
    if getattr(exc, "reason_code", None) == "sampling_preempted":
        return "sampling_preempted"
    cancellation = getattr(exc, "cancellation", None)
    cancellation_reason = getattr(cancellation, "reason", None)
    if cancellation_reason is not None:
        return str(cancellation_reason)
    return type(exc).__name__


class _CancellationArguments(TypedDict, total=False):
    cancel_check: Callable[[], None]


@dataclass(frozen=True)
class _RunModelSnapshot:
    config: ModelRuntimeConfig
    llm_client: LanguageModel
    phase: PhaseRun
    release: Callable[[], None] = lambda: None


class RunScope:
    def __init__(self, owner: Conversation) -> None:
        self._llm_client = owner._llm_client
        self._llm_client_factory = owner._llm_client_factory
        self._prompt_builder = owner._prompt_builder
        self._session = owner._session
        self._responses_session = owner._responses_session
        self.responses_run: ResponsesRun | None = None
        self._temporary_model = False
        self.model_guard = owner.model_guard
        self.run_instruction = owner.run_instruction
        self.model: _RunModelSnapshot | None = None
        self.tool_state: ToolRunState | None = None
        self.tool_context: ToolRunContext | None = None
        self.inputs: ConversationInputs | None = None
        self.channel: PromptChannel | None = None
        self.surface: InteractionSurfaceId | None = None
        self.destination: str | None = None
        self.run_id: str | None = None
        self.comparison_source: ComparisonSource = "system"
        self.turn_context = ""
        self.prompt_builder: PromptBuilder | None = None
        self.approval: SessionApprovalModeState | None = None

    @property
    def system_prompt(self) -> str:
        """每轮重建 system_prompt。

        本属性内部封装 :meth:`PromptBuilder.build`；调用频率为每轮 send / stream
        各 1~2 次（首轮 + 工具循环续轮），开销主要是 persona body 文件读 + 默认
        section 资源读，单次 < 1ms，孵化期可接受。

        switch_persona 时已重建 :attr:`_prompt_builder`，本属性会自动反映新 persona；
        本轮 channel override 由 user-run 入口在调用期间设置；surface 不进入
        基础 system prompt，而是在 :meth:`_assemble` 中作为 turn context 注入。
        """
        builder = self.prompt_builder or self._prompt_builder
        prompt = builder.build(channel_override=self.channel)
        if (
            self.model is not None
            and self.model.phase.mode == "native"
            and self.model.phase.visible
        ):
            prompt += "\n\n" + phase_instruction()
        if self.run_instruction:
            prompt += "\n\n" + self.run_instruction
        return prompt

    def snapshot_prompt_builder(self) -> PromptBuilder:
        snapshot = getattr(self._prompt_builder, "snapshot", None)
        if callable(snapshot):
            return cast(PromptBuilder, snapshot())
        return self._prompt_builder

    def capture_run_model_snapshot(
        self, model_override: ModelRuntimeConfig | None = None
    ) -> _RunModelSnapshot:
        from llm_providers.binding import bind_language_model

        if model_override is not None and self._llm_client_factory is None:
            raise ValueError("model override requires client factory")
        selected = (
            self._llm_client_factory(model_override)
            if model_override is not None and self._llm_client_factory is not None
            else self._llm_client
        )
        binding = bind_language_model(selected)
        client = binding.__enter__()

        def release() -> None:
            binding.__exit__(None, None, None)

        try:
            if self.model_guard is not None:
                client = self.model_guard(client)
            return _RunModelSnapshot(
                config=model_override or self._session.current_model_config,
                llm_client=client,
                release=release,
                phase=PhaseRun(
                    mode="native"
                    if get_model_capabilities(client).assistant_message_phase == "native"
                    else "legacy",
                    run_id=self.run_id or str(uuid4()),
                ),
            )
        except BaseException:
            release()
            raise

    def begin_responses_run(self) -> None:
        """Only the main conversation may check out the resident transport."""
        if self._responses_session is None:
            return
        try:
            self.responses_run = self._responses_session.begin_run()
        except ModelSamplingInterrupted as exc:
            # At checkout there is no sampling to cancel. The resident writer was
            # released, even if the same session ID has since been recreated.
            raise SessionWriterConflictError("会话执行者已变化") from exc
        self._temporary_model = self.model_config() != self._session.current_model_config
        if self._temporary_model:
            self.responses_run.bypass()

    def discard_response(self) -> None:
        if self.responses_run is not None:
            self.responses_run.discard()

    def release_model(self) -> None:
        current = self.model
        self.model = None
        try:
            if self.responses_run is not None:
                self.responses_run.finish(retain=not self._temporary_model)
                self.responses_run = None
        finally:
            if current is not None:
                current.release()

    def client(self) -> LanguageModel:
        snapshot = self.model
        return snapshot.llm_client if snapshot is not None else self._llm_client

    def model_id(self) -> str:
        snapshot = self.model
        return snapshot.config.model_id if snapshot is not None else self._session.current_model

    def model_config(self) -> ModelRuntimeConfig:
        snapshot = self.model
        return snapshot.config if snapshot is not None else self._session.current_model_config

    def route_identity(self, client: LanguageModel | None = None) -> str:
        """Return an in-memory route identity without including credentials."""

        client = client or self.client()
        spec = getattr(client, "spec", None)
        route = {
            "model_id": self.model_id(),
            "client_type": f"{type(client).__module__}.{type(client).__qualname__}",
            "provider_id": getattr(spec, "provider_id", None),
            "provider_model": getattr(spec, "model", None),
            "product_model_id": getattr(spec, "product_model_id", None),
            "api_base": getattr(spec, "api_base", None),
        }
        return json.dumps(route, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def check_cancel(cancel_check: Callable[[], None] | None) -> None:
        if cancel_check is not None:
            cancel_check()

    def event_meta(self, base: dict[str, Any] | None = None) -> dict[str, Any]:
        meta = dict(base or {})
        if self.inputs is not None and self.inputs.segment_id is not None:
            meta["assistant_segment_id"] = self.inputs.segment_id
            meta["reply_to_user_message_id"] = self.inputs.reply_to
        if self.run_id is not None:
            meta["run_id"] = self.run_id
        elif self.model is not None:
            meta["run_id"] = self.model.phase.run_id
        return meta
