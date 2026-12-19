"""The legacy journal is intact, but an external delivery unfolded a summary."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agent.context.checkpoints import (
    bind_business_boundary,
    checkpoint_prefix_digest,
    compaction_payload,
    summary_message,
)
from agent.context.protocol import CompactionRecord
from agent.messages import Message
from agent.sessions.delivery_expansion import is_expanded_delivery
from agent.sessions.delivery_recovery import recover_delivery_history
from agent.sessions.errors import HistoryRecoveryError, SessionPersistError
from agent.sessions.events import Event, EventType
from agent.sessions.manager import delivered_message_events
from agent.sessions.rollout import _digest, restore_rollout, serialize_message

from agent import JsonlSessionStore, Session, SessionCorruptError

from .test_session_rollout import _create, _manager, _RecordingLLM, _run


def _row(kind: EventType, uid: str, **payload: Any) -> Event:
    return Event(kind, uid, datetime.now(UTC), payload)


def _commit_v1(
    session: Session,
    uid: str,
    messages: list[Message],
    *,
    parent: str | None = None,
    reason: str | None = None,
    missing: str | None = None,
    terminal: bool = True,
) -> None:
    """Write the original v1 contract independently of the current writer."""
    segment = f"segment-{uid}"
    common = {"schema_version": 1, "rollout_id": "original", "segment_id": segment}
    session.append(_row("rollout_segment", segment, **common, parent_commit_id=parent))
    refs = []
    serialized = [serialize_message(message)[0] for message in messages]
    for pos, message in enumerate(serialized):
        ref = f"item-{uid}-{pos}"
        refs.append(ref)
        session.append(
            _row(
                "model_transcript_item",
                ref,
                **common,
                message=message,
                ordinal=pos,
                message_sha256=_digest("model-message", message),
            )
        )
    manifest = {
        "version": 1,
        "transcript_schema_version": 1,
        "cache_epoch_id": "old-epoch",
        "reason": reason or "session_start",
        "generation": 2,
        "history_generation": 1,
        "compaction_id": "summary",
    }
    session.append(
        _row(
            "rollout_commit",
            uid,
            **common,
            commit_id=uid,
            base_commit_id=parent,
            relation="rewrite",
            history_generation=1,
            provider_request_count=7 if parent else 5,
            item_count=len(messages),
            item_event_uuids=refs,
            transcript_sha256=_digest("model-transcript", serialized),
            active_event_uuids=[i for i in session.model_event_uuids() if i != missing],
            boundary="assistant_completed" if terminal else "user_input_accepted",
            turn_terminal=terminal,
            epoch_manifest={**manifest, "fingerprint": _digest("epoch-manifest", manifest)},
            exact_eligible=reason is None,
            exact_ineligibility_reason=reason,
        )
    )


def _expanded(
    tmp_path: Path, *, reason: str = "external_message", fault: str = ""
) -> tuple[JsonlSessionStore, str, Path]:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    manager.close()
    session = store.load(sid)
    session.append(_row("user_message", "old", content="archived question"))
    session.append(_row("assistant_message", "answer", content="archived answer"))
    session.append(_row("user_message", "recent", content="recent task"))
    session.append(_row("assistant_message", "recent-answer", content="started"))
    messages = session.business_llm_messages
    record = bind_business_boundary(
        CompactionRecord(
            summary="retained facts",
            checkpoint_version=3,
            scope="model",
            covered_through_uuid="answer",
            summary_source_from_uuid="old",
            retained_from_uuid="recent",
            summary_message_uuid="summary-item",
            model_prefix_sha256=checkpoint_prefix_digest(
                ["old", "answer"] if fault == "valid" else ["model-only", "old", "answer"]
            ),
            activity_id="summary",
        ),
        messages,
        session.active_events,
    )
    payload = compaction_payload(record)
    if fault == "stale":
        payload["business_prefix_sha256"] = "wrong"
    session.append(_row("compaction", "summary", **payload))
    folded = [summary_message("retained facts", "summary-item", "summary"), *messages[2:]]
    _commit_v1(session, "good", folded)
    session.append(_row("todo_reminder", "reminder", title="send slides", recurrence="once"))
    session.append(_row("system_trigger", "trigger", source_kind="todo_reminder"))
    session.append(
        Event(
            "assistant_message",
            "reply",
            datetime.now(UTC),
            {"content": "slides are due"},
            {"context_usage": {"model": session.current_model, "prompt_tokens": 123456}},
        )
    )
    # The resident model view did not see the earlier reminder receipt.
    _commit_v1(
        session,
        "missing",
        [*folded, session.business_llm_messages[-1]],
        parent="good",
        missing="reminder",
    )
    marker, delivery = delivered_message_events("d", "prepared share", "other", "wake")
    if fault == "unpaired":
        marker.meta["run_id"] = "wrong"
    session.append(marker)
    session.append(delivery)
    if fault == "changed":
        session.events[2].payload["content"] = "revised after the original summary"
    _commit_v1(session, "expanded", session.business_llm_messages, parent="missing", reason=reason)
    if fault == "changed":
        session.events[2].payload["content"] = "archived answer"
    session.append(_row("user_message", "first", content="failed question 1"))
    session.append(_row("run_error", "failure-1", code="context_compaction_unavailable"))
    session.append(
        Event(
            "user_input_received",
            "second",
            datetime.now(UTC),
            {"content": "failed question 2"},
            {"run_id": "second-run"},
        )
    )
    session.append(
        Event(
            "input_applied",
            "apply",
            datetime.now(UTC),
            {"message_ids": ["second"]},
            {"run_id": "unrelated" if fault == "owner" else "second-run"},
        )
    )
    _commit_v1(session, "latest", session.business_llm_messages, parent="expanded", terminal=False)
    session.append(_row("run_error", "failure-2", code="context_compaction_unavailable"))
    if fault == "tool":
        session.append(_row("tool_execution_checkpoint", "sent"))
    if fault == "edit":
        session.append(_row("turn_rewrite", "edit", inactive_event_uuids=["recent"]))
    path = store.base_dir / f"{sid}.jsonl"
    with path.open("ab") as output:
        for row in session.events[1:]:
            output.write(row.to_jsonl().encode("utf-8") + b"\r\n")
    return store, sid, path


def test_expanded_journal_recovery_only_appends_one_verified_manual_checkpoint(
    tmp_path: Path,
) -> None:
    store, sid, path = _expanded(tmp_path)
    before = path.read_bytes()
    raw = store.load(sid)
    assert is_expanded_delivery(raw, restore_rollout(raw).commit)
    loaded = store.load_execution(sid)
    assert loaded.restored_rollout is not None
    assert is_expanded_delivery(loaded, loaded.restored_rollout.commit)
    blocked = _manager(tmp_path, _RecordingLLM())
    try:
        with pytest.raises(HistoryRecoveryError) as exc:
            blocked.start_conversation(blocked.open_for_execution(sid))
        assert exc.value.reason == "expanded_delivery"
    finally:
        blocked.close()
    preview = recover_delivery_history(store, sid)
    assert preview["applied"] is False
    assert preview["verified_prefix_items"] == 3
    assert preview["recovery_source_commit_id"] == "good"
    assert preview["summary_status"] == "materialized"
    assert path.read_bytes() == before
    assert not list(store.base_dir.glob("*.backup"))
    result = recover_delivery_history(store, sid, apply=True)
    assert result["applied"] is True
    assert Path(str(result["backup"])).read_bytes() == before
    after = path.read_bytes()
    assert after.startswith(before)
    commit = store.load(sid).events[-1].payload
    assert commit["boundary"] == "manual_checkpoint"
    assert commit["base_commit_id"] == "latest"
    assert commit["recovery_source_commit_id"] == "good"
    assert commit["provider_request_count"] == 7
    assert commit["final_wire_witness"] is None
    assert commit["epoch_manifest"]["cache_epoch_id"] != "old-epoch"
    assert commit["usage_reset_through_event_uuid"] == "failure-2"
    restored = store.load_execution(sid).restored_rollout
    assert restored is not None
    assert not is_expanded_delivery(store.load(sid), restored.commit)
    assert [item.uuid for item in restored.history.items] == [
        "summary-item",
        "recent",
        "recent-answer",
        "reminder-reminder-state",
        "reply",
        "delivery-source-d",
        "delivery-d",
        "first",
        "second",
    ]
    assert recover_delivery_history(store, sid, apply=True)["already_recovered"] is True
    assert path.read_bytes() == after
    assert len(list(store.base_dir.glob("*.backup"))) == 1

    model = _RecordingLLM()
    manager = _manager(tmp_path, model)
    try:
        conv = manager.start_conversation(manager.open_for_execution(sid))
        assert conv.measurements.last_input_tokens is None
        _run(manager, sid, "continue")
    finally:
        manager.close()
    assert len(model.received) == 1
    contents = [item.get("content") for item in model.received[0]]
    assert "archived answer" not in contents
    assert "archived question" not in contents
    assert sum("retained facts" in str(content) for content in contents) == 1
    assert sum("send slides" in str(content) for content in contents) == 1
    for content in ("prepared share", "failed question 1", "failed question 2", "continue"):
        assert contents.count(content) == 1
    reopened = _manager(tmp_path, _RecordingLLM())
    try:
        conv = reopened.start_conversation(reopened.open_for_execution(sid))
        assert conv.measurements.last_input_tokens != 123456
    finally:
        reopened.close()


@pytest.mark.parametrize(
    "fault", ["stale", "unpaired", "tool", "edit", "unexplained", "changed", "owner"]
)
def test_refuses_unverified_expansion(tmp_path: Path, fault: str) -> None:
    reason = "edited" if fault == "unexplained" else "external_message"
    store, sid, path = _expanded(tmp_path, reason=reason, fault=fault)
    before = path.read_bytes()
    loaded = store.load_execution(sid)
    assert loaded.restored_rollout is not None
    assert not is_expanded_delivery(loaded, loaded.restored_rollout.commit)
    with pytest.raises(SessionCorruptError):
        recover_delivery_history(store, sid, apply=True)
    assert path.read_bytes() == before
    assert not list(store.base_dir.glob("*.backup"))


def test_usable_raw_summary_does_not_block_cold_load(tmp_path: Path) -> None:
    store, sid, _ = _expanded(tmp_path, fault="valid")
    loaded = store.load_execution(sid)
    assert loaded.restored_rollout is not None
    assert not is_expanded_delivery(loaded, loaded.restored_rollout.commit)


def test_source_changed_after_staged_validation_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.sessions import delivery_recovery

    store, sid, path = _expanded(tmp_path)
    before = path.read_bytes()
    validate = delivery_recovery._validate_copy
    appended = _row("memory_observation", "later").to_jsonl().encode("utf-8") + b"\n"

    def change_source(*args: Any) -> None:
        validate(*args)
        with path.open("ab") as source:
            source.write(appended)

    monkeypatch.setattr(delivery_recovery, "_validate_copy", change_source)
    with pytest.raises(SessionPersistError, match="恢复输入已变化"):
        recover_delivery_history(store, sid, apply=True)
    assert path.read_bytes() == before + appended
    assert not list(store.base_dir.glob("*.backup"))
