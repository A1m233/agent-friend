"""Map model items to applied business facts without replaying the whole journal."""

from __future__ import annotations

from collections.abc import Mapping

from ..messages import Message
from ..request_context.source import matches_indirect_source
from .active_history import AppliedHistory
from .errors import HistoryRecoveryError
from .events import Event
from .session import Session


def _owner(message: Message) -> str | None:
    value = (
        message.meta.get("provider_run_id")
        or message.meta.get("provider_reasoning_run_id")
        or message.meta.get("run_id")
    )
    return value if isinstance(value, str) and value else None


def message_source_uuids(message: Message, source: Session | AppliedHistory) -> tuple[str, ...]:
    """Bind derived IDs, tool groups and reasoning to *applied* sources, in order."""
    if isinstance(source, Session):
        with source._application_history() as applied:
            return message_source_uuids(message, applied)

    ids: set[str] = set()

    def add(uid: object, *kinds: str) -> None:
        if not isinstance(uid, str) or (pos := source.model_positions.get(uid)) is None:
            return
        if uid in source.conflicting_sources:
            raise HistoryRecoveryError("source_conflict")
        if not kinds or source.model_events[pos].type in kinds:
            ids.add(uid)

    kind = message.meta.get("synthetic")
    uid = message.uuid
    if kind == "historical_reminder_state":
        add(uid.removesuffix("-reminder-state"), "todo_reminder", "system_trigger")
    elif kind == "interrupted_assistant":
        add(uid.removesuffix("-llm-interrupted"), "assistant_message")
    elif kind == "content_policy_failure":
        add(uid.removesuffix("-llm-placeholder"), "run_error")
    elif kind == "task_anchor":
        add(message.meta.get("source_user_event_uuid"), "user_message")
    elif kind == "context_summary":
        add(message.meta.get("compaction_id"), "compaction")
    else:
        add(uid)
        if message.role == "user" and not ids:
            origin = message.meta.get("source_user_event_uuid")
            if (
                isinstance(origin, str)
                and (index := source.model_positions.get(origin)) is not None
            ):
                event = source.model_events[index]
                if event.type == "user_message" and matches_indirect_source(message, event):
                    add(origin)

    if message.role == "assistant":
        run = _owner(message)
        for call in message.meta.get("tool_calls") or ():
            if isinstance(call, Mapping) and isinstance(call_id := call.get("id"), str):
                requests = source.tool_sources.get((run, call_id), ())
                source_uid = call.get("source_event_uuid")
                if source_uid is not None:
                    if not isinstance(source_uid, str) or source_uid not in source.model_positions:
                        raise HistoryRecoveryError("source_conflict")
                    request = source.model_events[source.model_positions[source_uid]]
                    if (
                        request.type != "tool_call_request"
                        or request.payload.get("tool_call_id") != call_id
                        or (run is not None and request.meta.get("run_id") != run)
                    ):
                        raise HistoryRecoveryError("source_conflict")
                    add(source_uid, "tool_call_request")
                elif len(requests) == 1:
                    add(requests[0].uuid)
        state = message.meta.get("provider_reasoning_state")
        if state is not None:
            matches = [e for e in source.reasoning_sources.get(run, ()) if e.payload == state]
            if len(matches) == 1:
                add(matches[0].uuid)

    return tuple(sorted(ids, key=source.model_positions.__getitem__))


def checked_suffix(applied: AppliedHistory, start: int) -> list[Event]:
    """Return unseen facts only, rejecting a repeated identity with a changed body."""
    if applied.conflicting_sources:
        raise HistoryRecoveryError("source_conflict")
    return [
        row
        for pos, row in enumerate(applied.model_events[start:], start)
        if applied.model_positions[row.uuid] == pos
    ]
