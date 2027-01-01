"""Bounded compaction of complete response/tool groups within a running task."""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from time import perf_counter
from uuid import uuid4

from llm_providers.errors import LLMIncompleteResponseError, LLMOutputBudgetExhaustedError

from llm_providers import (
    LLMContextWindowError,
    LLMEmptyResponseError,
    LLMError,
    LLMNetworkError,
    LLMTransientProviderError,
    LLMUnsupportedParameterError,
    ModelCallControl,
    ModelCallTraceContext,
    ModelRequest,
    OperationRequestLineageTracker,
    get_model_capabilities,
)

from ..messages import Message
from .budget import assess_request_budget, estimate_request_tokens
from .checkpoints import checkpoint_prefix_digest, summary_message, with_summary_coverage
from .errors import ContextCompactionUnavailableError
from .protocol import (
    MAX_SUMMARY_REQUESTS,
    BuildResult,
    CompactionControl,
    CompactionRecord,
    RuntimeContext,
)
from .summary_budget import (
    summary_generation_tokens,
    summary_output_exhausted,
    summary_target_tokens,
)
from .summary_generation import generate_summary
from .summary_prompt import build_summary_messages, render_transcript, strip_analysis
from .summary_retry import oldest_safe_turn, summary_input_rejected
from .task_anchor import (
    TASK_ANCHOR_VERSION,
    anchor_content_digest,
    task_anchor_message,
)
from .tool_projection import ToolProjectionStats, compact_tool_results
from .turns import (
    preserve_latest_skill_catalog,
    recent_turn_start_candidates,
    safe_compaction_boundaries,
)
from .usage_anchor import InputEstimate

Assemble = Callable[[list[Message]], list[Message]]
logger = logging.getLogger(__name__)


def _failure(reason: str) -> ContextCompactionUnavailableError:
    return ContextCompactionUnavailableError("会话压缩未完成，已保留原历史。", reason=reason)


