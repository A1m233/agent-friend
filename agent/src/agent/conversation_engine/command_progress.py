"""Handle acknowledged interjections without settling a running tool batch."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from llm_providers.spec import DEFAULT_LLM_TIMEOUT_SECONDS

from llm_providers import (
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelCallControl,
    ModelRequest,
)

from ..conversation_events import CommandProgressReply
from ..sessions.errors import SessionError
from .command_projection import command_messages
from .progress_input import progress_input

if TYPE_CHECKING:
    from ..conversation import Conversation
    from ..session_requests.user_input import UserInput
    from ..tool_runtime import ToolRunContext
    from ..tool_runtime.control import CommandWait
    from .calls import ToolProposals
    from .context import AssembledRequest
    from .inputs import TurnInputs
    from .output import AssistantOutput
    from .run import RunScope
    from .trace import ModelTrace
    from .usage import Usage

logger = logging.getLogger("agent.conversation")


_MAX_SAMPLES = 3  # One metadata lookup, one calculation, and a reply.


def _matches_stop_request(arguments: str, quote: str) -> bool:
    """Reject duplicate keys too. Normal dict decoding silently keeps the last one."""
    if not quote.strip() or len(quote) > 512:
        return False
    try:
        pairs = json.loads(arguments, object_pairs_hook=tuple)
    except json.JSONDecodeError:
        return False
    return bool(pairs == (("request_quote", quote),))


class CommandProgress:
    """Only the conversation owner may adopt inputs and publish a committed reply."""

    def __init__(
        self,
        owner: Conversation,
        run: RunScope,
        inputs: TurnInputs,
        output: AssistantOutput,
        usage: Usage,
        trace: ModelTrace,
        calls: ToolProposals,
    ) -> None:
        self.run = run
        self.inputs = inputs
        self.output = output
        self.history = owner._session_model_history
        self.usage = usage
        self.trace = trace
        self.calls = calls

    def begin_batch(self, request: AssembledRequest, turn_idx: int, reserved_calls: int) -> None:
        self.request = request
        self.turn_idx = turn_idx
        self.reserved_calls = reserved_calls
        self.batch_start: int | None = None

    def on_wait(
        self, wait: CommandWait, source_event_uuid: str, *, context: ToolRunContext
    ) -> None:
        steering = self.run.inputs
        if steering is None or not steering.buffer.pending_inputs():
            return
        if wait.snapshot() is None:
            return

        from ..runtime.steering import SamplingPreempted

        # Keep receipt, adoption and dispatch checks on the owner. The original
        # worker retains the process, its deadline, and the only terminal result.
        if self.batch_start is None:
            self.batch_start = len(self.history.items)
        self.source_event_uuid = source_event_uuid
        messages = steering.apply()
        if not messages:
            return
        self.inputs.adopt(messages, context, steering.check)
        try:
            revision = steering.buffer.sampling_revision()
            text = self.respond(messages=messages, wait=wait)
            steering.check()
            steering.buffer.check_sampling(revision)
            if not text or not text.strip() or wait.snapshot() is None:
                return
        except SamplingPreempted:
            return
        except SessionError:
            raise
        except Exception as exc:
            # A failed observation must not cancel a valid command. Surface
            # owner cancellation separately and never log process output.
            steering.check()
            logger.warning("command_progress_failed error_type=%s", type(exc).__name__)
            return

        session = self.inputs.session
        event = self.output.append_assistant_item_event(
            text,
            partial=False,
            persona_name=session.current_persona_name,
            persona_id=session.current_persona_id or "",
            model=self.run.model_id(),
            command_progress=True,
        )
        self.history.reconcile(session)
        steering.publish(
            CommandProgressReply(
                message_id=event.uuid,
                text=text,
                assistant_segment_id=steering.segment_id,
                reply_to_user_message_id=steering.reply_to,
            )
        )

    def respond(self, *, messages: tuple[UserInput, ...], wait: CommandWait) -> str | None:
        from ..runtime.steering import SamplingPreempted

        steering = self.run.inputs
        context = self.run.tool_context
        runtime = self.run.tool_state
        assert steering is not None and context is not None and runtime is not None
        assert self.batch_start is not None
        revision = steering.buffer.sampling_revision()
        # Share one normal model timeout across all lookups and the answer.
        # An earlier command exit, input revision or turn limit still wins.
        deadline = time.monotonic() + DEFAULT_LLM_TIMEOUT_SECONDS
        if runtime.policy.max_elapsed_seconds is not None:
            deadline = min(deadline, runtime.started_at + runtime.policy.max_elapsed_seconds)

        def check() -> None:
            # May run on the provider's transport thread. Only the owner pumps receipts.
            if steering.stop is not None:
                steering.stop()
            steering.buffer.check_sampling(revision)
            if time.monotonic() >= deadline or wait.snapshot() is None:
                raise SamplingPreempted

        group, tail = command_messages(
            self.history,
            self.inputs.session,
            self.usage,
            source_event_uuid=self.source_event_uuid,
            batch_start=self.batch_start,
        )
        ledger = context.filesystem_authorizations
        snapshot = wait.snapshot()
        if snapshot is None:
            return None
        rows, tools = progress_input(
            self.request.messages,
            group,
            tail,
            snapshot,
            messages[-1].surface,
            self.request.source.tool_specs,
            can_stat=any(
                "search_metadata" in scope.permissions and ledger.scope(scope.scope_id) is not None
                for scope in ledger.scopes()
            ),
        )
        allowed = {tool["function"]["name"] for tool in tools}
        for attempt in range(_MAX_SAMPLES):
            check()
            if runtime.hard_limit(continuation=True):
                return None
            self.history.validate_provider_tool_history(rows)
            if (
                self.usage.estimate_rendered_input(rows, tools).tokens
                > self.run.client().context_window
            ):
                return None
            text, proposals, reason = self._sample(rows, tools, check, deadline)
            check()
            if not proposals:
                return text if reason == "end_turn" else None
            runtime.tool_call_items += len(proposals)
            if len(proposals) != 1 or reason not in {"tool_use", "tool_calls"}:
                return None
            (proposal,) = proposals.values()
            name = proposal["name"]
            if name not in allowed or not proposal["id"]:
                return None
            if runtime.hard_limit(additional_calls=self.reserved_calls + 1):
                return None
            if name == "stop_current_command":
                if _matches_stop_request(proposal["args_json"], messages[-1].text):
                    check()
                    runtime.total_tool_calls += 1
                    wait.stop()
                # Only the original worker can establish the outcome.
                return None
            if attempt + 1 == _MAX_SAMPLES or name not in {"calculate", "filesystem_stat"}:
                return None
            (call,) = self.calls.finalize_tool_calls(proposals)
            if call["execution_disposition"] != "execute":
                return None
            if name == "filesystem_stat":
                scope = ledger.scope(call["args"].get("filesystem_scope_id", ""))
                if scope is None or "search_metadata" not in scope.permissions:
                    return None
            check()
            runtime.total_tool_calls += 1
            result = self.calls.invoke_tool_safely(
                name,
                call["args"],
                tool_run_context=context,
                tool_call_id=call["event_id"],
            )
            rows = [
                *rows,
                {
                    "role": "assistant",
                    "content": text or None,
                    "tool_calls": [
                        {
                            "id": call["id"],
                            "type": "function",
                            "function": {"name": name, "arguments": call["arguments_json"]},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": call["id"], "content": result.text},
            ]
        return None

    def _sample(
        self,
        rows: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        check: Callable[[], None],
        deadline: float,
    ) -> tuple[str, dict[int, dict[str, Any]], str]:
        # Never commit this temporary tool result to the primary cache or Responses run.
        call = self.trace.start_call("command_progress", self.turn_idx, user_turn=True)
        control = ModelCallControl(
            cancel_check=check,
            deadline_monotonic=deadline,
            allow_retries=False,
            trace_context=call.trace_context(self.run, self.inputs.session.session_id, 0),
            diagnostic_callback=call.transport,
        )
        request = ModelRequest(self.usage.project_image_transport(rows), tools, control=control)
        chunks: list[str] = []
        proposals: dict[int, dict[str, Any]] = {}
        done = None
        runtime = self.run.tool_state
        assert runtime is not None
        check()
        runtime.model_calls += 1
        runtime.model_continuations += 1
        call.log(
            "llm_stream_start",
            call_kind=call.kind,
            turn_idx=call.turn_index,
            messages=len(request.messages),
            tools=len(tools),
            model=self.run.model_id(),
        )
        try:
            for event in self.run.client().stream(request):
                check()
                call.record_event(event)
                if isinstance(event, LLMTextDelta):
                    chunks.append(event.text)
                elif isinstance(event, LLMToolCallDelta):
                    self.calls.accumulate_tool_call_delta(proposals, event)
                elif isinstance(event, LLMTurnDone):
                    done = event
            call.completed(done)
        except BaseException as exc:
            call.failed(exc)
            raise
        return "".join(chunks), proposals, done.stop_reason if done else ""
