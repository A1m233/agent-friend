"""Coordinate sampling, tool continuations and finalization within one execution."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Generator, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from llm_providers import (
    LLMActivity,
    LLMRetryScheduled,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ProviderAssistantTurn,
    ProviderToolCall,
)

from ..conversation_events import (
    AssistantImage,
    AssistantImageStart,
    AssistantMessageEnd,
    AssistantMessageMetadata,
    AssistantMessagePhase,
    AssistantMessageReset,
    AssistantMessageStart,
    AssistantPhaseStatus,
    ContextCompactionStatus,
    ConversationEvent,
    ModelResponseStatus,
    TurnDone,
)
from ..latency import (
    log_voice_latency,
    monotonic_ms,
)
from ..sessions import (
    Event,
)
from ..tool_runtime import (
    ToolProgressTracker,
    ToolRunContext,
    ToolRunState,
)

if TYPE_CHECKING:
    from ..conversation import Conversation
    from .calls import ToolProposals
    from .context import ContextBuilder
    from .inputs import TurnInputs
    from .output import AssistantOutput
    from .pending import RequestCommit
    from .run import RunScope
    from .tools import ToolBatch
    from .trace import ModelTrace
    from .usage import Usage

logger = logging.getLogger("agent.conversation")


class TurnLoop:
    def __init__(
        self,
        owner: Conversation,
        run: RunScope,
        usage: Usage,
        pending: RequestCommit,
        inputs: TurnInputs,
        output: AssistantOutput,
        context: ContextBuilder,
        trace: ModelTrace,
        calls: ToolProposals,
        tools: ToolBatch,
    ) -> None:
        self.run = run
        self.usage = usage
        self.pending = pending
        self.inputs = inputs
        self.output = output
        self.context = context
        self.trace = trace
        self.calls = calls
        self.tools = tools
        self._cache_epoch = owner._cache_epoch
        self._memory = owner._memory
        self._rollout_recorder = owner._rollout_recorder
        self._session = owner._session
        self._session_model_context = owner._session_model_context
        self._session_model_history = owner._session_model_history
        self._tool_registry = owner._tool_registry
        self._voice_latency_context = owner._voice_latency_context
        self._voice_latency_disable_tools = owner._voice_latency_disable_tools
        self._voice_latency_llm_overrides = owner._voice_latency_llm_overrides

    def _adopt_pending(
        self, context: ToolRunContext, cancel_check: Callable[[], None] | None
    ) -> bool:
        additions = self.run.inputs.apply() if self.run.inputs is not None else ()
        if not additions:
            return False
        self.inputs.adopt(additions, context, cancel_check)
        return True

    def _seal(self) -> bool:
        inputs = self.run.inputs
        return inputs is None or inputs.buffer.try_seal()

    def drive(
        self,
        *,
        prepare_first_turn: Callable[[], Generator[ConversationEvent, None, list[dict[str, Any]]]],
        first_turn_prelude: Callable[[], Iterator[ConversationEvent]] | None = None,
        persona_name: str,
        persona_id: str | None,
        model_snapshot: str,
        runtime: ToolRunState,
        context: ToolRunContext,
        progress: ToolProgressTracker,
        current_turn_start_idx: int,
        user_turn: bool,
        cancel_check: Callable[[], None] | None,
    ) -> Iterator[ConversationEvent]:
        """Run the common model/tool continuation loop for send and edit-resend."""

        from ..memory_feed import CoreActionInputs

        action_inputs = (
            CoreActionInputs(self._session, current_turn_start_idx)
            if self._memory is not None
            else None
        )
        turn_idx = 0
        while True:
            self.run.check_cancel(cancel_check)
            inputs = self.run.inputs
            if self._adopt_pending(context, cancel_check):
                turn_idx = max(1, turn_idx)
            if turn_idx > 0:
                self.inputs.apply_received_deliveries()
                dimension = runtime.hard_limit(continuation=True)
                if dimension is not None:
                    runtime.mark_stopped("budget_exhausted", dimension)
                    yield from self.finalize_on_tool_run_stop(
                        persona_name=persona_name,
                        persona_id=persona_id,
                        model_snapshot=model_snapshot,
                        runtime=runtime,
                        user_turn=user_turn,
                        cancel_check=cancel_check,
                    )
                    return
                runtime.model_continuations += 1

            self.output.prepare_response()
            current_tc_acc: dict[int, dict[str, Any]] = {}
            tool_specs = (
                None
                if self._voice_latency_disable_tools
                else self.context.current_tool_specs()
                if self._tool_registry
                else None
            )
            if turn_idx == 0:
                canonical_messages = yield from prepare_first_turn()
                openai_messages = self.pending.prepare_history(
                    canonical_messages,
                    tools=tool_specs,
                    settings=self._voice_latency_llm_overrides,
                )
                if first_turn_prelude is not None:
                    yield from first_turn_prelude()
            else:
                reminder = runtime.soft_reminder()
                progress_advisory = progress.take_advisory()
                advisory_content = (
                    "\n\n".join(part for part in (reminder, progress_advisory) if part) or None
                )
                host_advisory = (
                    self.context.host_advisory_packet(advisory_content, kind="tool_progress")
                    if advisory_content is not None
                    else None
                )
                canonical_messages = (
                    (
                        yield from self.context.assemble_stream(
                            trailing_user=host_advisory,
                            tool_specs=tool_specs,
                            cancel_check=cancel_check,
                        )
                    )
                    if host_advisory
                    else (
                        yield from self.context.build_openai_messages_continuation_stream(
                            cancel_check=cancel_check
                        )
                    )
                )
                openai_messages = self.pending.prepare_history(
                    canonical_messages,
                    tools=tool_specs,
                    settings=self._voice_latency_llm_overrides,
                    host_advisory=host_advisory,
                )

            llm_start_ms = monotonic_ms()
            log_voice_latency(
                logger,
                self._voice_latency_context,
                "agent_llm_stream_start",
                session_id=self._session.session_id,
                turn_idx=turn_idx,
                tools=bool(tool_specs),
            )
            first_text_seen = False
            yield ModelResponseStatus(
                phase="waiting",
                after_tool=turn_idx > 0,
                attempt=1,
                max_attempts=1,
            )
            turn_done: LLMTurnDone | None = None
            sample_events = self.trace.observe(
                openai_messages,
                tools=tool_specs,
                call_kind="initial" if turn_idx == 0 else "tool_continuation",
                turn_idx=turn_idx,
                overrides=self._voice_latency_llm_overrides,
                user_turn=user_turn,
                cancel_check=cancel_check,
            )
            for event in inputs.sample(sample_events) if inputs else sample_events:
                if inputs is None:
                    self.run.check_cancel(cancel_check)
                if isinstance(
                    event,
                    (
                        ContextCompactionStatus,
                        AssistantMessageStart,
                        AssistantMessageEnd,
                        AssistantMessageReset,
                        AssistantMessagePhase,
                        AssistantMessageMetadata,
                        AssistantImage,
                        AssistantImageStart,
                        AssistantPhaseStatus,
                    ),
                ):
                    yield event
                elif isinstance(event, LLMTextDelta):
                    if not first_text_seen:
                        first_text_seen = True
                        log_voice_latency(
                            logger,
                            self._voice_latency_context,
                            "agent_first_llm_text_delta",
                            session_id=self._session.session_id,
                            turn_idx=turn_idx,
                            elapsed_ms=monotonic_ms() - llm_start_ms,
                            chars=len(event.text),
                        )
                    yield self.output.phase_text_delta(event)
                elif isinstance(event, LLMActivity):
                    yield ModelResponseStatus(
                        phase=event.kind,
                        after_tool=turn_idx > 0,
                    )
                elif isinstance(event, LLMToolCallDelta):
                    self.calls.accumulate_tool_call_delta(current_tc_acc, event)
                elif isinstance(event, LLMRetryScheduled):
                    current_tc_acc.clear()
                    yield ModelResponseStatus(
                        phase="retrying",
                        after_tool=turn_idx > 0,
                        attempt=event.attempt,
                        max_attempts=event.max_attempts,
                    )
                elif isinstance(event, LLMTurnDone):
                    self.usage.consume_usage(event)
                    turn_done = event

            if inputs is not None and inputs.preempted:
                self.output.settle_response()
                turn_idx += 1
                continue
            tool_calls = self.calls.finalize_tool_calls(current_tc_acc)

            current_text = self.output.response_text
            completed_assistant_turn = (
                turn_done.assistant_turn
                if turn_done is not None and turn_done.assistant_turn is not None
                else ProviderAssistantTurn(
                    content=current_text or None,
                    tool_calls=tuple(
                        ProviderToolCall(
                            index=int(item.get("response_item_index") or 0),
                            tool_call_id=str(item.get("id") or ""),
                            tool_name=str(item.get("name") or ""),
                            arguments_json=str(item.get("arguments_json") or ""),
                        )
                        for item in tool_calls
                    ),
                    reasoning_state=(turn_done.reasoning_state if turn_done is not None else None),
                    text_items=(self.run.model.phase.provider_items() if self.run.model else ()),
                )
            )

            assistant_event: Event | None = None
            if current_text:
                assistant_event = self.output.append_assistant_event(
                    current_text,
                    partial=False,
                    persona_name=persona_name,
                    persona_id=persona_id,
                    model=model_snapshot,
                )
                self.output.settle_response()

            if turn_done is not None and turn_done.reasoning_state is not None:
                self.output.append_provider_reasoning_event(turn_done.reasoning_state)

            self._session_model_history.append_provider_assistant(
                completed_assistant_turn,
                timestamp=(
                    assistant_event.ts if assistant_event is not None else datetime.now(UTC)
                ),
                event_uuid=(assistant_event.uuid if assistant_event is not None else None),
                item_event_uuids=self.output.assistant_event_ids(),
                run_id=self.run.run_id,
            )
            self._session_model_history.note_active_events(self._session)

            rejected_calls = [
                item
                for item in tool_calls
                if item.get("execution_disposition") == "rejected_before_execution"
            ]
            if rejected_calls:
                logger.warning(
                    "Rejected model tool-call items before execution: session_id=%s "
                    "run_id=%s model=%s rejected=%d error_codes=%s argument_shapes=%s",
                    self._session.session_id,
                    self.run.run_id or "none",
                    self.run.model_id(),
                    len(rejected_calls),
                    sorted({str(item.get("error_code") or "unknown") for item in rejected_calls}),
                    json.dumps(
                        self.calls.tool_call_shape_summary(current_tc_acc),
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                )

            if not tool_calls:
                if not self._seal():
                    turn_idx += 1
                    continue
                self.inputs.apply_received_deliveries()
                if self._rollout_recorder is not None:
                    self._rollout_recorder.commit(
                        history=self._session_model_history,
                        model_context=self._session_model_context,
                        cache_epoch=self._cache_epoch,
                        boundary="assistant_completed",
                        turn_terminal=True,
                    )
                if not current_text:
                    # A tool-free empty turn is handled by provider recovery before this
                    # point. Keep the session free of zero-content assistant messages.
                    self.usage.unreported_usage = None
                refused = any(
                    part.kind == "refusal"
                    for item in completed_assistant_turn.text_items
                    for part in item.content_parts
                )
                yield self.done(runtime, "refusal" if refused else "end_turn")
                return
            yield from self.tools.execute(
                tool_calls,
                read_action_input=action_inputs.for_request() if action_inputs else None,
                runtime=runtime,
                context=context,
                progress=progress,
                current_turn_start_idx=current_turn_start_idx,
                cancel_check=cancel_check,
            )
            if runtime.stop_reason is not None:
                yield from self.finalize_on_tool_run_stop(
                    persona_name=persona_name,
                    persona_id=persona_id,
                    model_snapshot=model_snapshot,
                    runtime=runtime,
                    user_turn=user_turn,
                    cancel_check=cancel_check,
                )
                return
            turn_idx += 1

    @staticmethod
    def done(runtime: ToolRunState, reason: str = "end_turn") -> TurnDone:
        return TurnDone(
            stop_reason=reason,
            total_tool_calls=runtime.total_tool_calls,
            tool_call_items=runtime.tool_call_items,
            model_calls=runtime.model_calls,
            model_continuations=runtime.model_continuations,
            elapsed_seconds=runtime.elapsed_seconds,
            budget_dimension=runtime.stop_dimension,
        )

    def finalize_on_tool_run_stop(
        self,
        *,
        persona_name: str,
        persona_id: str | None,
        model_snapshot: str,
        runtime: ToolRunState,
        user_turn: bool,
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[ConversationEvent]:
        while True:
            self.run.check_cancel(cancel_check)
            assert self.run.tool_context is not None
            self._adopt_pending(self.run.tool_context, cancel_check)
            self.inputs.apply_received_deliveries()
            finished = yield from self.stream_tool_run_finalization(
                persona_name=persona_name,
                persona_id=persona_id,
                model_snapshot=model_snapshot,
                runtime=runtime,
                user_turn=user_turn,
                cancel_check=cancel_check,
            )
            if finished:
                return

    def stream_tool_run_finalization(
        self,
        *,
        persona_name: str,
        persona_id: str | None,
        model_snapshot: str,
        runtime: ToolRunState,
        user_turn: bool,
        cancel_check: Callable[[], None] | None = None,
    ) -> Generator[ConversationEvent, None, bool]:
        """Finalize once with tools disabled after an explicit resource-policy stop."""
        self.output.prepare_response()
        extra_system = (
            "当前工具执行已经到达运行边界。请只基于已经取得的工具结果直接回复用户，"
            "不要再调用任何工具；证据不足或尚未完成的部分必须明确说明。"
        )
        host_advisory = self.context.host_advisory_packet(extra_system, kind="tool_finalization")
        canonical_messages = yield from self.context.assemble_stream(
            trailing_user=host_advisory,
            tool_specs=None,
            cancel_check=cancel_check,
        )
        openai_messages = self.pending.prepare_history(
            canonical_messages,
            tools=None,
            settings=self._voice_latency_llm_overrides,
            host_advisory=host_advisory,
        )

        turn_done: LLMTurnDone | None = None
        sample_events = self.trace.observe(
            openai_messages,
            tools=None,
            call_kind="tool_finalization",
            turn_idx=runtime.model_continuations + 1,
            user_turn=user_turn,
            recovery_builder=lambda: self.context.assemble_stream(
                trailing_user=host_advisory,
                tool_specs=None,
                cancel_check=cancel_check,
            ),
            cancel_check=cancel_check,
        )
        inputs = self.run.inputs
        for ev in inputs.sample(sample_events) if inputs else sample_events:
            if inputs is None:
                self.run.check_cancel(cancel_check)
            if isinstance(
                ev,
                (
                    ContextCompactionStatus,
                    AssistantMessageStart,
                    AssistantMessageEnd,
                    AssistantMessageReset,
                    AssistantMessagePhase,
                    AssistantMessageMetadata,
                    AssistantImage,
                    AssistantImageStart,
                    AssistantPhaseStatus,
                ),
            ):
                yield ev
            elif isinstance(ev, LLMTextDelta):
                yield self.output.phase_text_delta(ev)
            elif isinstance(ev, LLMRetryScheduled):
                yield ModelResponseStatus(
                    phase="retrying",
                    after_tool=True,
                    attempt=ev.attempt,
                    max_attempts=ev.max_attempts,
                )
            elif isinstance(ev, LLMTurnDone):
                self.usage.consume_usage(ev)
                turn_done = ev
            # 触上限兜底中不再处理 tool_call_delta（tools=None，理论上 LLM 不该返回）

        if inputs is not None and inputs.preempted:
            self.output.settle_response()
            return False
        sealed = self._seal()
        assistant_event = self.output.append_assistant_event(
            self.output.response_text,
            partial=False,
            persona_name=persona_name,
            persona_id=persona_id,
            model=model_snapshot,
        )
        self.output.settle_response()
        if turn_done is not None and turn_done.reasoning_state is not None:
            self.output.append_provider_reasoning_event(turn_done.reasoning_state)
        self.output.append_completed_provider_assistant(
            turn_done,
            text=self.output.response_text,
            event=assistant_event,
            turn_terminal=sealed,
        )
        if not sealed:
            return False
        yield self.done(runtime, runtime.stop_reason or "tool_runtime_failed")
        return True
