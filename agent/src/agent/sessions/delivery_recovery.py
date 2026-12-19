"""Offline recovery for verified delivery forks and accidental expansion of a summary."""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..context.checkpoints import resolve_prior_summary
from ..context.turns import safe_compaction_boundaries
from .cache_epoch import SessionCacheEpoch
from .delivery_expansion import recover_expanded_prefix
from .errors import (
    HistoryRecoveryError,
    SessionCorruptError,
    SessionNotFoundError,
    SessionPersistError,
)
from .events import ROLLOUT_EVENT_TYPES, Event
from .execution_loading import load_execution_session
from .model_context import SessionModelContext
from .model_history import SessionModelHistory, model_relevant_event_uuids
from .rollout import RolloutCommitState, SessionRolloutRecorder, serialize_message
from .session import Session
from .store import JsonlSessionStore
from .store_types import SessionReadState, SourceVersion


def _business_digest(events: list[Event]) -> str:
    digest = hashlib.sha256()
    for event in events:
        digest.update(event.to_jsonl().encode("utf-8") + b"\n")
    return digest.hexdigest()


@dataclass(frozen=True)
class _Recovery:
    history: SessionModelHistory
    prefix_items: int
    reason: str
    model_context: SessionModelContext
    cache_epoch: SessionCacheEpoch
    parent: RolloutCommitState | None = None
    recovery_source_commit_id: str | None = None


def _recover_fork(
    store: JsonlSessionStore, session: Session, current: tuple[str, ...]
) -> _Recovery:
    """Only the old second-root bug permits removing a broken rollout chain."""
    restored = session.restored_rollout
    assert restored is not None and restored.commit is not None
    if not restored.commit.turn_terminal:
        raise SessionCorruptError("不是可恢复的主动投递历史断链")
    session_id = session.session_id
    history = restored.history
    prefix_ids = history.active_event_uuids
    if not prefix_ids or current[: len(prefix_ids)] != prefix_ids:
        raise SessionCorruptError("已验证历史的业务前缀发生变化")
    suffix_ids = set(current[len(prefix_ids) :])
    suffix = [event for event in session.active_events if event.uuid in suffix_ids]
    safe_types = {
        "system_trigger",
        "assistant_message",
        "user_message",
        "skill_catalog_state",
        "run_error",
        "tool_context_edit",
    }
    if not suffix or any(event.type not in safe_types for event in suffix):
        raise SessionCorruptError("断链后包含不能安全重建的业务变化")
    if not any(
        event.type == "assistant_message"
        and event.meta.get("message_source", {}).get("kind") == "agent_initiated"
        for event in suffix
    ):
        raise SessionCorruptError("缺少主动投递来源")

    # Check the first rejected commit, not an arbitrary later lookalike.
    business: list[Event] = []
    state = SessionReadState()
    found_prefix = False
    rejected: Event | None = None
    # This repair copies business rows into a new journal. The ordinary reader
    # hides unpublished candidates, but a rewrite must account for every row.
    for event in store._iter_journal(session_id, state):
        if event.type not in ROLLOUT_EVENT_TYPES:
            if len(business) >= len(session.events) or event != session.events[len(business)]:
                raise SessionCorruptError("存在未确认的上下文记录，拒绝重写会话")
            business.append(event)
        if event.type == "rollout_commit":
            if found_prefix and rejected is None:
                rejected = event
            if event.payload.get("commit_id") == restored.commit.commit_id:
                found_prefix = True
    if len(business) != len(session.events):
        raise SessionCorruptError("会话业务记录与原始日志不一致")
    if state.diagnostics.parse_error_count:
        raise SessionCorruptError("存在损坏行，拒绝恢复")
    boundary_index = next(
        index for index, event in enumerate(business) if event.uuid == prefix_ids[-1]
    )
    harmless = {
        "run_started",
        "run_terminal",
        "memory_observation",
        "assistant_phase",
        "image_delivery",
        "model_context",
    }
    if any(event.type not in safe_types | harmless for event in business[boundary_index + 1 :]):
        raise SessionCorruptError("断链后包含不能安全重建的原始业务变化")
    if (
        rejected is None
        or rejected.payload.get("base_commit_id") is not None
        or rejected.payload.get("boundary") != "assistant_completed"
        or rejected.payload.get("exact_ineligibility_reason") != "external_message"
        or rejected.payload.get("turn_terminal") is not True
    ):
        raise SessionCorruptError("断链不符合旧版主动投递故障特征")
    before_items = len(history.items)
    tail = Session.from_events([business[0], *suffix])
    history.append(tail.business_llm_messages)
    history.active_event_uuids = current
    history.generation += 1
    reason = "validated_delivery_recovery"
    restored.cache_epoch.advance(reason)
    return _Recovery(history, before_items, reason, restored.model_context, restored.cache_epoch)