def _fingerprint(messages: list[Message]) -> str:
    # The diagnostic stores only the digest; never opaque payloads or source text.
    return sha256(
        json.dumps(
            [
                {
                    **message.to_openai(),
                    "reasoning": message.meta.get("provider_reasoning_state"),
                }
                for message in messages
            ],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def _goal_index(history: list[Message], control: CompactionControl) -> int:
    user = control.current_user
    if user is None:
        return len(history)
    for index, message in enumerate(history):
        if message.uuid == user.uuid or (
            message.role == "user" and message.meta.get("source_user_event_uuid") == user.uuid
        ):
            return index
    return len(history)


def _select_prefix(
    history: list[Message],
    assemble: Assemble,
    runtime: RuntimeContext,
    control: CompactionControl,
    target_tokens: int,
    has_new_user_input: bool,
) -> tuple[int, Message | None, bool]:
    started = perf_counter()
    assessments = 0
    assessment_seconds = 0.0
    outcome = "failed"
    selected_cut = 0
    try:
        runtime.check_cancelled()
        assessor = (
            runtime.candidate_assessment_factory()
            if runtime.candidate_assessment_factory is not None
            else lambda messages: assess_request_budget(messages, runtime)
        )

        def assess(messages: list[Message]) -> InputEstimate:
            nonlocal assessments, assessment_seconds
            assessments += 1
            assessment_started = perf_counter()
            try:
                return assessor(messages)
            finally:
                assessment_seconds += perf_counter() - assessment_started

        selected = _select_prefix_candidate(
            history,
            assemble,
            replace(runtime, request_assessment=assess),
            control,
            target_tokens,
            has_new_user_input,
        )
        selected_cut = selected[0]
        outcome = "selected"
        return selected
    finally:
        logger.info(
            "context_compaction_selection session=%s run=%s duration_ms=%.3f "
            "assessment_ms=%.3f assessments=%s history_messages=%s selected_cut=%s outcome=%s",
            runtime.session_id,
            runtime.run_id,
            (perf_counter() - started) * 1000,
            assessment_seconds * 1000,
            assessments,
            len(history),
            selected_cut,
            outcome,
        )


def _select_prefix_candidate(
    history: list[Message],
    assemble: Assemble,
    runtime: RuntimeContext,
    control: CompactionControl,
    target_tokens: int,
    has_new_user_input: bool,
) -> tuple[int, Message | None, bool]:
    try:
        boundaries = safe_compaction_boundaries(history)
    except ValueError as exc:
        raise _failure("tool_transaction_pending") from exc
    # Re-summarizing the previous summary alone cannot advance the window. A
    # newly folded summary/anchor also lacks a raw event at that synthetic cut.
    first_source = next(
        (
            i
            for i, item in enumerate(history)
            if not item.meta.get("model_only")
            and item.meta.get("synthetic")
            not in {"context_summary", "skill_catalog_state", "model_context"}
        ),
        len(history),
    )
    valid = {cut for cut in boundaries if cut > first_source}
    if not valid:
        raise _failure("nothing_to_compact")
    ordinary = [
        cut for cut in recent_turn_start_candidates(history) if cut < len(history) and cut in valid
    ]
    if has_new_user_input and len(history) in valid:
        ordinary.append(len(history))
    goal_index = _goal_index(history, control)
    pinned = task_anchor_message(control.current_user) if control.current_user else None
    placeholder = Message(role="system", content="S" * max(1, math.ceil(target_tokens / 0.75)))
    threshold = runtime.budget.trigger_threshold
    target = int(threshold * 0.7)

    def choose(cuts: list[int], task_internal: bool) -> tuple[int, Message | None, bool] | None:
        possible: tuple[int, Message | None, bool] | None = None
        short_summary_possible: tuple[int, Message | None, bool] | None = None
        for cut in cuts:
            runtime.check_cancelled()
            anchor = pinned if cut > goal_index else None
            if task_internal and not has_new_user_input and control.current_user is not None:
                # Older rollouts did not bind rendered user UUIDs to business
                # UUIDs. Pin the known business goal without guessing that map.
                anchor = pinned
            retained = preserve_latest_skill_catalog(history, history[cut:])
            candidate = assemble([placeholder, *([anchor] if anchor else []), *retained])
            assessment = assess_request_budget(candidate, runtime)
            if not assessment.unknown_components and assessment.tokens <= threshold:
                possible = (cut, anchor, task_internal)
                if assessment.tokens <= target:
                    return possible
            else:
                # The retained-text target is a reserve, not a minimum summary
                # size. A short valid summary may fit when the placeholder does
                # not; the actual complete candidate is checked again below.
                mandatory = assess_request_budget(
                    assemble([*([anchor] if anchor else []), *retained]), runtime
                )
                if not mandatory.unknown_components and mandatory.tokens < threshold:
                    short_summary_possible = (cut, anchor, task_internal)
        return possible or short_summary_possible

    choice = choose(ordinary, False)
    if choice is not None:
        return choice
    capable = (
        get_model_capabilities(runtime.llm_client).context_checkpoint_mode
        == "replace_complete_groups"
    )
    if not capable:
        raise _failure("checkpoint_unsupported")
    # Inner-world history has no user task to pin. The provider capability and
    # completed-response/tool boundaries above still govern every checkpoint.
    if control.current_user is None and not has_new_user_input and not runtime.autonomous_inner:
        raise _failure("task_source_unavailable")
    choice = choose(sorted(valid.difference(ordinary)), True)
    if choice is not None:
        return choice
    minimum = assess_request_budget(assemble([pinned] if pinned else []), runtime)
    if not minimum.input_cost_known or minimum.is_upper_bound:
        raise _failure("input_cost_unknown")
    raise _failure("retained_context_over_budget")


def _summary_request(
    source_text: str, goal: Message | None, target_tokens: int
) -> list[dict[str, str]]:
    sections = []
    if goal is not None:
        sections.append("【资料分区：当前业务目标来源】\n" + render_transcript([goal]))
    sections.append("【资料分区：接续的原始记录】\n" + source_text)
    return build_summary_messages("\n\n".join(sections), target_tokens=target_tokens)


def _summarize_prefix(
    prefix: list[Message],
    runtime: RuntimeContext,
    control: CompactionControl,
    target_tokens: int,
    prompt_version: int,
    lineage_tracker: OperationRequestLineageTracker,
    *,
    tail: list[Message] | None = None,
    protect_last_history_turn: bool = True,
) -> tuple[str, list[Message]]:
    preparation_started = perf_counter()
    # Boundaries are computed before excluding model-only projection items. No
    # omitted task transaction may be silently claimed as summarized coverage.
    boundaries = set(safe_compaction_boundaries(prefix))
    if len({m.uuid for m in prefix}) != len(prefix):
        raise _failure("source_changed")
    source_keys = tuple(
        sha256(
            json.dumps(message.to_dict(), ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        for message in prefix
    )

    def reuse_key(skipped: tuple[tuple[str, ...], ...]) -> str:
        return sha256(
            json.dumps(
                (
                    control.source_fingerprint,
                    runtime.model_id,
                    id(runtime.llm_client),
                    prompt_version,
                    target_tokens,
                    runtime.budget.effective_window,
                    summary_generation_tokens(runtime, expanded=control.summary_output_retry_used),
                    control.current_user.to_dict() if control.current_user else None,
                    skipped,
                ),
                sort_keys=True,
                ensure_ascii=False,
            ).encode()
        ).hexdigest()

    retry_fingerprint: str | None = None
    # Render each record once, except for replacements on a proven input refusal.
    rendered: dict[str, str] = {}
    for message in prefix:
        runtime.check_cancelled()
        text = "" if message.meta.get("model_only") else render_transcript([message])
        if text:
            rendered[message.uuid] = text
    source = [message for message in prefix if message.uuid in rendered]
    if not source:
        raise _failure("nothing_to_compact")
    if (
        control.summary_text
        and source_keys == control.summarized_source
        and control.summary_reuse_key == reuse_key(control.omitted_turns)
    ):
        if control.validate_source is not None and not control.validate_source():
            raise _failure("source_changed")
        omitted = {uid for turn in control.omitted_turns for uid in turn}
        return control.summary_text, [item for item in source if item.uuid not in omitted]

    def request_for(items: list[Message]) -> list[dict[str, str]]:
        return _summary_request(
            "\n".join(rendered[item.uuid] for item in items), control.current_user, target_tokens
        )

    def shorter_tool_transcript() -> dict[str, str]:
        # Preserve the identities in the coverage record. Only this retry sees
        # placeholders for the prefix, so it needs no durable tool edit.
        reduced, edit = compact_tool_results(
            prefix + (tail or []),
            runtime,
            end=len(prefix),
            protect_last_history_turn=protect_last_history_turn,
        )
        if edit is None:
            return {}
        changed = set(edit.newly_cleared_result_uuids)
        return {
            message.uuid: render_transcript([message])
            for message in reduced
            if message.uuid in changed and message.uuid in rendered
        }

    skipped: tuple[tuple[str, ...], ...] = ()
    cleared = 0

    def validate_shortened_source() -> None:
        if (
            (skipped or cleared)
            and control.validate_source is not None
            and not control.validate_source()
        ):
            raise _failure("source_changed")

    request_messages = request_for(source)
    while True:
        runtime.check_cancelled()
        validate_shortened_source()
        if control.summary_requests >= MAX_SUMMARY_REQUESTS:
            raise _failure("summary_attempt_limit")
        generation_tokens = summary_generation_tokens(
            runtime, expanded=control.summary_output_retry_used
        )
        if generation_tokens <= 0:
            raise _failure("summary_output_budget_exhausted")
        fingerprint = sha256(
            json.dumps(request_messages, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()
        if fingerprint in control.attempted_inputs and fingerprint != retry_fingerprint:
            raise _failure("compaction_no_progress")
        retry_fingerprint = None
        control.attempted_inputs.add(fingerprint)
        control.summary_requests += 1
        lineage = lineage_tracker.begin(
            session_id=runtime.session_id,
            operation="context_compaction",
            call_kind="summary_generation",
            prompt_contract_revision=str(prompt_version),
        )
        logger.info(
            "context_compaction_summary_prepared session=%s run=%s attempt=%s "
            "duration_ms=%.3f source_count=%s omitted_turns=%s input_chars=%s",
            runtime.session_id,
            runtime.run_id,
            control.summary_requests,
            (perf_counter() - preparation_started) * 1000,
            len(source),
            len(skipped),
            sum(len(message["content"]) for message in request_messages),
        )
        request = ModelRequest(
            messages=list(request_messages),
            settings={"max_tokens": generation_tokens},
            control=ModelCallControl(
                cancel_check=runtime.cancel_check,
                retry_limit=0,
                previous_request_witness=lineage.previous_witness,
                trace_context=ModelCallTraceContext(
                    operation="context_compaction",
                    surface=runtime.surface,
                    run_id=runtime.run_id,
                    session_id=runtime.session_id,
                    call_kind="summary_generation",
                    call_index=control.summary_requests,
                    recovery_attempt=control.summary_requests - 1,
                    comparison_scope=lineage.scope,
                    comparison_precision=lineage.precision,
                    comparison=lineage.comparison_fields(),
                ),
            ),
        )
        try:
            response = generate_summary(runtime.llm_client, request)
        except LLMContextWindowError as exc:
            runtime.check_cancelled()
            if not summary_input_rejected(request, exc):
                raise _failure("summary_context_window_exceeded") from exc
            if control.summary_requests >= MAX_SUMMARY_REQUESTS:
                raise _failure("summary_attempt_limit") from exc
            replacements = {} if cleared or skipped else shorter_tool_transcript()
            if replacements:
                rendered.update(replacements)
                cleared = len(replacements)
            else:
                turn = oldest_safe_turn(prefix, tail or [], boundaries, control, len(skipped))
                if turn is None:
                    raise _failure("summary_input_too_large") from exc
                source = [item for item in source if item.uuid not in turn]
                if not any(item.meta.get("synthetic") != "context_summary" for item in source):
                    raise _failure("summary_input_too_large") from exc
                skipped += (turn,)
            shorter = request_for(source)
            before = sum(len(item["content"]) for item in request_messages)
            after = sum(len(item["content"]) for item in shorter)
            if after >= before:
                raise _failure("compaction_no_progress") from exc
            request_messages = shorter
            logger.info(
                "summary_input_retry session=%s run=%s attempt=%s input_chars=%s next_chars=%s "
                "omitted_turns=%s cleared_tools=%s",
                runtime.session_id,
                runtime.run_id,
                control.summary_requests,
                before,
                after,
                len(skipped),
                cleared,
            )
            continue
        except (LLMNetworkError, LLMTransientProviderError) as exc:
            runtime.check_cancelled()
            if control.summary_transient_retry_used:
                raise _failure("llm_error") from exc
            control.summary_transient_retry_used = True
            retry_fingerprint = fingerprint
            continue
        except LLMUnsupportedParameterError as exc:
            runtime.check_cancelled()
            raise _failure("unsupported_model_parameter") from exc
        except (LLMIncompleteResponseError, LLMOutputBudgetExhaustedError) as exc:
            runtime.check_cancelled()
            exhausted = summary_output_exhausted(exc)
            expanded_tokens = summary_generation_tokens(runtime, expanded=True)
            if (
                exhausted
                and not control.summary_output_retry_used
                and expanded_tokens > generation_tokens
                and control.summary_requests < MAX_SUMMARY_REQUESTS
            ):
                control.summary_output_retry_used = True
                retry_fingerprint = fingerprint
                continue
            raise _failure(
                "summary_output_budget_exhausted" if exhausted else "summary_incomplete"
            ) from exc
        except LLMEmptyResponseError as exc:
            runtime.check_cancelled()
            raise _failure("empty_summary") from exc
        except LLMError as exc:
            runtime.check_cancelled()
            raise _failure("llm_error") from exc
        except Exception as exc:
            # Cancellation remains owned by the supplied cancellation token and
            # must escape unchanged, including cancellation during stream reads.
            runtime.check_cancelled()
            raise _failure("llm_error") from exc
        finally:
            # Subsequent preparation timings exclude provider wait and retries.
            preparation_started = perf_counter()
        runtime.check_cancelled()
        lineage_tracker.complete(lineage, response)
        validate_shortened_source()
        summary = strip_analysis(response.text).strip()
        if not summary:
            raise _failure("empty_summary")
        control.summarized_source = source_keys
        control.summary_text = summary
        control.omitted_turns = skipped
        control.summary_tool_results_cleared = cleared
        control.summary_reuse_key = reuse_key(skipped)
        return summary, source


def compact_task_history(
    history: list[Message],
    assemble: Assemble,
    runtime: RuntimeContext,
    *,
    has_new_user_input: bool,
    projection: ToolProjectionStats,
    activity_id: str,
    prompt_version: int,
    lineage_tracker: OperationRequestLineageTracker,
) -> BuildResult:
    """Produce a candidate only; Conversation owns acceptance and durable commit."""
    control = runtime.compaction_control
    if control is None:
        raise ValueError("compaction_control_required")
    if not history:
        raise _failure("nothing_to_compact")
    target_tokens = summary_target_tokens(runtime)
    cut, anchor, task_internal = _select_prefix(
        history, assemble, runtime, control, target_tokens, has_new_user_input
    )
    prefix, tail = history[:cut], history[cut:]
    summary, summary_source = _summarize_prefix(
        prefix,
        runtime,
        control,
        target_tokens,
        prompt_version,
        lineage_tracker,
        tail=tail,
        protect_last_history_turn=not has_new_user_input,
    )
    summary_uuid = str(uuid4())
    tail, new_tool_context_edit = compact_tool_results(
        history, runtime, start=cut, protect_last_history_turn=not has_new_user_input
    )
    retained = preserve_latest_skill_catalog(history, tail)
    messages = assemble(
        [
            summary_message(summary, summary_uuid, activity_id),
            *([anchor] if anchor else []),
            *retained,
        ]
    )
    assessment = assess_request_budget(messages, runtime)
    if assessment.unknown_components:
        raise _failure("input_cost_unknown")
    if assessment.tokens > runtime.budget.trigger_threshold:
        raise _failure(
            "input_cost_unknown" if assessment.is_upper_bound else "summary_result_over_budget"
        )
    runtime.check_cancelled()
    candidate_fingerprint = _fingerprint(messages)
    if candidate_fingerprint == control.candidate_fingerprint:
        raise _failure("compaction_no_progress")
    control.candidate_fingerprint = candidate_fingerprint
    record = CompactionRecord(
        summary=summary,
        covered_through_uuid=prefix[-1].uuid,
        tokens_before=estimate_request_tokens(assemble(history), runtime),
        tokens_after=assessment.tokens,
        model=runtime.model_id,
        checkpoint_version=4 if anchor is not None else 3,
        summary_prompt_version=prompt_version,
        summary_source_from_uuid=prefix[0].uuid,
        retained_from_uuid=tail[0].uuid if tail else "",
        omitted_before_count=0,
        effective_window=runtime.budget.effective_window,
        calibration_factor=runtime.calibration_factor,
        trigger_reason=runtime.trigger_reason,
        summary_attempts=control.summary_requests,
        tool_results_truncated=projection.truncated,
        activity_id=activity_id,
        scope="model",
        summary_message_uuid=summary_uuid,
        model_prefix_sha256=checkpoint_prefix_digest(message.uuid for message in prefix),
        task_anchor_uuid=anchor.uuid if anchor else "",
        source_user_event_uuid=str(anchor.meta["source_user_event_uuid"]) if anchor else "",
        source_user_sha256=str(anchor.meta["source_user_sha256"]) if anchor else "",
        task_anchor_sha256=anchor_content_digest(anchor) if anchor else "",
        task_anchor_version=TASK_ANCHOR_VERSION if anchor else 0,
    )
    return BuildResult(
        messages=messages,
        new_compaction=with_summary_coverage(
            record, prefix, control.omitted_turns, runtime.prior_summary, summary_source
        ),
        new_tool_context_edit=new_tool_context_edit,
        notes={
            "context_strategy": "summarizing",
            "compacted": True,
            "summary_input": "trimmed_prefix"
            if control.omitted_turns or control.summary_tool_results_cleared
            else "full_prefix",
            "summary_tool_results_cleared": control.summary_tool_results_cleared,
            "summary_omitted_turns": len(control.omitted_turns),
            "token_estimate": assessment.tokens,
            "summary_attempts": control.summary_requests,
            "summary_segments": 1,
            "summary_target_tokens": target_tokens,
            "summary_output_retry_used": control.summary_output_retry_used,
            "task_internal_compaction": task_internal,
            "source_fingerprint": control.source_fingerprint,
            "tool_results_truncated": projection.truncated,
            "tool_results_omitted": 0,
            **projection.clearing_notes(new_tool_context_edit),
            "final_strategy": "summary",
        },
    )
