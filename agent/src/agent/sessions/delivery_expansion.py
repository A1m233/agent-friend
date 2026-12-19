"""Prove a legacy delivery unfolded a still-active, committed summary."""

from __future__ import annotations

from ..context.checkpoints import resolve_prior_summary
from .errors import SessionCorruptError
from .events import ROLLOUT_EVENT_TYPES, Event
from .execution_loading import restore_prefix
from .rollout import RolloutCommitState
from .session import Session
from .steering import applied_receipt_ids, events_at_application


def is_expanded_delivery(session: Session, parent: RolloutCommitState | None) -> bool:
    """Cold-open guard for the proven legacy failure, never a repair or migration.

    A still-projectable raw checkpoint can be folded normally. Read the old
    journal only when the model snapshot has lost a specific active summary.
    """
    if parent is None or parent.schema_version != 1:
        return False
    checkpoint = session.latest_compaction()
    if checkpoint is None or any(
        item.uuid == checkpoint.payload.get("summary_message_uuid") for item in parent.messages
    ):
        return False
    resolution = resolve_prior_summary(session.active_events, list(parent.messages), scope="model")
    if resolution.status != "invalid":
        return False
    if session.journal_reader is None:
        rows = session.events
        session = Session.from_events([row for row in rows if row.type not in ROLLOUT_EVENT_TYPES])
        session.journal_reader = lambda: iter(rows)
    try:
        recover_expanded_prefix(session, parent, session.model_event_uuids())
    except SessionCorruptError:
        return False
    return True


def _validate_suffix(suffix: list[Event], delivery_end: int) -> None:
    # A model-only rewrite, a change of branch or an external action requires
    # evidence outside this narrowly scoped offline repair.
    accepted = {
        "todo_reminder",
        "system_trigger",
        "user_message",
        "user_input_received",
        "input_applied",
        "delivery_applied",
        "assistant_message",
        "provider_reasoning_state",
        "run_started",
        "run_error",
        "run_terminal",
        "memory_observation",
        "assistant_phase",
        "image_delivery",
        "model_context",
        "skill_catalog_state",
    }
    for event in suffix:
        if (
            event.type not in accepted
            or event.payload.get("partial") is True
            or event.payload.get("sanitize_failed_model_call") is True
            or (
                event.type == "system_trigger"
                and event.payload.get("source_kind")
                not in {"cross_session_message", "todo_reminder"}
            )
        ):
            raise SessionCorruptError("展开前后存在无法安全恢复的操作")
    # Match both halves of every adopted share, not just a later assistant
    # message that happens to carry the same display label.
    applied = events_at_application(suffix)
    receipts = {row.uuid for row in suffix if row.type == "user_input_received"}
    adopted = {row.uuid for row in applied if row.type == "user_message"}
    if not receipts.intersection(adopted) <= applied_receipt_ids(suffix):
        raise SessionCorruptError("收件与采纳的运行归属不一致")
    before_rewrite = {event.uuid for event in suffix[:delivery_end]}
    delivered: set[str] = set()
    for index, marker in enumerate(applied):
        if marker.type == "assistant_message":
            owner = marker.meta.get("message_source")
            if (
                isinstance(owner, dict)
                and owner.get("kind") == "agent_initiated"
                and marker.uuid not in delivered
            ):
                raise SessionCorruptError("主动消息缺少对应来源")
        if (
            marker.type != "system_trigger"
            or marker.payload.get("source_kind") != "cross_session_message"
        ):
            continue
        source = marker.meta.get("message_source")
        if (
            not isinstance(source, dict)
            or source.get("kind") != "agent_initiated"
            or not all(
                isinstance(source.get(key), str) and source[key]
                for key in ("delivery_id", "source_session_id", "source_run_id")
            )
            or index + 1 >= len(applied)
        ):
            raise SessionCorruptError("主动消息来源不完整")
        message = applied[index + 1]
        delivery_id = source["delivery_id"]
        if (
            marker.uuid != f"delivery-source-{delivery_id}"
            or message.type != "assistant_message"
            or message.uuid != f"delivery-{delivery_id}"
            or message.meta.get("message_source") != source
            or marker.meta.get("run_id") != message.uuid
            or message.meta.get("run_id") != message.uuid
        ):
            raise SessionCorruptError("主动消息与投递来源不匹配")
        delivered.add(message.uuid)
    if before_rewrite.isdisjoint(delivered):
        raise SessionCorruptError("历史改写前缺少有效的主动投递")


