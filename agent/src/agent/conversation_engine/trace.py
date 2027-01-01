"""Observe model requests and transport diagnostics without driving the turn loop."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from llm_providers import (
    LLMResponseDiagnostics,
    LLMRetryScheduled,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTransportDiagnostic,
    LLMTurnDone,
    LLMUsage,
    ModelCallTraceContext,
)

from ..latency import (
    log_run_latency,
    monotonic_ms,
)
from ..prompt_cache_trace import (
    PromptCacheComparison,
    PromptRequestTrace,
)
from .run import _interruption_reason_code

if TYPE_CHECKING:
    from ..conversation import Conversation
    from ..latency import RunLatencyContext
    from .context import AssembledRequest, ContextBuilder
    from .pending import RequestCommit
    from .run import RunScope
    from .sampling import ModelStream
    from .skills import TurnSkills
    from .usage import Usage

logger = logging.getLogger("agent.conversation")


def _attempt_fields(
    diagnostics: LLMResponseDiagnostics | LLMTransportDiagnostic | None,
) -> dict[str, Any]:
    """Use the full projection for comparison and separate bytes for each transport."""
    mode = diagnostics.transport_mode if diagnostics else None
    response_id = diagnostics.response_id if diagnostics else None
    return {
        "transport": diagnostics.transport if diagnostics else None,
        "transport_mode": mode,
        "transport_reason": diagnostics.transport_reason if diagnostics else None,
        "cache_key_present": diagnostics.cache_key_present if diagnostics else None,
        "cache_key_send_state": diagnostics.cache_key_send_state if diagnostics else "unknown",
        "request_bytes": diagnostics.request_bytes if diagnostics else None,
        "sent_bytes": diagnostics.sent_bytes if diagnostics else None,
        "request_fingerprint": diagnostics.request_fingerprint if diagnostics else None,
        "wire_prefix_relation": diagnostics.request_relation if diagnostics else "unavailable",
        "wire_common_prefix_items": diagnostics.common_prefix_items if diagnostics else None,
        "provider_request_id": diagnostics.provider_request_id if diagnostics else None,
        # Continuation IDs are live connection state. Retain only a correlation
        # digest for new Responses transports, preserving legacy diagnostics.
        "response_id": response_id if mode is None else None,
        "response_ref": sha256(response_id.encode(errors="replace")).hexdigest()[:24]
        if mode and response_id
        else None,
        "response_model": diagnostics.response_model if diagnostics else None,
    }


def _wire_fields(diagnostics: LLMResponseDiagnostics | None) -> dict[str, Any]:
    """Only include content-free wire metadata shared by the durable and latency records."""
    return {
        **_attempt_fields(diagnostics),
        "stream_open_ms": diagnostics.stream_open_ms if diagnostics else None,
        "first_chunk_ms": diagnostics.first_chunk_ms if diagnostics else None,
        "first_reasoning_delta_ms": diagnostics.first_reasoning_delta_ms if diagnostics else None,
    }


def _usage_sources(usage: LLMUsage | None) -> dict[str, Any]:
    return {
        "usage_source": usage.usage_source if usage else None,
        "cached_prompt_tokens_source": usage.cached_prompt_tokens_source if usage else None,
        "cache_miss_prompt_tokens_source": usage.cache_miss_prompt_tokens_source if usage else None,
        "cache_miss_prompt_tokens_derived": usage.cache_miss_prompt_tokens_derived
        if usage
        else None,
    }


@dataclass
class _CallTrace:
    """One logical model call, including provider retries and request rebuilds."""

    context: RunLatencyContext | None
    index: int
    kind: str
    turn_index: int
    started_ms: int
    provider_model: str
    comparison_run_id: str
    request: PromptRequestTrace | None = None
    comparison: PromptCacheComparison = field(
        default_factory=lambda: PromptCacheComparison(scope="unavailable", precision="unavailable")
    )
    first_event_ms: int | None = None
    first_text_ms: int | None = None
    response_chars: int = 0
    tool_indexes: set[int] = field(default_factory=set)
    retry_count: int = 0

    def log(self, event: str, **fields: Any) -> None:
        log_run_latency(logger, self.context, event, call_index=self.index, **fields)

    def elapsed_ms(self) -> int:
        return monotonic_ms() - self.started_ms

    def transport(self, event: LLMTransportDiagnostic) -> None:
        self.log(
            "llm_transport",
            phase=event.phase,
            attempt=event.attempt,
            attempt_elapsed_ms=event.attempt_elapsed_ms,
            call_elapsed_ms=self.elapsed_ms(),
            **_attempt_fields(event),
            system_fingerprint=event.system_fingerprint,
            service_tier=event.service_tier,
            provider_error_type=event.provider_error_type,
            status_code=event.status_code,
            retry_after_seconds=event.retry_after_seconds,
        )

    def record_event(self, event: object) -> None:
        if self.first_event_ms is None and isinstance(
            event, (LLMTextDelta, LLMToolCallDelta, LLMTurnDone)
        ):
            self.first_event_ms = self.elapsed_ms()
            self.log("llm_first_event", event_kind=event.type, call_elapsed_ms=self.first_event_ms)
        if isinstance(event, LLMTextDelta):
            self.response_chars += len(event.text)
            if self.first_text_ms is None:
                self.first_text_ms = self.elapsed_ms()
                self.log(
                    "llm_first_text_delta",
                    call_elapsed_ms=self.first_text_ms,
                    chars=len(event.text),
                )
                if self.context is not None and self.context.mark_first_text():
                    self.log("run_first_text_delta", chars=len(event.text))
        elif isinstance(event, LLMToolCallDelta):
            self.tool_indexes.add(event.index)
        elif isinstance(event, LLMRetryScheduled):
            self.retry_count += 1
            self.log(
                "llm_retry_scheduled",
                attempt=event.attempt,
                max_attempts=event.max_attempts,
                delay_ms=round(event.delay_seconds * 1000),
            )

    def failed(self, exc: BaseException) -> None:
        diagnostics = getattr(exc, "diagnostics", None)
        wire = _wire_fields(diagnostics) if isinstance(diagnostics, LLMResponseDiagnostics) else {}
        self.log(
            "llm_stream_preempted"
            if _interruption_reason_code(exc) == "sampling_preempted"
            else "llm_stream_failed",
            duration_ms=self.elapsed_ms(),
            error_type=type(exc).__name__,
            first_event_ms=self.first_event_ms,
            first_text_ms=self.first_text_ms,
            retry_count=self.retry_count,
            **wire,
        )

    def completed(self, done: LLMTurnDone | None) -> None:
        usage = done.usage if done is not None else None
        cached = usage.cached_prompt_tokens if usage is not None else None
        ratio = (
            cached / usage.prompt_tokens
            if usage is not None and cached is not None and usage.prompt_tokens > 0
            else None
        )
        self.log(
            "llm_stream_done",
            duration_ms=self.elapsed_ms(),
            first_event_ms=self.first_event_ms,
            first_text_ms=self.first_text_ms,
            stop_reason=done.stop_reason if done is not None else "missing_done",
            response_chars=self.response_chars,
            tool_calls=len(self.tool_indexes),
            retry_count=self.retry_count,
            prompt_tokens=usage.prompt_tokens if usage else None,
            cached_prompt_tokens=cached,
            cache_miss_prompt_tokens=usage.cache_miss_prompt_tokens if usage else None,
            cache_reporting_state=usage.cache_reporting_state if usage else "unavailable",
            **_usage_sources(usage),
            cache_hit_ratio=f"{ratio:.4f}" if ratio is not None else None,
            completion_tokens=usage.completion_tokens if usage else None,
            **_wire_fields(done.diagnostics if done is not None else None),
        )

    def trace_context(
        self, run: RunScope, session_id: str, recovery_attempt: int
    ) -> ModelCallTraceContext:
        trace = self.request
        return ModelCallTraceContext(
            operation="conversation",
            surface=str(run.surface) if run.surface is not None else None,
            run_id=run.run_id or (self.context.run_id if self.context else None),
            session_id=session_id,
            call_kind=self.kind,
            call_index=self.index,
            turn_index=self.turn_index,
            recovery_attempt=recovery_attempt,
            comparison_scope=self.comparison.scope,
            comparison_precision=self.comparison.precision,
            comparison=self.comparison.observation_fields(),
            comparison_witness=self.comparison.comparison_witness,
            adapter_trace=_adapter_trace(trace) if trace is not None else None,
        )


def _adapter_trace(trace: PromptRequestTrace) -> dict[str, Any]:
    return {
        "namespace": trace.namespace,
        "prompt_fingerprint": trace.prompt_fingerprint,
        "system_fingerprint": trace.system_fingerprint,
        "tool_schema_fingerprint": trace.tool_schema_fingerprint,
        "lineage_state": trace.lineage_state,
        "cache_idle_ms": trace.cache_idle_ms,
        "previous_cache_state": trace.previous_cache_state,
        "previous_request_prefix_preserved": trace.previous_request_prefix_preserved,
        "common_prefix_messages": trace.common_prefix_messages,
        "common_prefix_estimated_tokens": trace.common_prefix_estimated_tokens,
        "first_divergence_index": trace.first_divergence_index,
        "first_divergence_role": trace.first_divergence_role,
        "tool_schema_preserved": trace.tool_schema_preserved,
        "prompt_payload_bytes": trace.prompt_payload_bytes,
        "total_message_chars": trace.total_message_chars,
        "tool_result_count": trace.tool_result_count,
        "tool_result_chars": trace.tool_result_chars,
        "max_tool_result_chars": trace.max_tool_result_chars,
    }


def _reported(value: object, fallback: str = "unavailable") -> object:
    """Retain an explicit zero or False when a comparison was made."""
    return value if value is not None else fallback


def _log_prompt_cache(
    trace: PromptRequestTrace,
    *,
    session_id: str,
    run_id: str | None,
    call: _CallTrace,
    recovery_attempt: int,
    model_id: str,
) -> None:
    logger.info(
        "[PromptCacheDbg] request session_id=%s run_id=%s call_index=%d "
        "recovery_attempt=%d model=%s provider_model=%s cache_namespace=%s "
        "process_instance_id=%s prompt_fingerprint=%s system_fingerprint=%s "
        "tool_schema_fingerprint=%s cache_lineage=%s cache_idle_ms=%s "
        "previous_cache_state=%s previous_request_prefix_preserved=%s "
        "common_prefix_messages=%s common_prefix_estimated_tokens=%s "
        "first_divergence_index=%s first_divergence_role=%s "
        "tool_schema_preserved=%s prompt_payload_bytes=%d message_chars=%d "
        "tool_result_count=%d tool_result_chars=%d max_tool_result_chars=%d",
        session_id,
        run_id or "none",
        call.index,
        recovery_attempt,
        model_id,
        call.provider_model,
        trace.namespace,
        trace.process_instance_id,
        trace.prompt_fingerprint,
        trace.system_fingerprint,
        trace.tool_schema_fingerprint,
        trace.lineage_state,
        _reported(trace.cache_idle_ms, "none"),
        trace.previous_cache_state or "none",
        _reported(trace.previous_request_prefix_preserved),
        _reported(trace.common_prefix_messages),
        _reported(trace.common_prefix_estimated_tokens),
        _reported(trace.first_divergence_index, "none"),
        trace.first_divergence_role or "none",
        _reported(trace.tool_schema_preserved),
        trace.prompt_payload_bytes,
        trace.total_message_chars,
        trace.tool_result_count,
        trace.tool_result_chars,
        trace.max_tool_result_chars,
    )


class ModelTrace:
    def __init__(
        self,
        owner: Conversation,
        run: RunScope,
        usage: Usage,
        pending: RequestCommit,
        skills: TurnSkills,
        context: ContextBuilder,
        sampling: ModelStream,
    ) -> None:
        self.run = run
        self.usage = usage
        self.pending = pending
        self.skills = skills
        self.context = context
        self.sampling = sampling
        self.measurements = owner.measurements
        self._prompt_cache_trace_tracker = owner._prompt_cache_trace_tracker
        self._run_latency_context = owner._run_latency_context
        self._session = owner._session
        self._session_model_history = owner._session_model_history

    def start_call(self, call_kind: str, turn_idx: int) -> _CallTrace:
        context = self._run_latency_context
        if context is not None:
            call_index = context.next_llm_call_index()
        else:
            # Direct callers can reuse the Conversation across separate executions.
            self.measurements.unscoped_llm_call_index += 1
            call_index = self.measurements.unscoped_llm_call_index
        return _CallTrace(
            context=context,
            index=call_index,
            kind=call_kind,
            turn_index=turn_idx,
            started_ms=monotonic_ms(),
            provider_model=self.run.model_id(),
            comparison_run_id=self.run.run_id
            or (context.run_id if context is not None else None)
            or (self.run.model.phase.run_id if self.run.model is not None else None)
            or f"unscoped-call-{call_index}",
        )

    def observe(
        self,
        request: AssembledRequest,
        *,
        call_kind: str,
        turn_idx: int,
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[Any]:
        """Wrap every provider stream with run-correlated, content-free timings."""
        tools = request.source.tool_specs
        call = self.start_call(call_kind, turn_idx)
        done: LLMTurnDone | None = None
        call.log(
            "llm_stream_start",
            call_kind=call_kind,
            turn_idx=turn_idx,
            messages=len(request.messages),
            tools=len(tools or []),
            model=self.run.model_id(),
        )
        try:
            for event in self.sampling.stream(
                request.messages,
                source=request.source,
                diagnostic_callback=call.transport,
                request_observer=lambda current, attempt, settings: self._observe_request(
                    call, tools, current, attempt, settings
                ),
                trace_context_builder=lambda attempt: call.trace_context(
                    self.run, self._session.session_id, attempt
                ),
                comparison_witness_builder=lambda: call.comparison.previous_witness,
                image_only_completion=(
                    call_kind == "tool_continuation"
                    and self.run.model is not None
                    and self.run.model.phase.image_tool_batch_delivered
                ),
                cancel_check=cancel_check,
            ):
                call.record_event(event)
                if isinstance(event, LLMTurnDone):
                    done = event
                    self._record_final_wire(call, event)
                yield event
        except BaseException as exc:
            call.failed(exc)
            raise
        else:
            call.completed(done)

    def _skill_scope(self) -> dict[str, Any] | None:
        skill_snapshot = self.skills.snapshot
        if skill_snapshot is None:
            return None
        return {
            "catalog_fingerprint": skill_snapshot.rendered_catalog.fingerprint,
            "selections": [
                {
                    "id": selection.id,
                    "expected_version": selection.expected_version,
                }
                for selection in self.skills.selections
            ],
            "activations": [
                {
                    "id": activation.record.id,
                    "version": activation.version,
                    "package_version": activation.package_version,
                }
                for activation in skill_snapshot.activations
            ],
        }

    def _observe_request(
        self,
        call: _CallTrace,
        tools: list[dict[str, Any]] | None,
        current_messages: list[dict[str, Any]],
        recovery_attempt: int,
        request_overrides: dict[str, Any],
    ) -> None:
        """Bind each rebuilt request to its own comparison before constructing the wire context."""
        current_input_position, current_memory_positions = (
            self.context.current_turn_memory_trace_positions()
        )
        trace = self._prompt_cache_trace_tracker.begin(
            messages=current_messages,
            message_domains=self.context.prompt_item_domains(current_messages),
            current_input_position=current_input_position,
            current_memory_positions=current_memory_positions,
            tools=tools,
            provider_model=call.provider_model,
            api_base=None,
            prompt_cache_key=self._session.session_id,
            persona_id=self._session.current_persona_id,
            settings={
                **request_overrides,
                "__agent_friend_reasoning_preset": (self.run.model_config().reasoning_preset),
            },
            model_route={
                "requested_model": self.run.model_id(),
                "provider_model": call.provider_model,
            },
            skills=self._skill_scope(),
        )
        call.request = trace
        call.comparison = self._prompt_cache_trace_tracker.comparison_for(
            trace, run_id=call.comparison_run_id, source=self.run.comparison_source
        )
        notes = self.measurements.last_context_notes
        call.log(
            "llm_request_start",
            recovery_attempt=recovery_attempt,
            call_kind=call.kind,
            turn_idx=call.turn_index,
            messages=len(current_messages),
            tools=len(tools or []),
            model=self.run.model_id(),
            provider_model=call.provider_model,
            context_strategy=notes.get("final_strategy"),
            checkpoint_status=notes.get("checkpoint_status"),
            checkpoint_version=notes.get("checkpoint_version"),
            dropped_count=notes.get("dropped_count"),
            request_overhead_tokens=notes.get("request_overhead_tokens"),
            input_token_estimate=notes.get("token_estimate"),
            estimation_mode=notes.get("estimation_mode"),
            anchor_input_tokens=notes.get("anchor_input_tokens"),
            incremental_tokens=notes.get("incremental_tokens"),
            anchor_fallback_reason=notes.get("anchor_fallback_reason"),
            continuation_generation=self._session_model_history.generation,
            continuation_disposition=self.pending.model_history_disposition(),
            rebase_reason=self.pending.model_history_rebase_reason(),
            comparison_scope=call.comparison.scope,
            comparison_precision=call.comparison.precision,
            cross_turn_relation=call.comparison.coarse_relation,
            first_divergence_domain=call.comparison.first_divergence_domain,
            **trace.log_fields(),
        )
        _log_prompt_cache(
            trace,
            session_id=self._session.session_id,
            run_id=self.run.run_id,
            call=call,
            recovery_attempt=recovery_attempt,
            model_id=self.run.model_id(),
        )

    def _record_final_wire(self, call: _CallTrace, event: LLMTurnDone) -> None:
        """Capture only a completed provider request, before its usage is consumed."""
        diagnostics, usage = event.diagnostics, event.usage
        disposition, reason = self.pending.accept_wire_relation(diagnostics)

        witness = diagnostics.request_witness if diagnostics else None
        if call.request is not None:
            durable = self._prompt_cache_trace_tracker.finish(
                call.request,
                cache_state=usage.cache_reporting_state if usage else "unavailable",
                run_id=call.comparison_run_id,
                witness=witness,
                input_tokens=usage.prompt_tokens if usage else None,
                response_model=diagnostics.response_model if diagnostics else None,
                source=self.run.comparison_source,
            )
            durable.update(
                comparison_scope=call.comparison.scope,
                comparison_precision=call.comparison.precision,
                comparison=call.comparison.observation_fields(),
            )
            if usage is not None:
                durable.update(_usage_sources(usage))
            if diagnostics is not None:
                durable.update(_wire_fields(diagnostics))
                durable.update(
                    provider_system_fingerprint=diagnostics.system_fingerprint,
                    service_tier=diagnostics.service_tier,
                )
                if diagnostics.cache_observation is not None:
                    durable["observation"] = dict(diagnostics.cache_observation)
            durable.update(
                continuation_generation=self._session_model_history.generation,
                continuation_disposition=disposition,
                rebase_reason=reason,
            )
            self.usage.last_prompt_cache_diagnostics = durable
        self.pending.note_final_wire(witness, self.usage.last_prompt_cache_diagnostics)
