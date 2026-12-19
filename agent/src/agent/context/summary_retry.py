"""Narrow input-capacity recovery for a single summary request."""

from __future__ import annotations

from dataclasses import replace
from itertools import chain
from typing import TYPE_CHECKING

from llm_providers import LLMContextWindowError, ModelRequest

from ..messages import Message
from .protocol import CompactionControl
from .task_anchor import message_user_source_digest, user_source_digest
from .turns import recent_turn_start_candidates

if TYPE_CHECKING:
    from ..sessions import Event


def summary_input_rejected(request: ModelRequest, error: LLMContextWindowError) -> bool:
    """A local capacity estimate can raise the same exception without evidence."""
    trace = request.control.trace_context
    return (
        trace is not None
        and trace.operation == "context_compaction"
        and trace.call_kind == "summary_generation"
        and error.is_provider_input_rejection
    )


def _independent_exchange(
    events: list[Event], user: Message, answer: Message, current_user: Message
) -> bool:
    # Resolve receipts at adoption. A user interjection, a continued run or an
    # assistant segment cannot independently prove that a task is over.
    from ..sessions.steering import events_at_application, starts_execution

    run_id = answer.meta.get("provider_run_id") or answer.meta.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return False
    received = [e for e in events if e.uuid == user.uuid]
    if (
        len(received) != 1
        or not starts_execution(received[0])
        or received[0].meta.get("run_id") != run_id
    ):
        return False
    if received[0].payload.get("skills") or received[0].payload.get("request_source"):
        return False
    rows: list[Event] = []
    goal_seen = False
    for event in events_at_application(events):
        owner = event.meta.get("run_id")
        if event.type == "run_started" and (
            event.payload.get("source_run_id") == run_id
            or event.payload.get("root_run_id") == run_id
            or (owner == run_id and event.payload.get("source_run_id"))
        ):
            return False
        if event.uuid == current_user.uuid and event.type == "user_message":
            if (
                not owner
                or owner == run_id
                or goal_seen
                or not rows
                or rows[-1].type != "run_terminal"
                or message_user_source_digest(current_user) != user_source_digest(event.payload)
            ):
                return False
            goal_seen = True
        if owner != run_id:
            if (
                event.uuid in (user.uuid, answer.uuid)
                or event.meta.get("reply_to_user_message_id") == user.uuid
            ):
                return False
            continue
        if event.type not in {"run_started", "assistant_phase", "provider_reasoning_state"}:
            rows.append(event)
    if not goal_seen or [row.type for row in rows] != [
        "user_message",
        "assistant_message",
        "run_terminal",
    ]:
        return False
    source, reply, terminal = rows
    return (
        source.uuid == user.uuid
        and source.payload.get("content") == user.content
        and not source.payload.get("attachments")
        and not source.payload.get("references")
        and reply.uuid == answer.uuid
        and reply.meta.get("reply_to_user_message_id") == user.uuid
        and reply.payload.get("content") == answer.content
        and reply.payload.get("phase") != "commentary"
        and not reply.payload.get("partial")
        and not reply.payload.get("attachments")
        and terminal.payload.get("run_id") == run_id
        and terminal.payload.get("status") == "completed"
        and not terminal.payload.get("recovered")
    )


def oldest_safe_turn(
    prefix: list[Message],
    tail: list[Message],
    boundaries: set[int],
    control: CompactionControl,
    skipped: int,
) -> tuple[str, ...] | None:
    """Never skip over an unproven turn to find an easier one further inside."""
    current = control.current_user
    if current is None or control.read_active_events is None or control.validate_source is None:
        return None
    starts = recent_turn_start_candidates(prefix)
    if skipped + 1 >= len(starts):
        return None
    start, end = starts[skipped : skipped + 2]
    if (start and start not in boundaries) or end not in boundaries:
        return None
    # Until we can establish that a result is irrelevant, all tool, media,
    # host-context and multi-response turns stay in the summary.
    if end != start + 2:
        return None
    user, answer = prefix[start:end]
    if answer.role != "assistant" or not answer.content or not user.content:
        return None
    for message in (user, answer):
        if (
            message.attachments
            or message.references
            or message.images
            or message.meta.get("request_source")
            or message.meta.get("synthetic")
            or message.meta.get("tool_calls")
            or message.meta.get("partial")
            or message.meta.get("model_only")
        ):
            return None
    # Newly assembled inputs have their own model ID. Compare all dependencies
    # against both identities and require the actual receipt and reply to agree.
    source_id = user.meta.get("source_user_event_uuid", user.uuid)
    if not isinstance(source_id, str) or not source_id:
        return None
    ids = (user.uuid, source_id, answer.uuid)
    for other in chain(prefix[:start], prefix[end:], tail, (current,)):
        if (
            other.uuid in ids
            or other.meta.get("source_user_event_uuid") in ids
            or other.meta.get("reply_to_user_message_id") in ids
            or any(ref.source.message_event_uuid in ids for ref in other.references)
        ):
            return None
    if not _independent_exchange(
        control.read_active_events(), replace(user, uuid=source_id), answer, current
    ):
        return None
    return (user.uuid, answer.uuid)
