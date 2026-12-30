"""Select reliable result text without reclassifying any stored assistant message."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Literal

from ..events import Event
from .snapshot import SessionRead


def result_events(read: SessionRead, run_id: str) -> Iterator[Event]:
    """Return the current validation followed by newest-first text candidates."""
    applied = read.latest_run_position(run_id, "input_applied")
    # Validation covers the whole reply, including earlier responses that used tools.
    # It can be recorded before the text it describes.
    phase = next(read.run_events(run_id, "assistant_phase", reverse=True, after=applied), None)
    if phase is not None:
        yield phase
    boundary = max(
        applied,
        read.latest_run_position(run_id, "tool_call_request"),
        read.latest_run_position(run_id, "tool_call_result"),
    )
    yield from read.run_events(run_id, "assistant_message", reverse=True, after=boundary)


def select_result_text(
    events: Iterable[Event],
    run_id: str,
    *,
    completed: bool,
    channel: Literal["notification", "scheduled"],
    applied: Event | None = None,
) -> str:
    """Use only the last reply, after the last tool. Input events are newest first."""
    phase: Event | None = None
    scope: Event | None = None
    last: Event | None = None
    finals: list[str] = []
    count = 0
    partial = False
    before_tool = False
    for event in events:
        if event.meta.get("run_id") != run_id:
            continue
        if event.type == "input_applied":
            applied = event
            break
        if event.type in ("tool_call_request", "tool_call_result"):
            if phase is not None or last is None:
                break
            # Recovered events can still contain an earlier validation for this reply.
            before_tool = True
            continue
        if event.type == "assistant_phase":
            if phase is None:
                phase = event
            if before_tool:
                break
            continue
        if (
            before_tool
            or event.type != "assistant_message"
            or event.payload.get("command_progress")
        ):
            continue
        if scope is None:
            scope = event
        elif any(
            event.meta.get(key) != scope.meta.get(key)
            for key in ("assistant_segment_id", "reply_to_user_message_id")
        ):
            break
        payload = event.payload
        if payload.get("partial"):
            if channel == "notification" and last is None:
                return ""
            partial = True
            continue
        content = payload.get("content")
        if "generated_image" in payload or not isinstance(content, str) or not content.strip():
            continue
        if last is None:
            last = event
        if payload.get("phase") == "final_answer":
            # A final followed by progress or unclassified text is contradictory even
            # in histories without a persisted validation event.
            if count != len(finals):
                return ""
            finals.append(content)
        count += 1

    if last is None:
        return ""
    if applied is not None:
        targets = applied.payload.get("message_ids")
        if not targets or last.meta.get("reply_to_user_message_id") != targets[-1]:
            return ""
    if phase is not None:
        if any(
            phase.meta.get(key) is not None and phase.meta[key] != last.meta.get(key)
            for key in ("assistant_segment_id", "reply_to_user_message_id")
        ):
            return ""
        if phase.payload.get("validation") in ("conflict", "pending"):
            return ""
    if finals:
        separator = "\n" if channel == "notification" else "\n\n"
        return separator.join(reversed(finals))
    if not completed or partial:
        return ""

    payload = last.payload
    if payload.get("phase", "unknown") != "unknown":
        return ""
    content = str(payload["content"])
    if "phase_origin" in payload:
        return content if count == 1 and payload["phase_origin"] == "absent" else ""
    # Historical unknowns cannot prove whether a label was absent or withdrawn.
    if channel == "notification":
        return content
    native = phase is not None and phase.payload.get("mode") == "native"
    return content if count == 1 and not native else ""
