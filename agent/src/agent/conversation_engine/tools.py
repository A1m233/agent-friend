"""Publish tool proposals, dispatch eligible work and settle in proposal order."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any

from memory import (
    ConversationFragment,
)

from ..conversation_events import (
    AssistantImage,
    ConversationEvent,
    ModelResponseStatus,
    ToolCallRequest,
    ToolCallResult,
)
from ..latency import (
    log_run_latency,
    monotonic_ms,
)
from ..sessions import (
    Event,
)
from ..sessions.errors import SessionError
from ..sessions.tool_transactions import tool_reply_owner
from ..tool_runtime import (
    ExecutedToolCall,
    ToolProgressTracker,
    ToolRunContext,
    ToolRunState,
)
from ..tools import ToolResult
from .run import _interruption_reason_code

if TYPE_CHECKING:
    from ..conversation import Conversation
    from ..tool_runtime.control import CommandWait
    from .calls import ToolProposals
    from .results import ToolResults
    from .run import RunScope
    from .skills import TurnSkills

logger = logging.getLogger("agent.conversation")


class ToolBatch:
    def __init__(
        self,
        owner: Conversation,
        run: RunScope,
        skills: TurnSkills,
        results: ToolResults,
        calls: ToolProposals,
    ) -> None:
        self.run = run
        self.skills = skills
        self.results = results
        self.calls = calls
        self._run_latency_context = owner._run_latency_context
        self._session = owner._session
        self._tool_batch_executor = owner._tool_batch_executor
        self._tool_hook_invoker = owner._tool_hook_invoker
        self._tool_post_hook = owner._tool_post_hook
        self._tool_pre_hook = owner._tool_pre_hook
        self._tool_registry = owner._tool_registry

    def execute(
        self,
        tool_calls: list[dict[str, Any]],
        *,
        publish_proposals: Callable[[tuple[str, ...]], None],
        runtime: ToolRunState,
        context: ToolRunContext,
        progress: ToolProgressTracker,
        current_turn_start_idx: int,
        read_action_input: Callable[[], ConversationFragment] | None,
        cancel_check: Callable[[], None] | None,
        on_command_wait: Callable[[CommandWait, str], None] | None = None,
    ) -> Iterator[ConversationEvent]:
        """Execute a model- or deterministic-router-emitted call list in stable order."""
        runtime.tool_call_items += len(tool_calls)
        recorded = 0
        requests: dict[str, Event] = {}
        try:
            for index, tc in enumerate(tool_calls):
                if not tc.get("bindable", True):
                    continue
                self.run.check_cancel(cancel_check)
                requests[tc["event_id"]] = self.results.append_tool_call_request_event(tc)
                recorded = index + 1
                yield ToolCallRequest(
                    tool_call_id=tc["id"],
                    event_tool_call_id=tc["event_id"],
                    tool_name=tc["name"],
                    args=tc["args"],
                    arguments_json=tc.get("arguments_json", ""),
                    arguments_state=tc.get("arguments_state", "valid_object"),
                    execution_disposition=tc.get("execution_disposition", "execute"),
                    origin=tc.get("origin", "model"),
                )
        except BaseException as exc:
            if not isinstance(exc, GeneratorExit) and not getattr(exc, "cancellation", None):
                raise
            # Finish recording the entire batch before pairing cancelled
            # calls. No tool has been dispatched at this point.
            for tc in tool_calls[recorded:]:
                if tc.get("bindable", True):
                    requests[tc["event_id"]] = self.results.append_tool_call_request_event(tc)
            publish_proposals(tuple(request.uuid for request in requests.values()))
            self.results.finalize_interrupted_tool_calls(
                tool_calls,
                allowed=[],
                confirmed=[],
                reason_code=_interruption_reason_code(exc) or type(exc).__name__,
                duration_seconds=0.0,
            )
            raise

        publish_proposals(tuple(request.uuid for request in requests.values()))

        executable = [
            tc for tc in tool_calls if tc.get("execution_disposition", "execute") == "execute"
        ]
        remaining = runtime.remaining_tool_calls()
        allowed_count = len(executable) if remaining is None else min(len(executable), remaining)
        allowed = executable[:allowed_count]
        legacy_hooks = (
            self._tool_hook_invoker
            if self._tool_pre_hook is None and self._tool_post_hook is None
            else None
        )
        if allowed:
            runtime.parallel_batch_count += self._tool_batch_executor.parallel_batch_count(
                allowed,
                registry=self._tool_registry,
                force_serial=legacy_hooks is not None,
            )
        batch_started_ms = monotonic_ms()
        batch_index = (
            self._run_latency_context.next_tool_batch_index(len(tool_calls))
            if self._run_latency_context is not None
            else None
        )
        log_run_latency(
            logger,
            self._run_latency_context,
            "tool_batch_start",
            batch_index=batch_index,
            requested=len(executable),
            allowed=len(allowed),
            rejected=len(tool_calls) - len(executable),
        )
        collected: list[ExecutedToolCall] = []

        # write_stdin waits on an existing process. Its proposal belongs to
        # this batch, even though the process still identifies its start call.
        def observe(wait: CommandWait, event_id: str) -> None:
            if on_command_wait is not None:
                on_command_wait(wait, requests[event_id].uuid)

        try:
            # A later progress reply can adopt new input while workers are running.
            # Bind the route, owner and review evidence before starting workers.
            origin, review = self.calls.capture_batch(allowed, current_turn_start_idx)
            executed = (
                self._tool_batch_executor.execute(
                    allowed,
                    registry=self._tool_registry,
                    default_timeout_seconds=runtime.policy.default_tool_timeout_seconds,
                    invocation_args=lambda name, args, tool_call_id: (
                        self.calls.tool_args_with_invocation_context(
                            name,
                            args,
                            current_turn_start_idx=current_turn_start_idx,
                            tool_run_context=context,
                            tool_call_id=tool_call_id,
                            read_action_input=read_action_input,
                            origin=origin,
                            review_context=review,
                        )
                    ),
                    cancel_check=(lambda: self.run.check_cancel(cancel_check)),
                    # Only the conversation owner can pump incoming messages. Workers
                    # share the run's stop check, not the input adoption callback.
                    worker_check=self.run.inputs.stop
                    if self.run.inputs is not None
                    else cancel_check,
                    collected=collected,
                    # A progress reply can sample newer input while the original
                    # command is live. Its revision cannot authorize this batch.
                    dispatch=partial(self.run.inputs.dispatch, self.run.inputs.dispatch_revision)
                    if self.run.inputs is not None
                    else None,
                    on_command_wait=observe if on_command_wait is not None else None,
                    legacy_hook_invoker=legacy_hooks,
                    pre_hook=self._tool_pre_hook,
                    post_hook=self._tool_post_hook,
                    result_transform=self.skills.apply_skill_tool_result,
                )
                if allowed
                else []
            )
        except BaseException as exc:
            if getattr(exc, "cancellation", None):
                runtime.total_tool_calls += sum(
                    item.result.meta.get("error_kind") != "superseded_before_dispatch"
                    for item in collected
                )
            self.results.finalize_interrupted_tool_calls(
                tool_calls,
                allowed=allowed,
                confirmed=collected if getattr(exc, "cancellation", None) else [],
                reason_code=_interruption_reason_code(exc) or type(exc).__name__,
                duration_seconds=(monotonic_ms() - batch_started_ms) / 1000,
            )
            log_run_latency(
                logger,
                self._run_latency_context,
                "tool_batch_failed",
                batch_index=batch_index,
                duration_ms=monotonic_ms() - batch_started_ms,
                error_type=type(exc).__name__,
            )
            raise
        log_run_latency(
            logger,
            self._run_latency_context,
            "tool_batch_done",
            batch_index=batch_index,
            duration_ms=monotonic_ms() - batch_started_ms,
            executed=len(executed),
            errors=sum(1 for item in executed if item.result.is_error),
        )
        try:
            yield from self.persist_tool_call_results(
                tool_calls,
                executed,
                requests=requests,
                runtime=runtime,
                context=context,
                progress=progress,
                batch_index=batch_index,
                allowed_count=len(allowed),
                cancel_check=cancel_check,
            )
        except SessionError:
            # Never advance a later result's cursor across an unconfirmed
            # write. Let recovery verify the recorded outputs and evidence.
            raise
        except BaseException as exc:
            self.results.finalize_interrupted_tool_calls(
                tool_calls,
                allowed=allowed,
                confirmed=executed
                if isinstance(exc, GeneratorExit) or getattr(exc, "cancellation", None)
                else [],
                reason_code=_interruption_reason_code(exc) or type(exc).__name__,
                duration_seconds=(monotonic_ms() - batch_started_ms) / 1000,
            )
            raise

        if allowed_count < len(executable):
            runtime.mark_stopped("budget_exhausted", "total_tool_calls")
        else:
            dimension = runtime.hard_limit()
            if dimension is not None:
                runtime.mark_stopped("budget_exhausted", dimension)

    def persist_tool_call_results(
        self,
        tool_calls: list[dict[str, Any]],
        executed: list[ExecutedToolCall],
        *,
        requests: dict[str, Event],
        runtime: ToolRunState,
        context: ToolRunContext,
        progress: ToolProgressTracker,
        batch_index: int | None,
        allowed_count: int,
        cancel_check: Callable[[], None] | None,
    ) -> Iterator[ConversationEvent]:
        by_event_id = {item.call["event_id"]: item for item in executed}
        runtime.total_tool_calls += allowed_count - sum(
            item.result.meta.get("error_kind") == "superseded_before_dispatch" for item in executed
        )
        for tc in tool_calls:
            if not tc.get("bindable", True):
                self.results.append_model_output_rejection_event(tc)
                yield ModelResponseStatus(
                    phase="retrying",
                    after_tool=True,
                    attempt=1,
                    max_attempts=1,
                )
                continue

            request = requests[tc["event_id"]]
            item = by_event_id.get(tc["event_id"])
            if tc.get("execution_disposition") == "rejected_before_execution":
                result = self.calls.rejected_tool_result(tc)
                duration = 0.0
            elif item is None:
                result = ToolResult(
                    text="本轮工具调用预算已经用尽，这个调用没有执行。",
                    is_error=True,
                    meta={
                        "error_kind": "tool_budget_exhausted",
                        "executed": False,
                        "authorization_requested": False,
                    },
                )
                duration = 0.0
            else:
                result = item.result
                duration = item.duration_seconds
            if result.meta.get("error_kind") == "timeout":
                runtime.timeout_count += 1
            if result.meta.get("error_kind") == "blocked":
                runtime.blocked_count += 1
            context.register_tool_result(
                tc["name"],
                tc["id"],
                result.meta.get("source_urls"),
                result.meta.get("public_evidence"),
                result.meta.get("ephemeral_evidence"),
            )
            progress.observe(tc["name"], tc["args"], result)
            runtime.new_evidence_count = progress.new_evidence_count
            runtime.reused_evidence_count = progress.reused_evidence_count
            runtime.last_intent_signature = progress.last_intent_signature
            image_event: Event | None = None
            image: AssistantImage | None = None
            if result.generated_image is not None:
                from ..tools.builtin.image_gen.tool import image_message_id

                self.run.check_cancel(cancel_check)
                mid = image_message_id(self._session.session_id, tc["event_id"])
                last_index = max((c.get("response_item_index") or 0 for c in tool_calls), default=0)
                phase = self.run.model.phase if self.run.model else None
                index = phase.reserve_image_index(last_index) if phase else last_index + 1
                image = AssistantImage(
                    mid,
                    index,
                    (result.generated_image,),
                    assistant_segment_id=request.meta.get("assistant_segment_id"),
                    reply_to_user_message_id=request.meta.get("reply_to_user_message_id"),
                )
                image_event = Event(
                    type="assistant_message",
                    uuid=mid,
                    ts=datetime.now(UTC),
                    meta={
                        **self.run.event_meta(),
                        "model": self.run.model_id(),
                        "persona": self._session.current_persona_name,
                        **tool_reply_owner(request),
                    },
                    payload={
                        "content": result.text,
                        "partial": False,
                        "phase": "unknown",
                        "item_index": index,
                        "attachments": [result.generated_image.to_dict()],
                        "generated_image": {"error_code": None},
                        "imagegen_call_id": tc["event_id"],
                    },
                )
            result_event = self.results.append_tool_call_result_event(
                tc, result, duration, request=request, image_event=image_event
            )
            log_run_latency(
                logger,
                self._run_latency_context,
                "tool_call_done",
                batch_index=batch_index,
                tool_name=tc["name"],
                duration_ms=round(duration * 1000),
                is_error=result.is_error,
                error_kind=result.meta.get("error_kind"),
            )
            self.run.check_cancel(cancel_check)
            # Keep the live event consistent with the durable receipt. In
            # particular, bool("unknown") would turn a lost reply into success.
            execution = result_event.payload["executed"]
            yield ToolCallResult(
                assistant_segment_id=result_event.meta.get("assistant_segment_id"),
                reply_to_user_message_id=result_event.meta.get("reply_to_user_message_id"),
                tool_call_id=tc["id"],
                event_tool_call_id=tc["event_id"],
                tool_name=tc["name"],
                text=result.text,
                is_error=result.is_error,
                executed="unknown" if execution == "unknown" else bool(execution),
                authorization_requested=result.meta.get("authorization_requested") is True,
                error_code=str(result.meta.get("error_kind") or ""),
                duration_seconds=duration,
                images=result.images if not result.is_error else (),
                origin=tc.get("origin", "model"),
            )
            if image is not None:
                yield image

        if self.run.model is not None:
            self.run.model.phase.image_tool_batch_delivered = bool(executed) and (
                len(executed) == len(tool_calls)
                and all(item.result.generated_image is not None for item in executed)
            )
