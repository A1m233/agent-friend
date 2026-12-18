"""Drive one model request and its bounded recovery attempts."""

from __future__ import annotations

import logging
from collections.abc import Callable, Generator, Iterator
from typing import TYPE_CHECKING, Any

from llm_providers.multimodal.tool_images import record_image_rejection
from llm_providers.protocol import DEFAULT_MODEL_RETRIES

from llm_providers import (
    LLMBadRequestError,
    LLMContextWindowError,
    LLMEmptyResponseError,
    LLMOutputBudgetExhaustedError,
    LLMRetryScheduled,
    LLMTextDelta,
    LLMTransportDiagnostic,
    LLMTurnDone,
    ModelCallControl,
    ModelCallTraceContext,
    ModelRequest,
    ProviderRequestWitness,
)

from ..context.errors import ContextCompactionUnavailableError
from ..context.usage_anchor import (
    RequestMeasurement,
)
from ..conversation_events import (
    AssistantImage,
    AssistantImageStart,
    ConversationEvent,
)
from ..latency import (
    observe_run_phase,
)
from ..messages import Message
from ..system_prompt.surfaces import (
    DESKTOP_CHAT_SURFACE,
)

if TYPE_CHECKING:
    from ..conversation import Conversation
    from .context import ContextBuilder
    from .output import AssistantOutput
    from .pending import RequestCommit
    from .run import RunScope
    from .usage import Usage

logger = logging.getLogger("agent.conversation")


