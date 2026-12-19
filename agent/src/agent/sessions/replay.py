"""Read an independently submitted message without starting another business turn."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from itertools import groupby
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, cast

from ..assistant_phase import normalize_phase
from ..attachments import AttachmentRef
from ..conversation_events import (
    AssistantImage,
    AssistantMessageEnd,
    AssistantMessageMetadata,
    AssistantMessageStart,
    AssistantPhaseStatus,
    ConversationEvent,
    TextDelta,
    TurnDone,
)
from ..message_references import (
    QuotedTextReference,
    parse_quoted_text_references,
    quoted_text_references_to_dicts,
)
from ..message_references.validation import validate_reference_sources
from .events import Event
from .steering import applied_receipt_ids, starts_execution

if TYPE_CHECKING:
    from ..skills import SkillSelection, SkillTurnSnapshot
    from .session import Session


class _ResolveSelections(Protocol):
    def __call__(
        self,
        user_input: str,
        selections: tuple[SkillSelection, ...],
        *,
        history_events: list[Event],
    ) -> tuple[SkillSelection, ...]: ...


class _ReplyIdentity(TypedDict):
    assistant_segment_id: str | None
    reply_to_user_message_id: str | None


class ReplayConflict(ValueError):
    """A known ID must never fall through to model or tool execution."""

    reason_code = "user_event_id_conflict"

    def __init__(self, detail: str) -> None:
        super().__init__(f"{self.reason_code}: {detail}")


def replay_if_known(
    session: Session,
    user_input: str,
    *,
    user_event_id: str,
    attachments: list[AttachmentRef] | None,
    references: list[QuotedTextReference] | None,
    run_id: str | None,
    cancel_check: Callable[[], None] | None,
    skill_selections: tuple[SkillSelection, ...],
    skill_turn_snapshot: SkillTurnSnapshot | None,
    request_source: dict[str, Any] | None,
    resolve_selections: _ResolveSelections,
    persisted_selections: Callable[[Event], tuple[SkillSelection, ...]],
    normalize_selections: Callable[[tuple[SkillSelection, ...]], tuple[SkillSelection, ...]],
) -> Iterator[ConversationEvent] | None:
    """None means genuinely new. Match active ownership before producing any output."""
    original = session.raw_event_by_id(user_event_id)
    if original is None:
        return None
    if cancel_check:
        cancel_check()
    # Buffered receipts have their own source and route fingerprint, and are
    # verified by the receipt owner. An independent run cannot claim one.
    if original.type != "user_message" or not starts_execution(original):
        raise ReplayConflict("该标识不属于可回放的独立输入。")
    events = session.active_events
    positions = [i for i, event in enumerate(events) if event.uuid == user_event_id]
    if len(positions) != 1 or events[positions[0]] != original:
        raise ReplayConflict("原输入已失效或无法核对。")
    position = positions[0]
    prefix = events[:position]
    refs = parse_quoted_text_references(references or [])
    if refs:
        refs = validate_reference_sources(refs, {event.uuid: event for event in prefix})
    if (
        original.payload.get("content", "") != user_input
        or original.payload.get("attachments", []) != [a.to_dict() for a in attachments or []]
        or original.payload.get("references", []) != quoted_text_references_to_dicts(refs)
        or original.payload.get("request_source") != request_source
    ):
        raise ReplayConflict("相同消息标识不能对应不同内容。")
    if skill_turn_snapshot is None:
        selections = resolve_selections(user_input, skill_selections, history_events=prefix)
    else:
        selections = normalize_selections(skill_selections)
        if skill_turn_snapshot.activation_issues or tuple(
            item.record.id for item in skill_turn_snapshot.activations
        ) != tuple(s.id for s in selections):
            raise ValueError("skill_turn_snapshot_conflict: frozen Skill snapshot 与选择不一致。")
    if persisted_selections(original) != selections:
        raise ReplayConflict("相同消息标识不能对应不同 Skill 选择。")

    return _completed(events, position, run_id, cancel_check)


def _completed(
    events: list[Event], position: int, run_id: str | None, check: Callable[[], None] | None
) -> Iterator[ConversationEvent]:
    original = events[position]
    owner = original.meta.get("run_id")
    if owner is not None and (not isinstance(owner, str) or not owner):
        raise ReplayConflict("原执行身份不完整。")
    # A direct stream can predate runtime start/terminal records. Once a
    # runtime has claimed the task, text alone cannot establish completion.
    needs_terminal = owner is not None and any(
        events[i].type == "run_started" and events[i].meta.get("run_id") == owner
        for i in range(position - 1, -1, -1)
    )
    replies: list[Event] = []
    supplements: list[Event] = []
    adopted = {original.uuid}
    phases: dict[str | None, Event] = {}
    for i in range(position + 1, len(events)):
        if check and (i - position) % 128 == 0:
            check()
        event = events[i]
        if starts_execution(event):
            break
        if event.meta.get("deferred_delivery") or event.meta.get("run_id") != owner:
            continue
        if event.type == "run_terminal":
            if (
                event.payload.get("run_id", owner) != owner
                or event.payload.get("status") != "completed"
            ):
                raise ReplayConflict("原执行未正常完成，请核对原执行结果。")
            needs_terminal = False
            break
        if event.type == "run_error":
            raise ReplayConflict("原执行未正常完成，请核对原执行结果。")
        if event.type == "user_input_received":
            supplements.append(event)
        if event.type == "input_applied" and supplements:
            adopted.update(applied_receipt_ids([*supplements, event]))
            supplements = [e for e in supplements if e.uuid not in adopted]
        if event.type == "assistant_phase":
            phases[event.meta.get("assistant_segment_id")] = event
        if event.type == "assistant_message":
            if event.meta.get("reply_to_user_message_id", original.uuid) not in adopted:
                raise ReplayConflict("无法核对原回复对象。")
            if event.payload.get("partial"):
                if event.payload.get("interruption_reason") == "sampling_preempted":
                    continue
                raise ReplayConflict("原回复未完成，请核对原执行结果。")
            replies.append(event)
    if needs_terminal or not replies:
        raise ReplayConflict("没有可安全回放的答复。")
    return _emit(replies, phases, run_id or owner, check)


def _ordered_replies(replies: list[Event]) -> Iterator[Event]:
    # Images can be saved ahead of earlier text. Only compare item positions
    # inside one reply: an older or unindexed item must not cross a follow-up.
    for _, items in groupby(
        replies,
        key=lambda e: (e.meta.get("assistant_segment_id"), e.meta.get("reply_to_user_message_id")),
    ):
        yield from sorted(items, key=lambda e: e.payload.get("item_index", 0))


def _phase_status(phase: Event, run_id: str) -> AssistantPhaseStatus:
    return AssistantPhaseStatus(
        run_id,
        "native" if phase.payload.get("mode") == "native" else "legacy",
        cast(Any, phase.payload.get("validation", "pending")),
        assistant_segment_id=phase.meta.get("assistant_segment_id"),
        reply_to_user_message_id=phase.meta.get("reply_to_user_message_id"),
    )


def _emit(
    replies: list[Event],
    phases: dict[str | None, Event],
    run_id: str | None,
    check: Callable[[], None] | None,
) -> Iterator[ConversationEvent]:
    # Old journals carry one run-wide status, even when replies have segment IDs.
    if run_id and (legacy := phases.pop(None, None)) is not None:
        yield _phase_status(legacy, run_id)
    for index, item in enumerate(_ordered_replies(replies)):
        if check:
            check()
        payload = item.payload
        context: _ReplyIdentity = {
            "assistant_segment_id": item.meta.get("assistant_segment_id"),
            "reply_to_user_message_id": item.meta.get("reply_to_user_message_id"),
        }
        phase = phases.pop(context["assistant_segment_id"], None)
        if phase is not None and run_id:
            target = phase.meta.get("reply_to_user_message_id")
            if target is None or target == context["reply_to_user_message_id"]:
                yield _phase_status(phase, run_id)
        offset = payload.get("item_index", index)
        if "generated_image" in payload:
            yield AssistantImage(
                item.uuid,
                offset,
                tuple(AttachmentRef.from_dict(ref) for ref in payload.get("attachments", [])),
                payload["generated_image"].get("error_code"),
                **context,
            )
            continue
        stage = normalize_phase(payload.get("phase"))
        yield AssistantMessageStart(item.uuid, stage, offset, **context)
        yield TextDelta(
            str(payload.get("content", "")),
            message_id=item.uuid,
            phase=stage,
            item_index=offset,
            **context,
        )
        if payload.get("content_parts"):
            yield AssistantMessageMetadata(item.uuid, payload["content_parts"], **context)
        yield AssistantMessageEnd(item.uuid, **context)
    yield TurnDone(stop_reason="idempotent_replay", total_tool_calls=0)