def _recover_expansion(session: Session, current: tuple[str, ...]) -> _Recovery:
    restored = session.restored_rollout
    assert restored is not None and restored.commit is not None
    parent = restored.commit
    prefix = recover_expanded_prefix(session, parent, current)
    reason = "validated_expansion_recovery"
    history = SessionModelHistory.from_persisted(
        prefix.messages,
        active_event_uuids=prefix.active_event_uuids,
        generation=parent.history_generation + 1,
        provider_request_count=parent.provider_request_count,
        reason=reason,
    )
    try:
        history.reconcile(session)
    except HistoryRecoveryError as exc:
        raise SessionCorruptError("无法验证展开后新增的来源和回复") from exc
    if (
        history.active_event_uuids != current
        or tuple(serialize_message(m)[0] for m in history.items[: len(prefix.messages)])
        != prefix.serialized_messages
    ):
        raise SessionCorruptError("恢复候选改变了已验证的模型历史前缀")
    epoch = SessionCacheEpoch(generation=parent.cache_epoch.generation + 1, reason=reason)
    return _Recovery(
        history,
        len(prefix.messages),
        reason,
        SessionModelContext(),
        epoch,
        parent,
        prefix.commit_id,
    )


def _copy(source: Path, destination: Path) -> None:
    with source.open("rb") as input_file, destination.open("xb") as output:
        shutil.copyfileobj(input_file, output)
        output.flush()
        os.fsync(output.fileno())


