"""Input estimation, calibration and usage attributed to the accepted request."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from llm_providers.multimodal.chat_images import project_tool_image_transport
from llm_providers.multimodal.tool_images import supports_tool_images

from llm_providers import (
    LLMTurnDone,
    ModelRuntimeConfig,
    ProviderReasoningState,
    get_model_capabilities,
    render_provider_reasoning_state,
)
from memory import (
    MemoryContext,
)

from ..attachments.input_projection import INPUT_PROJECTION_VERSION
from ..context import (
    estimate_tool_schema_tokens,
    make_budget_snapshot,
)
from ..context.candidate_budget import CandidateBudgetCache
from ..context.usage_anchor import (
    InputBudgetCache,
    InputEstimate,
    RequestMeasurement,
    UsageAnchor,
    digest,
    estimate_full_input,
    estimate_input,
)
from ..messages import Message
from ..sessions import (
    Event,
    Session,
)
from .context import _RECOVER_TOOL_RESULT_TOOL_NAME

if TYPE_CHECKING:
    from ..conversation import Conversation
    from .run import RunScope

logger = logging.getLogger("agent.conversation")


@dataclass
class SessionMeasurements:
    """Last accepted measurements and observations used across direct calls."""

    unscoped_llm_call_index: int = 0
    usage_anchor: UsageAnchor | None = None
    legacy_usage_event: Event | None = None
    last_input_tokens: int | None = None
    calibration_by_input: dict[str, float] = field(default_factory=dict)
    last_context_notes: dict[str, Any] = field(default_factory=dict)
    last_memory_context: MemoryContext | None = None


class Usage:
    def __init__(self, owner: Conversation, run: RunScope) -> None:
        self.run = run
        self.measurements = owner.measurements
        self._llm_client_factory = owner._llm_client_factory
        self._message_budget_renderer = owner._message_budget_renderer
        self._message_projector = owner._message_projector
        self._message_renderer = owner._message_renderer
        self._prompt_cache_trace_tracker = owner._prompt_cache_trace_tracker
        self._session = owner._session
        recorder = owner._rollout_recorder
        restored = self._session.restored_rollout
        self._usage_reset_through = (
            recorder.usage_reset_through_event_uuid
            if recorder is not None
            else restored.commit.usage_reset_through_event_uuid
            if restored is not None and restored.commit is not None
            else None
        )
        self._tool_registry = owner._tool_registry
        self.measurement: RequestMeasurement | None = None
        self.unreported_usage: dict[str, Any] | None = None
        self.last_prompt_cache_diagnostics: dict[str, Any] | None = None
        self.emergency_ratio = 1.0
        self.built_messages: list[Message] | None = None

    def attach_once(self, meta: dict[str, Any]) -> None:
        """A tool-only response records usage on its first durable tool item."""
        if self.unreported_usage is not None:
            meta["context_usage"] = dict(self.unreported_usage)
            self.unreported_usage = None

    def project_context_message(self, message: Message) -> Message:
        from ..context.command_projection import project_successful_command

        message = self._message_projector(message)
        if (
            self._tool_registry is not None
            and _RECOVER_TOOL_RESULT_TOOL_NAME in self._tool_registry
        ):
            message = project_successful_command(message)
        return message

    def render_context_message(
        self, message: Message, *, for_budget: bool = False
    ) -> dict[str, Any]:
        message = self.project_context_message(message)
        renderer = self._message_budget_renderer if for_budget else self._message_renderer
        rendered = message.to_openai() if renderer is None else renderer(message, self.run.client())
        raw_reasoning = message.meta.get("provider_reasoning_state")
        if isinstance(raw_reasoning, dict):
            state_run_id = message.meta.get("provider_reasoning_run_id")
            rendered = render_provider_reasoning_state(
                rendered,
                ProviderReasoningState.from_event_payload(raw_reasoning),
                config=self.run.model_config(),
                state_run_id=state_run_id if isinstance(state_run_id, str) else None,
                active_run_id=self.run.run_id,
            )
        return rendered

    def usage_scope(
        self,
        tools: list[dict[str, Any]] | None,
        settings: dict[str, Any] | None = None,
        *,
        compatibility_only: bool = False,
    ) -> str:
        if (
            self.measurements.usage_anchor is not None
            and self.measurements.usage_anchor.version == 3
        ):
            legacy_event = self.measurements.legacy_usage_event
            if legacy_event is not None:
                self.upgrade_usage_anchor(legacy_event)
        client = self.run.client()
        spec = getattr(client, "spec", None)
        identity = {
            "session": self._session.session_id,
            "route": self.run.route_identity(),
            "reasoning": self.run.model_config().reasoning_preset,
            "replay_scope": getattr(spec, "reasoning_replay_scope", None),
            "attachment_profile": getattr(spec, "attachment_profile", None),
            "attachment_input_projection": INPUT_PROJECTION_VERSION,
            "defaults": getattr(spec, "defaults", None),
            "responses": repr(getattr(spec, "responses", None)),
            "input_usage_scope": get_model_capabilities(client).input_usage_scope,
            **({} if compatibility_only else {"tools": tools or []}),
            "settings": settings or {},
        }
        self.upgrade_attachment_usage_anchor(identity)
        if compatibility_only:
            from ..context.input_identity import input_compatibility_scope

            return input_compatibility_scope(identity)
        return digest(identity)

    def upgrade_attachment_usage_anchor(self, identity: dict[str, Any]) -> None:
        """Retain measured components across the known additive v2 -> v3 change."""
        anchor = self.measurements.usage_anchor
        event = self.measurements.legacy_usage_event
        if anchor is None or anchor.version != 4 or event is None:
            return
        usage = event.meta.get("context_usage")
        if (
            INPUT_PROJECTION_VERSION != "session-files-v3"
            or not isinstance(usage, dict)
            or usage.get("attachment_input_projection") != "session-files-v2"
        ):
            return
        from ..context.input_identity import input_compatibility_scope

        previous = {**identity, "attachment_input_projection": "session-files-v2"}
        if anchor.compatibility_scope == input_compatibility_scope(previous):
            # v3 adds assistant file references; user projection, transport and
            # token accounting are unchanged. Actual rendered component hashes
            # still charge changed text/files and reserve unseen opaque inputs.
            # Every other input identity field must match the persisted scope.
            self.measurements.usage_anchor = replace(
                anchor, compatibility_scope=input_compatibility_scope(identity)
            )

    def input_calibration_key(self, messages: list[Message]) -> str:
        kinds = {"session_file" for message in messages for ref in message.attachments}
        if any(message.images for message in messages):
            kinds.add("tool_image")
        return digest(
            {
                "model": self.run.model_id(),
                "route": self.run.route_identity(),
                "projection": INPUT_PROJECTION_VERSION,
                "kinds": sorted(kinds),
            }
        )

    def candidate_context_assessor(
        self, tools: list[dict[str, Any]] | None
    ) -> Callable[[list[Message]], InputEstimate]:
        """Prepare only local candidate inputs, scoped to one immutable search."""
        cache: CandidateBudgetCache | None = None
        identity: object = None

        def assess(messages: list[Message]) -> InputEstimate:
            nonlocal cache, identity
            client = self.run.client()
            current = (
                id(client),
                self.run.model_config(),
                self.run.run_id,
                self.usage_scope(tools),
                id(self.measurements.usage_anchor),
                id(self._message_projector),
                id(self._message_budget_renderer),
                getattr(client, "tool_images_rejected", False),
            )
            if current != identity:
                identity = current
                cache = (
                    CandidateBudgetCache(measure_images=supports_tool_images(client))
                    if self._message_budget_renderer is not None
                    else None
                )
            return self.estimate_context_input(messages, tools, preparation=cache)

        return assess

    def estimate_context_input(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        *,
        preparation: CandidateBudgetCache | None = None,
    ) -> InputEstimate:
        from ..context import estimate_tokens
        from ..context.budget import estimate_attachment_allowance

        calibration_key = self.input_calibration_key(messages)
        messages = [
            preparation.project(message, self.project_context_message)
            if preparation
            else self.project_context_message(message)
            for message in messages
        ]
        factor = self.measurements.calibration_by_input.get(calibration_key, 1.0)

        def fallback() -> int:
            return math.ceil(
                (estimate_tokens(messages) + estimate_tool_schema_tokens(tools)) * factor
            )

        # Only an explicitly local renderer may run during candidate selection.
        # It produces the same image blocks as sending, so already-measured images
        # match the usage anchor instead of receiving another fixed allowance.
        if self._message_budget_renderer is not None:
            rendered = [
                preparation.render(
                    message, lambda item: self.render_context_message(item, for_budget=True)
                )
                if preparation
                else self.render_context_message(message, for_budget=True)
                for message in messages
            ]
            return self.estimate_rendered_input(
                rendered, tools, calibration_key=calibration_key, preparation=preparation
            )
        # Custom renderers may upload: retain the conservative, no-I/O fallback.
        if any(message.attachments or message.images for message in messages):
            if self.measurements.usage_anchor is None or self.measurements.usage_anchor.version < 3:
                return InputEstimate(fallback(), "full_estimate", "attachments_pending_render")
            # Pure candidate projection: only unresolved attachment-bearing messages
            # receive a source allowance; unchanged text history can still reuse usage.
            rendered = []
            allowance = 0
            for message in messages:
                if message.attachments or message.images:
                    rendered.append(message.to_openai())
                    allowance += estimate_attachment_allowance([message])
                else:
                    rendered.append(self.render_context_message(message))
            estimate = self.estimate_rendered_input(
                rendered, tools, calibration_key=calibration_key
            )
            return replace(
                estimate,
                tokens=estimate.tokens + allowance,
                delta_tokens=estimate.delta_tokens + allowance,
                reason="attachments_pending_render",
            )
        rendered = [self.render_context_message(message) for message in messages]
        return self.estimate_rendered_input(
            rendered, tools, fallback_floor=fallback, calibration_key=calibration_key
        )

    def project_image_transport(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return project_tool_image_transport(messages, self.run.client())

    def estimate_rendered_input(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        settings: dict[str, Any] | None = None,
        *,
        fallback_floor: int | Callable[[], int] = 0,
        calibration_key: str | None = None,
        preparation: CandidateBudgetCache | None = None,
    ) -> InputEstimate:
        messages = self.project_image_transport(messages)
        cache = (
            preparation.budget
            if preparation
            else InputBudgetCache(measure_images=supports_tool_images(self.run.client()))
        )
        key = calibration_key or self.input_calibration_key(self.built_messages or [])
        factor = self.measurements.calibration_by_input.get(key, 1.0)

        def fallback() -> int:
            compatible = (
                self.measurements.usage_anchor is not None
                and self.measurements.usage_anchor.version >= 3
                and self.measurements.usage_anchor.compatibility_scope
                == self.usage_scope(tools, settings, compatibility_only=True)
            )
            floor = fallback_floor() if callable(fallback_floor) else fallback_floor
            return max(
                floor,
                math.ceil(
                    estimate_full_input(
                        messages,
                        tools,
                        unknown_token_reserve=max(1, self.run.client().context_window),
                        anchor=self.measurements.usage_anchor if compatible else None,
                        cache=cache,
                    )
                    * factor
                ),
            )

        # Only adapters which own the complete request may reuse input usage.
        # Explicit reasoning replay is accounted for by the delta estimator.
        input_usage_opaque = (
            get_model_capabilities(self.run.client()).input_usage_scope != "request"
        )
        result = estimate_input(
            messages,
            scope=self.usage_scope(tools, settings),
            anchor=None if input_usage_opaque else self.measurements.usage_anchor,
            fallback_tokens=fallback,
            compatibility_scope=self.usage_scope(tools, settings, compatibility_only=True),
            tools=tools,
            unknown_token_reserve=max(1, self.run.client().context_window),
            fallback_threshold=make_budget_snapshot(
                self.run.client().context_window,
                self.measurements.last_input_tokens,
                emergency_ratio=self.emergency_ratio,
            ).trigger_threshold,
            cache=cache,
        )
        return (
            replace(result, reason="opaque_provider_continuation")
            if input_usage_opaque and not result.unknown_components
            else result
        )

    def restore_context_usage(self) -> None:
        """从 active assistant event 恢复各模型最近的 usage 校准。"""
        # A repair leaves original business events intact, including observations
        # made against the discarded history. The cutoff survives later commits
        # and can point at an inactive event after a subsequent edit.
        # This projection scans the session. Resolve it once, not for every
        # historical usage record (which makes cold recovery quadratic).
        current_model = self._session.current_model
        anchor_candidate_seen = False
        for event in self._session.latest_usage_events(reset_through=self._usage_reset_through):
            usage = event.meta.get("context_usage")
            if not isinstance(usage, dict):
                continue
            self._prompt_cache_trace_tracker.restore(
                usage.get("cache_diagnostics"),
                finished_at_unix_ms=round(event.ts.timestamp() * 1000),
            )
            model = usage.get("model")
            factor = usage.get("calibration_factor")
            calibration_key = usage.get("calibration_key")
            prompt_tokens = usage.get("prompt_tokens")
            if model == current_model and not anchor_candidate_seen and "input_anchor" in usage:
                # Candidate only: prefix/scope verification happens against the
                # restored model history, never merely against the model label.
                self.measurements.usage_anchor = UsageAnchor.restore(usage["input_anchor"])
                self.measurements.legacy_usage_event = event
                anchor_candidate_seen = True
            if (
                isinstance(calibration_key, str)
                and len(calibration_key) == 64
                and calibration_key not in self.measurements.calibration_by_input
                and usage.get("attachment_input_projection") == INPUT_PROJECTION_VERSION
                and isinstance(factor, (int, float))
                and math.isfinite(float(factor))
            ):
                self.measurements.calibration_by_input[calibration_key] = min(
                    4.0, max(1.0, float(factor))
                )
            if (
                model == current_model
                and self.measurements.last_input_tokens is None
                and isinstance(prompt_tokens, int)
                and prompt_tokens > 0
            ):
                self.measurements.last_input_tokens = prompt_tokens

    def upgrade_usage_anchor(self, event: Event) -> None:
        """Verify a legacy scope before giving it the narrower v4 identity."""
        anchor = self.measurements.usage_anchor
        if anchor is None or anchor.version != 3:
            return
        preset = event.meta.get("reasoning_preset")
        if not isinstance(preset, str):
            # Tool request events before v4 did not store this field. Derive it
            # from the configuration active at that event, never today's choice.
            prefix = self._session.events[: self._session.events.index(event) + 1]
            preset = Session.from_events(prefix).current_model_config.reasoning_preset
        client = self.run.client()
        if preset != self.run.model_config().reasoning_preset:
            if self._llm_client_factory is None:
                return
            try:
                client = self._llm_client_factory(ModelRuntimeConfig(self.run.model_id(), preset))
            except Exception:
                return
        from llm_providers.binding import bind_language_model

        with bind_language_model(client) as bound:
            spec = getattr(bound, "spec", None)
            legacy: dict[str, Any] = {
                "session": self._session.session_id,
                "route": self.run.route_identity(bound),
                "reasoning": preset,
                "replay_scope": getattr(spec, "reasoning_replay_scope", None),
                "attachment_profile": getattr(spec, "attachment_profile", None),
                "defaults": getattr(spec, "defaults", None),
                "responses": repr(getattr(spec, "responses", None)),
                "input_usage_scope": get_model_capabilities(bound).input_usage_scope,
                "settings": {},
            }
            if digest(legacy) == anchor.compatibility_scope:
                from ..context.input_identity import input_compatibility_scope

                self.measurements.usage_anchor = replace(
                    anchor, version=4, compatibility_scope=input_compatibility_scope(legacy)
                )

    def consume_usage(self, ev: LLMTurnDone) -> None:
        """消费 :class:`LLMTurnDone.usage`，更新下一轮估算的真实锚点（009 M1）。

        provider 不透出 usage（``None``）时保留上次锚点，下轮估算退化到纯字符。
        """
        model_id = self.run.model_id()
        raw_estimate = int(self.measurements.last_context_notes.get("raw_request_tokens") or 0)
        calibration_key = self.input_calibration_key(self.built_messages or [])
        factor = self.measurements.calibration_by_input.get(calibration_key, 1.0)
        if ev.usage is not None and ev.usage.prompt_tokens > 0:
            self.measurements.last_input_tokens = ev.usage.prompt_tokens
            previous = factor
            if raw_estimate > 0:
                observed = ev.usage.prompt_tokens / raw_estimate
                factor = min(4.0, max(1.0, 0.75 * previous + 0.25 * observed))
            self.measurements.calibration_by_input[calibration_key] = factor
        pending_usage: dict[str, Any] = {
            "model": model_id,
            "attachment_input_projection": INPUT_PROJECTION_VERSION,
            "calibration_key": calibration_key,
        }
        request_measurement = self.measurement
        self.measurement = None
        if request_measurement is not None:
            reasoning = ev.reasoning_state or (
                ev.assistant_turn.reasoning_state if ev.assistant_turn is not None else None
            )
            self.measurements.usage_anchor = (
                UsageAnchor.from_usage(
                    request_measurement,
                    ev.usage,
                    reasoning_details=(
                        reasoning.payload
                        if reasoning is not None and reasoning.format == "reasoning_details"
                        else None
                    ),
                )
                if get_model_capabilities(self.run.client()).input_usage_scope == "request"
                else None
            )
            pending_usage["input_anchor"] = (
                self.measurements.usage_anchor.payload()
                if self.measurements.usage_anchor is not None
                else None
            )
        if ev.usage is not None:
            pending_usage.update(
                {
                    "prompt_tokens": ev.usage.prompt_tokens,
                    "cached_prompt_tokens": ev.usage.cached_prompt_tokens,
                    "cache_write_prompt_tokens": ev.usage.cache_write_prompt_tokens,
                    "input_other_prompt_tokens": ev.usage.input_other_prompt_tokens,
                    "cache_miss_prompt_tokens": ev.usage.cache_miss_prompt_tokens,
                    "usage_source": ev.usage.usage_source,
                    "input_total_prompt_tokens_source": (ev.usage.input_total_prompt_tokens_source),
                    "cached_prompt_tokens_source": ev.usage.cached_prompt_tokens_source,
                    "cache_write_prompt_tokens_source": (ev.usage.cache_write_prompt_tokens_source),
                    "input_other_prompt_tokens_source": (ev.usage.input_other_prompt_tokens_source),
                    "input_token_accounting": ev.usage.input_token_accounting,
                    "input_other_prompt_tokens_derived": (
                        ev.usage.input_other_prompt_tokens_derived
                    ),
                    "cache_miss_prompt_tokens_source": ev.usage.cache_miss_prompt_tokens_source,
                    "cache_miss_prompt_tokens_derived": (ev.usage.cache_miss_prompt_tokens_derived),
                    "raw_estimate": raw_estimate,
                    "calibration_factor": factor,
                }
            )
        if self.last_prompt_cache_diagnostics is not None:
            pending_usage["cache_diagnostics"] = dict(self.last_prompt_cache_diagnostics)
            self.last_prompt_cache_diagnostics = None
        elif ev.diagnostics is not None and ev.diagnostics.cache_observation is not None:
            pending_usage["cache_diagnostics"] = {
                "observation": dict(ev.diagnostics.cache_observation)
            }
        if len(pending_usage) > 1:
            self.unreported_usage = pending_usage

        usage = ev.usage
        cached = usage.cached_prompt_tokens if usage is not None else None
        hit_ratio = (
            cached / usage.prompt_tokens
            if usage is not None and cached is not None and usage.prompt_tokens > 0
            else None
        )
        cache_diagnostics = pending_usage.get("cache_diagnostics")
        if not isinstance(cache_diagnostics, dict):
            cache_diagnostics = {}
        logger.info(
            "[PromptCacheDbg] completion session_id=%s run_id=%s model=%s "
            "prompt_tokens=%s cached_prompt_tokens=%s cache_miss_prompt_tokens=%s "
            "hit_ratio=%s cache_reporting_state=%s usage_source=%s "
            "cached_prompt_tokens_source=%s cache_miss_prompt_tokens_source=%s "
            "cache_miss_prompt_tokens_derived=%s cache_key_present=%s "
            "cache_key_send_state=%s cache_namespace=%s "
            "cache_lineage=%s cache_idle_ms=%s previous_request_prefix_preserved=%s "
            "transport=%s request_bytes=%s request_fingerprint=%s "
            "stream_open_ms=%s first_chunk_ms=%s "
            "first_reasoning_delta_ms=%s provider_request_id=%s response_id=%s "
            "response_model=%s",
            self._session.session_id,
            self.run.run_id or "none",
            model_id,
            usage.prompt_tokens if usage is not None else "unavailable",
            cached if cached is not None else "unavailable",
            (
                usage.cache_miss_prompt_tokens
                if usage is not None and usage.cache_miss_prompt_tokens is not None
                else "unavailable"
            ),
            f"{hit_ratio:.4f}" if hit_ratio is not None else "unavailable",
            usage.cache_reporting_state if usage is not None else "unavailable",
            usage.usage_source if usage is not None and usage.usage_source else "unavailable",
            (
                usage.cached_prompt_tokens_source
                if usage is not None and usage.cached_prompt_tokens_source
                else "unavailable"
            ),
            (
                usage.cache_miss_prompt_tokens_source
                if usage is not None and usage.cache_miss_prompt_tokens_source
                else "unavailable"
            ),
            usage.cache_miss_prompt_tokens_derived if usage is not None else False,
            ev.diagnostics.cache_key_present if ev.diagnostics else None,
            ev.diagnostics.cache_key_send_state if ev.diagnostics else "unknown",
            cache_diagnostics.get("cache_namespace", "unavailable"),
            cache_diagnostics.get("cache_lineage", "unavailable"),
            cache_diagnostics.get("cache_idle_ms", "unavailable"),
            cache_diagnostics.get("previous_request_prefix_preserved", "unavailable"),
            cache_diagnostics.get("transport", "unavailable"),
            cache_diagnostics.get("request_bytes", "unavailable"),
            cache_diagnostics.get("request_fingerprint", "unavailable"),
            cache_diagnostics.get("stream_open_ms", "unavailable"),
            cache_diagnostics.get("first_chunk_ms", "unavailable"),
            cache_diagnostics.get("first_reasoning_delta_ms", "unavailable"),
            cache_diagnostics.get("provider_request_id", "unavailable"),
            cache_diagnostics.get("response_id", "unavailable"),
            cache_diagnostics.get("response_model", "unavailable"),
        )
