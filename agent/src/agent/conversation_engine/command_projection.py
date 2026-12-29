"""Project one open command and its adopted follow-ups without editing model history."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

from ..messages import Message, escape_user_messages_for_llm
from ..request_context.source import restore_request_sources

if TYPE_CHECKING:
    from ..sessions import Session, SessionModelHistory
    from .usage import Usage


def _command_group(items: list[Message], end: int, source_event_uuid: str) -> list[Message]:
    """Keep the original response's text, ordering and one event-bound proposal."""
    if not source_event_uuid or not 0 < end <= len(items):
        raise ValueError("invalid command response boundary")
    start = end - 1
    group = items[start].meta.get("assistant_response_id")
    if group:
        while start and items[start - 1].meta.get("assistant_response_id") == group:
            start -= 1
        if end < len(items) and items[end].meta.get("assistant_response_id") == group:
            raise ValueError("incomplete command response group")

    rows = deepcopy(items[start:end])
    kept: list[Message] = []
    matched = 0
    for row in rows:
        if row.role != "assistant":
            raise ValueError("invalid command response group")
        calls = row.meta.pop("tool_calls", [])
        selected = [call for call in calls if call.get("source_event_uuid") == source_event_uuid]
        if selected:
            matched += len(selected)
            row.meta["tool_calls"] = selected
        if selected or row.content:
            kept.append(row)
    if matched != 1:
        raise ValueError("missing or ambiguous command proposal")

    # Native Responses stores reasoning once on the group's first row, which
    # can itself be a sibling tool call omitted from this temporary request.
    if kept[0] is not rows[0]:
        for key in ("provider_reasoning_state", "provider_reasoning_run_id"):
            if key in rows[0].meta:
                kept[0].meta[key] = rows[0].meta[key]
    return kept


def command_messages(
    history: SessionModelHistory,
    session: Session,
    usage: Usage,
    *,
    source_event_uuid: str,
    batch_start: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return the two sides of the temporary result at the original dispatch boundary."""
    group = _command_group(history.items, batch_start, source_event_uuid)
    tail = deepcopy(history.items[batch_start:])
    if any(row.role == "tool" or row.meta.get("tool_calls") for row in tail):
        raise ValueError("command batch already advanced")
    source_ids = {row.uuid for row in tail if row.role == "user"}
    source_ids.update(
        uid
        for row in tail
        if row.role == "user" and isinstance((uid := row.meta.get("source_user_event_uuid")), str)
    )
    tail = restore_request_sources(tail, session.active_inputs_for(source_ids))
    return (
        [usage.render_context_message(row) for row in group],
        [usage.render_context_message(row) for row in escape_user_messages_for_llm(tail)],
    )