def _publish(store: JsonlSessionStore, source: Path, version: SourceVersion, staged: Path) -> Path:
    backup = source.with_name(f"{source.name}.{uuid4().hex}.backup")
    _copy(source, backup)
    with staged.open("rb+") as output:
        os.fsync(output.fileno())
    if store._source_version(source) != version:
        raise SessionPersistError("备份期间输入已变化，原文件保留")
    os.replace(staged, source)
    if os.name != "nt":
        descriptor = os.open(source.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return backup


def _validate_copy(
    store: JsonlSessionStore,
    session_id: str,
    expected: _Recovery,
    business_digest: str,
    checkpoint_id: str | None,
) -> None:
    # Re-read the actual file, bypassing all disposable execution snapshots.
    session = load_execution_session(lambda state: store.iter_events(session_id, state))
    after = session.restored_rollout
    if (
        session.load_diagnostics.parse_error_count
        or after is None
        or after.runtime_blocked
        or after.disposition in {"corrupt_committed_history", "incompatible_rollout_schema"}
        or after.commit is None
        or after.commit.commit_id != checkpoint_id
        or after.commit.exact_ineligibility_reason != expected.reason
        or after.commit.provider_request_count != expected.history.provider_request_count
        or after.commit.serialized_messages
        != tuple(serialize_message(item)[0] for item in expected.history.items)
        or after.commit.active_event_uuids != expected.history.active_event_uuids
        or _business_digest(session.events) != business_digest
    ):
        raise SessionCorruptError("恢复文件未通过独立校验")


def recover_delivery_history(
    store: JsonlSessionStore, session_id: str, *, apply: bool = False
) -> dict[str, object]:
    """Preview a verified repair. Only an explicit apply may publish the staged copy."""
    lease = store.acquire_writer_lease(session_id)
    try:
        with store.maintenance_guard(session_id):
            source = store._existing_path(session_id)
            if source is None:
                raise SessionNotFoundError(session_id)
            version = store._source_version(source)
            # Verify the original chain even if an execution snapshot is available.
            session = load_execution_session(lambda state: store.iter_events(session_id, state))
            store.bind_execution_projection(session)
            restored = session.restored_rollout
            if (
                restored is None
                or (
                    restored.runtime_blocked and restored.disposition != "corrupt_committed_history"
                )
                or restored.commit is None
                or session.load_diagnostics.parse_error_count
                or restored.disposition == "incompatible_rollout_schema"
            ):
                raise SessionCorruptError("不是可恢复的主动投递历史")
            if (
                not restored.runtime_blocked
                and restored.commit.exact_ineligibility_reason == "validated_expansion_recovery"
            ):
                return {"session_id": session_id, "applied": False, "already_recovered": True}
            current = model_relevant_event_uuids(session)
            candidate = (
                _recover_fork(store, session, current)
                if restored.disposition == "corrupt_committed_history"
                else _recover_expansion(session, current)
            )
            history = candidate.history
            try:
                safe_compaction_boundaries(history.items)
            except ValueError as exc:
                raise SessionCorruptError("恢复后的工具事务不完整") from exc
            summary = resolve_prior_summary(session.active_events, history.items, scope="model")
            if summary.status == "invalid" or (
                candidate.parent is not None and summary.status != "materialized"
            ):
                raise SessionCorruptError(f"恢复后的摘要无效: {summary.invalid_reason}")

            expected_business = _business_digest(session.events)
            with TemporaryDirectory(prefix=".delivery-recovery-", dir=store.base_dir) as work:
                staged_store = JsonlSessionStore(work)
                staged = Path(work) / source.name
                if candidate.parent is not None:
                    # Preserve every byte of the valid journal, including the mistaken rewrite.
                    _copy(source, staged)
                else:
                    with staged.open("xb") as output:
                        for event in session.events:
                            output.write(event.to_jsonl().encode("utf-8") + b"\n")
                        output.flush()
                        os.fsync(output.fileno())
                staged_session = staged_store.load_verified_business(session_id)
                recorder = SessionRolloutRecorder(staged_store, staged_session, candidate.parent)
                recorder.commit(
                    history=history,
                    model_context=candidate.model_context,
                    cache_epoch=candidate.cache_epoch,
                    boundary="manual_checkpoint",
                    turn_terminal=True,
                    exact_ineligibility_reason=candidate.reason,
                    recovery_source_commit_id=candidate.recovery_source_commit_id,
                    usage_reset_through_event_uuid=session.events[-1].uuid,
                )
                _validate_copy(
                    staged_store, session_id, candidate, expected_business, recorder.commit_id
                )
                if store._source_version(source) != version:
                    raise SessionPersistError("恢复输入已变化，拒绝发布")
                report: dict[str, object] = {
                    "session_id": session_id,
                    "reason": candidate.reason,
                    "business_events": len(session.events),
                    "business_sha256": expected_business,
                    "verified_prefix_items": candidate.prefix_items,
                    "recovered_items": len(history.items),
                    "recovery_source_commit_id": candidate.recovery_source_commit_id,
                    "summary_status": summary.status,
                    "before_bytes": version[2],
                    "after_bytes": staged.stat().st_size,
                    "applied": False,
                    "backup": None,
                }
                if apply:
                    backup = _publish(store, source, version, staged)
                    _validate_copy(
                        store, session_id, candidate, expected_business, recorder.commit_id
                    )
                    report.update(applied=True, backup=str(backup))
                return report
    finally:
        lease.release()