class ModelStream:
    def __init__(
        self,
        owner: Conversation,
        run: RunScope,
        usage: Usage,
        pending: RequestCommit,
        output: AssistantOutput,
        context: ContextBuilder,
    ) -> None:
        self.run = run
        self.usage = usage
        self.pending = pending
        self.output = output
        self.context = context
        self.measurements = owner.measurements
        self._run_latency_context = owner._run_latency_context
        self._session = owner._session

    def stream(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        overrides: dict[str, Any] | None = None,
        recovery_builder: Callable[
            [],
            list[dict[str, Any]] | Generator[ConversationEvent, None, list[dict[str, Any]]],
        ]
        | None = None,
        diagnostic_callback: Callable[[LLMTransportDiagnostic], None] | None = None,
        request_observer: Callable[[list[dict[str, Any]], int, dict[str, Any]], None] | None = None,
        trace_context_builder: Callable[[int], ModelCallTraceContext] | None = None,
        comparison_witness_builder: Callable[[], ProviderRequestWitness | None] | None = None,
        trace_call_kind: str | None = None,
        image_only_completion: bool = False,
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[Any]:
        """Stream one model response with context and incomplete-output recovery."""
        current_messages = self.usage.project_image_transport(messages)
        request_overrides = dict(overrides or {})
        cache_key = self._session.session_id
        recovery_builder = recovery_builder or (
            lambda: self.context.assemble_stream(tool_specs=tools, cancel_check=cancel_check)
        )
        context_recovery_used = False
        response_recovery_used = False
        request_attempt = 0
        retries_used = 0
        while True:
            request_accepted = False
            self.run.check_cancel(cancel_check)
            try:
                with observe_run_phase(logger, self._run_latency_context, "provider_preparation"):
                    estimate = self.usage.estimate_rendered_input(
                        current_messages,
                        tools,
                        request_overrides,
                        fallback_floor=(
                            int(self.measurements.last_context_notes.get("token_estimate") or 0)
                            if any(
                                m.attachments or m.images for m in self.usage.built_messages or []
                            )
                            else 0
                        ),
                    )
                    self.measurements.last_context_notes.update(estimate.notes())
                    self.usage.measurement = None
                    threshold = self.measurements.last_context_notes.get("trigger_threshold")
                    if (
                        self.measurements.last_context_notes.get("context_strategy")
                        in {"summarizing", "fifo"}
                        and isinstance(threshold, int)
                        and estimate.tokens > threshold
                    ):
                        raise LLMContextWindowError(
                            "final_request_budget_exceeded"
                            if estimate.input_cost_known
                            else "input_cost_unknown"
                        )
                    self.usage.measurement = RequestMeasurement.capture(
                        current_messages,
                        self.usage.usage_scope(tools, request_overrides),
                        compatibility_scope=self.usage.usage_scope(
                            tools, request_overrides, compatibility_only=True
                        ),
                        tools=tools,
                    )
                    if request_observer is not None:
                        request_observer(current_messages, request_attempt, request_overrides)
                    client = self.run.client()
                    trace_context = (
                        trace_context_builder(request_attempt)
                        if trace_context_builder is not None
                        else ModelCallTraceContext(
                            operation="conversation",
                            surface=(
                                str(self.run.surface) if self.run.surface is not None else None
                            ),
                            run_id=(
                                self.run.run_id
                                or (
                                    self._run_latency_context.run_id
                                    if self._run_latency_context is not None
                                    else None
                                )
                            ),
                            session_id=self._session.session_id,
                            call_kind=trace_call_kind,
                            recovery_attempt=request_attempt,
                        )
                    )
                    previous_request_witness = (
                        comparison_witness_builder()
                        if comparison_witness_builder is not None
                        else None
                    )
                    continuation_disposition = self.pending.model_history_disposition()
                    self.pending.stage()
                    self.run.check_cancel(cancel_check)
                    self.pending.validate_pending_compaction_source()
                    request = ModelRequest(
                        messages=current_messages,
                        tools=tools,
                        settings=request_overrides,
                        cache_key=cache_key,
                        control=ModelCallControl(
                            cancel_check=cancel_check,
                            allow_output_retries=self.run.surface == DESKTOP_CHAT_SURFACE,
                            retry_limit=DEFAULT_MODEL_RETRIES - retries_used,
                            retry_attempt_offset=retries_used,
                            diagnostic_callback=diagnostic_callback,
                            previous_request_witness=previous_request_witness,
                            continuation_disposition=continuation_disposition,
                            rebase_reason=self.pending.model_history_rebase_reason(),
                            trace_context=trace_context,
                            transcript_item_domains=self.context.prompt_item_domains(
                                current_messages
                            ),
                        ),
                    )
                self.run.check_cancel(cancel_check)
                if self.run.tool_state is not None:
                    self.run.tool_state.model_calls += 1
                stream = client.stream(request)
                for event in self.output.track_assistant_stream(stream, cancel_check):
                    if isinstance(event, LLMRetryScheduled):
                        retries_used = max(retries_used, event.attempt - 1)
                    if isinstance(
                        event, (LLMTextDelta, LLMTurnDone, AssistantImageStart, AssistantImage)
                    ):
                        self.run.check_cancel(cancel_check)
                        request_accepted = True
                        completed = self.pending.accept()
                        if completed is not None:
                            yield completed
                    yield event
                self.run.check_cancel(cancel_check)
                completed = self.pending.accept()
                if completed is not None:
                    yield completed
                return
            except LLMContextWindowError as exc:
                if str(exc) != "input_cost_unknown":
                    self.measurements.usage_anchor = None
                self.usage.measurement = None
                discarded = self.pending.discard()
                if discarded is not None:
                    yield discarded
                if (
                    request_accepted
                    or context_recovery_used
                    or retries_used >= DEFAULT_MODEL_RETRIES
                ):
                    if str(exc) == "input_cost_unknown":
                        raise ContextCompactionUnavailableError(
                            "当前候选缺少可靠的输入用量证据。", reason="input_cost_unknown"
                        ) from None
                    raise
                context_recovery_used = True
                request_attempt += 1
                retries_used += 1
                previous_ratio = self.usage.emergency_ratio
                previous_reason = self.context.context_trigger_reason
                self.usage.emergency_ratio = 0.8
                self.context.context_trigger_reason = (
                    str(exc)
                    if str(exc) in {"final_request_budget_exceeded", "input_cost_unknown"}
                    else "provider_context_exceeded"
                )
                try:
                    rebuilt = recovery_builder()
                    rebuilt_messages = (
                        rebuilt if isinstance(rebuilt, list) else (yield from rebuilt)
                    )
                    current_messages = self.pending.prepare_history(
                        rebuilt_messages,
                        tools=tools,
                        settings=request_overrides,
                        forced_rebase_reason=self.context.context_trigger_reason,
                    )
                finally:
                    self.usage.emergency_ratio = previous_ratio
                    self.context.context_trigger_reason = previous_reason
            except LLMBadRequestError as exc:
                if (
                    request_accepted
                    or retries_used >= DEFAULT_MODEL_RETRIES
                    or not record_image_rejection(client, exc)
                ):
                    raise
                self.usage.measurement = None
                self.measurements.usage_anchor = None
                discarded = self.pending.discard()
                if discarded is not None:
                    yield discarded
                request_attempt += 1
                retries_used += 1
                rebuilt = recovery_builder()
                rebuilt_messages = rebuilt if isinstance(rebuilt, list) else (yield from rebuilt)
                current_messages = self.usage.project_image_transport(rebuilt_messages)
            except LLMEmptyResponseError as exc:
                if (
                    image_only_completion
                    and not request_accepted
                    and type(exc) is LLMEmptyResponseError
                ):
                    # A completed image-only tool batch is already a visible answer.
                    # Some models close the continuation without additional prose.
                    self.run.check_cancel(cancel_check)
                    checkpoint = self.pending.accept()
                    if checkpoint is not None:
                        yield checkpoint
                    snapshot = self.run.model
                    if snapshot is not None:
                        snapshot.phase.validation = (
                            "conflict" if snapshot.phase.conflict else "valid"
                        )
                        yield self.output.publish_assistant_phase(snapshot.phase)
                    yield LLMTurnDone("end_turn")
                    return
                if (
                    request_accepted
                    or response_recovery_used
                    or retries_used >= DEFAULT_MODEL_RETRIES
                ):
                    discarded = self.pending.discard()
                    if discarded is not None:
                        yield discarded
                    raise
                response_recovery_used = True
                request_attempt += 1
                retries_used += 1
                recovery_instruction = (
                    "上一轮模型请求把输出预算耗尽在不可见推理中，没有产生可用响应项。"
                    "请保留当前目标，立即生成简洁的用户可见回答或合法工具调用；"
                    "不要只输出隐藏推理。"
                    if isinstance(exc, LLMOutputBudgetExhaustedError)
                    else "上一轮模型请求没有产生任何可用响应项。请保留当前目标，"
                    "直接生成用户可见回答或合法工具调用。"
                )
                recovery_packet = self.context.host_advisory_packet(
                    recovery_instruction,
                    kind="response_recovery",
                )
                current_messages = [
                    *current_messages,
                    {"role": "user", "content": recovery_packet},
                ]
                recovery_message = Message(
                    role="user",
                    content=recovery_packet,
                    meta={
                        "model_only": True,
                        "trusted_host_context": True,
                        "synthetic": "host_advisory_response_recovery",
                        "prompt_cache_domain": "runtime",
                    },
                )
                self.pending.add_recovery_message(recovery_message)
                self.context.remember_prompt_item_domain(
                    recovery_message.to_openai(),
                    "runtime",
                )
                yield LLMRetryScheduled(
                    attempt=retries_used + 1,
                    max_attempts=DEFAULT_MODEL_RETRIES + 1,
                    delay_seconds=0.0,
                )
            except Exception:
                discarded = self.pending.discard()
                if discarded is not None:
                    yield discarded
                raise