def recover_expanded_prefix(
    session: Session, parent: RolloutCommitState, current: tuple[str, ...]
) -> RolloutCommitState:
    """Select the last consistent terminal before the verified v1 rewrite."""
    checkpoint = session.latest_compaction()
    if (
        checkpoint is None
        or session.journal_reader is None
        or len({event.uuid for event in session.events}) != len(session.events)
    ):
        raise SessionCorruptError("无法验证当前分支的压缩来源")
    covered = checkpoint.payload.get("business_covered_through_uuid")
    summary = checkpoint.payload.get("summary_message_uuid")
    source = next((event for event in session.active_events if event.uuid == covered), None)
    if (
        source is None
        or not isinstance(covered, str)
        or not covered
        or not isinstance(summary, str)
        or not summary
        or any(m.uuid == summary for m in parent.messages)
        or not any(m.uuid == covered for m in parent.messages)
    ):
        raise SessionCorruptError("未发现有效摘要丢失并重新引入原文的证据")
    role = {
        "user_message": "user",
        "user_input_received": "user",
        "assistant_message": "assistant",
        "tool_call_result": "tool",
    }.get(source.type)

    prefix_id = ""
    prefix_end = 0
    business_count = 0
    delivery_end = 0
    covered_refs: set[str] = set()
    summary_refs: set[str] = set()
    # Use the verified chain, not the size of the transcript. In particular,
    # ignore the stale intermediate commits that omitted the reminder receipt.
    for row in session.journal_reader():
        if row.type not in ROLLOUT_EVENT_TYPES:
            business_count += 1
        if business_count == 0 or business_count > len(session.events):
            raise SessionCorruptError("会话业务记录与原始日志不一致")
        payload = row.payload
        if row.type == "model_transcript_item":
            message = payload.get("message")
            if isinstance(message, dict):
                if (
                    message.get("uuid") == covered
                    and message.get("role") == role
                    and message.get("content") == source.payload.get("content", "")
                ):
                    covered_refs.add(row.uuid)
                elif message.get("uuid") == summary:
                    summary_refs.add(row.uuid)
        if row.type != "rollout_commit":
            continue
        if delivery_end:
            if payload.get("boundary") not in {
                "user_input_accepted",
                "provider_input_accepted",
                "assistant_completed",
            }:
                raise SessionCorruptError("展开后包含不能解释的模型提交")
            continue
        ids = payload.get("active_event_uuids")
        if not isinstance(ids, list) or checkpoint.uuid not in ids:
            continue
        refs = payload.get("item_event_uuids")
        if (
            payload.get("schema_version") == 1
            and payload.get("relation") == "rewrite"
            and payload.get("boundary") == "assistant_completed"
            and payload.get("exact_ineligibility_reason") == "external_message"
            and payload.get("turn_terminal") is True
            and isinstance(refs, list)
            and not covered_refs.isdisjoint(refs)
            and summary_refs.isdisjoint(refs)
            and tuple(ids) == current[: len(ids)]
        ):
            if (
                tuple(ids)
                != Session.from_events(session.events[:business_count]).model_event_uuids()
            ):
                raise SessionCorruptError("主动投递提交的来源不完整")
            delivery_end = business_count
        elif payload.get("turn_terminal") is True and tuple(ids) == current[: len(ids)]:
            prefix_id, prefix_end = row.uuid, business_count

    if not prefix_id or delivery_end <= prefix_end or business_count != len(session.events):
        raise SessionCorruptError("没有可验证的旧版主动投递展开记录")
    _validate_suffix(session.events[prefix_end:], delivery_end - prefix_end)
    result = restore_prefix(session, prefix_id)
    prefix = result.commit
    if (
        result.runtime_blocked
        or prefix is None
        or prefix.commit_id != prefix_id
        or not prefix.turn_terminal
        or prefix.provider_request_count > parent.provider_request_count
        or prefix.active_event_uuids
        != Session.from_events(session.events[:prefix_end]).model_event_uuids()
        or any(message.uuid == covered for message in prefix.messages)
    ):
        raise SessionCorruptError("原压缩提交与业务前缀不一致")
    prior = resolve_prior_summary(session.active_events, list(prefix.messages), scope="model")
    if prior.status != "materialized":
        raise SessionCorruptError("原压缩提交的摘要无法验证")
    return prefix
