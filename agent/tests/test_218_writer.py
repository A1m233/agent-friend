"""The journal alone must carry an independently decodable v3 window."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent.attachments import AttachmentRef
from agent.messages import Message
from agent.sessions import (
    Event,
    JsonlSessionStore,
    Session,
    SessionCacheEpoch,
    SessionCorruptError,
    SessionModelContext,
    SessionModelHistory,
    SessionRolloutRecorder,
    restore_rollout,
    rollout,
)
from agent.sessions.context_publication import committed_context_events
from agent.sessions.rollout_encoding import RolloutDecoder

from .test_rollout_changes import _commit, _initial, _stage
from .test_rollout_witness_delta import _witness
from .test_session_write_compatibility import _seed


def _rows(path: Path, start: int = 0) -> list[Event]:
    return [Event.from_jsonl(line.decode()) for line in path.read_bytes()[start:].splitlines()]


def test_committed_tool_images_match_json_without_changing_request(tmp_path: Path) -> None:
    writer, history = _initial(tmp_path)
    images = tuple(
        AttachmentRef(key * 64, f"{key}.png", "image", "image/png", 128, key * 64)
        for key in ("a", "b")
    )
    tool = Message(role="tool", content="frames", images=images, meta={"tool_call_id": "call"})
    request = tool.to_openai()
    original = json.dumps(tool.to_dict())
    history.append([tool])
    _commit(writer, history)
    committed = writer.latest_commit
    assert committed is not None
    assert committed.serialized_messages[-1] == json.loads(original)
    assert json.dumps(committed.serialized_messages[-1]) == original
    assert all("images" not in row for row in committed.serialized_messages[:-1])
    recovered = JsonlSessionStore(tmp_path).load_execution(writer.session.session_id)
    restored = recovered.restored_rollout
    assert restored and restored.commit == committed
    assert restored.history.items[-1].images == tool.images == images
    assert restored.history.items[-1].to_openai() == tool.to_openai() == request


def _replay(
    session: Session, rows: list[Event], parent: rollout.RolloutCommitState
) -> rollout.RolloutRestoreResult:
    decoder = RolloutDecoder()
    events = committed_context_events(
        (decoder.decode(row) for row in rows), parent_id=parent.commit_id
    )
    return restore_rollout(
        session,
        events=events,
        checkpoint_parent=(parent.commit_id, parent.rollout_id, parent.schema_version),
    )


@pytest.mark.parametrize("terminal", [False, True])
def test_staged_compaction_is_self_contained_only_once_accepted(
    tmp_path: Path, terminal: bool
) -> None:
    writer, history = _initial(tmp_path)
    session = writer.session
    path = tmp_path / f"{session.session_id}.jsonl"
    before = path.stat().st_size
    parent = writer.latest_commit
    assert parent is not None
    cut = Event("compaction", "cut", session.created_at, {"summary": "short"})
    history.items = [
        Message(
            role="system",
            content="short",
            meta={"synthetic": "context_summary", "compaction_id": "cut"},
        ),
        *history.items[-3:],
    ]
    history.generation += 1
    epoch = SessionCacheEpoch()
    writer.stage_request(
        history=tuple(history.items),
        model_context=SessionModelContext().snapshot,
        cache_epoch=epoch.prepare(
            persona_id=None, system_prompt="", tools=None, settings={}, model_route="{}"
        ),
        history_generation=history.generation,
        compaction_id=cut.uuid,
        run_id="first",
    )
    # No adoption on disk yet. Even a correctly encoded candidate is not a checkpoint.
    store = JsonlSessionStore(tmp_path)
    assert restore_rollout(store.load(path.stem)).commit == parent
    assert _replay(session, _rows(path, before), parent).runtime_blocked
    witness = _witness(4)
    writer.note_final_wire(witness, {"ok": True})
    writer.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=epoch,
        context_events=[cut],
        boundary="assistant_completed" if terminal else "provider_input_accepted",
        turn_terminal=terminal,
    )
    rows = _rows(path, before)
    segment, commit = rows[0], rows[-1]
    assert segment.type == "rollout_segment" and segment.meta["independent_window"]
    assert commit.type == "rollout_commit" and commit.meta["independent_window"]
    assert commit.payload["relation"] == "rewrite"
    assert commit.payload["active_event_delta"]["prefix"] == 0
    assert commit.payload["final_wire_witness_delta"]["prefix"] == 0
    assert commit.payload["final_wire_witness_delta"]["suffix"] == 0
    assert sum(row.type == "model_transcript_item" for row in rows) == 4
    assert {row.payload["kind"] for row in rows if row.type == "rollout_value"} == {
        "model_context",
        "epoch_envelope",
    }
    loaded = store.load(path.stem)
    result = _replay(loaded, rows, parent)
    assert result.commit == restore_rollout(loaded).commit
    assert result.commit and result.commit.turn_terminal is terminal
    assert result.commit.final_wire_witness == witness
    assert result.commit.item_sources and result.commit.item_sources[0] == ("cut",)
    assert result.disposition == ("exact" if terminal else "interrupted")
    assert _replay(loaded, rows, replace(parent, commit_id="other")).runtime_blocked
    assert _replay(loaded, rows, replace(parent, rollout_id="unrelated")).runtime_blocked
    assert _replay(loaded, rows, replace(parent, schema_version=4)).runtime_blocked
    assert _replay(loaded, rows[:-1], parent).runtime_blocked
    # Completing a later ordinary turn appends just the new model row.
    history.note_active_events(session)
    history.append([Message(role="assistant", content="new answer")])
    end = path.stat().st_size
    _commit(writer, history)
    assert sum(row.type == "model_transcript_item" for row in _rows(path, end)) == 1
    assert (
        _replay(store.load(path.stem), _rows(path, before), parent).commit == writer.latest_commit
    )


@pytest.mark.parametrize("version", [1, 2])
def test_migration_preserves_actual_parent_and_unapplied_business_tail(
    tmp_path: Path, version: int
) -> None:
    path = _seed(tmp_path, version)
    store = JsonlSessionStore(path.parent)
    first = store.load(path.stem)
    store.append_event(
        path.stem, Event("assistant_message", "late", first.created_at, {"content": "late"})
    )
    loaded = store.load(path.stem)
    state = restore_rollout(loaded)
    parent = state.commit
    assert parent and parent.schema_version == version
    prefix = path.read_bytes()
    writer = SessionRolloutRecorder(store, loaded, restored=parent)
    migrated = writer.commit_recovery_checkpoint(parent)
    assert migrated.turn_terminal is parent.turn_terminal
    assert migrated.active_event_uuids == parent.active_event_uuids
    assert migrated.messages == parent.messages
    assert migrated.serialized_messages == parent.serialized_messages
    assert migrated.final_wire_witness == parent.final_wire_witness
    assert path.read_bytes().startswith(prefix)
    rows = _rows(path, len(prefix))
    assert rows[0].payload["parent_commit_id"] == parent.commit_id
    assert rows[-1].payload["recovery_source_commit_id"] == parent.commit_id
    assert rows[-1].payload["active_event_delta"]["prefix"] == 0
    session = store.load(path.stem)
    after = _replay(session, rows, parent)
    assert after.commit == restore_rollout(session).commit == migrated
    assert after.reason == state.reason
    assert after.history.items == state.history.items
    with pytest.raises(ValueError, match="verified direct parent"):
        writer.commit_recovery_checkpoint(parent)


@pytest.mark.parametrize("damage", ["rollout_id", "commit_id", "contradictory_eligibility"])
def test_legacy_parent_needs_unambiguous_identity_and_eligibility(
    tmp_path: Path, damage: str
) -> None:
    path = _seed(tmp_path, 1)
    lines = path.read_bytes().splitlines(keepends=True)
    row = json.loads(lines[-1])
    if damage == "contradictory_eligibility":
        row["payload"].update(exact_eligible=True, exact_ineligibility_reason="credential_redacted")
    else:
        del row["payload"][damage]
    original = b"".join(lines[:-1]) + json.dumps(row).encode() + b"\n"
    path.write_bytes(original)
    store = JsonlSessionStore(path.parent)
    session = store.load(path.stem)
    parent = restore_rollout(session).commit
    # The legacy reader tolerates these rows. Their identities or eligibility
    # cannot be represented faithfully by an independent v3 commit.
    assert parent is not None
    writer = SessionRolloutRecorder(store, session, parent)
    with pytest.raises(SessionCorruptError, match="旧会话提交身份"):
        writer.commit_recovery_checkpoint(parent)
    assert path.read_bytes() == original


def test_migration_does_not_invent_completion_or_lose_witness(tmp_path: Path) -> None:
    writer, history = _initial(tmp_path)
    writer.note_final_wire(_witness(8), {"attempt": 3})
    history.append([Message(role="assistant", content="answer in progress")])
    writer.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="provider_input_accepted",
        turn_terminal=False,
        usage_reset_through_event_uuid="usage",
    )
    store = JsonlSessionStore(tmp_path)
    session = store.load(writer.session.session_id)
    parent = restore_rollout(session).commit
    assert parent is not None and not parent.turn_terminal
    assert parent.final_wire_witness is not None
    path = tmp_path / f"{session.session_id}.jsonl"
    start = path.stat().st_size
    recorder = SessionRolloutRecorder(store, session, parent)
    checkpoint = recorder.commit_recovery_checkpoint(parent)
    restored = _replay(session, _rows(path, start), parent)
    assert restored.reason == "interrupted_turn"
    assert restored.commit == checkpoint
    assert (
        replace(
            checkpoint,
            segment_id=parent.segment_id,
            commit_id=parent.commit_id,
            boundary=parent.boundary,
        )
        == parent
    )


@pytest.mark.parametrize("limit", [(rollout.CHECKPOINT_BYTES, 0), (0, rollout.CHECKPOINT_ROWS)])
def test_budget_resets_only_at_durable_adoption(
    tmp_path: Path, limit: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    writer, history = _initial(tmp_path)
    old = writer.segment_id
    growth = Mock(return_value=limit)
    confirm = Mock()
    monkeypatch.setattr(writer.store, "checkpoint_growth", growth, raising=False)
    monkeypatch.setattr(writer.store, "confirm_checkpoint", confirm, raising=False)
    _stage(writer, history)
    writer.discard_request()
    confirm.assert_not_called()
    assert old == writer.segment_id
    staged = _stage(writer, history)
    adopted = _commit(writer, history)
    assert old != writer.segment_id
    confirm.assert_called_once_with(writer.session.session_id, adopted.uuid)
    assert staged.payload["item_event_uuids"] == adopted.payload["item_event_uuids"]
    assert adopted.payload["relation"] == "rewrite"
    growth.return_value = (0, 0)
    history.append([Message(role="assistant", content="delta")])
    next_commit = _commit(writer, history)
    confirm.assert_called_once()
    assert next_commit.payload["relation"] == "append"
    assert len(next_commit.payload["item_event_uuids"]) == 1
    assert restore_rollout(writer.session).commit == writer.latest_commit


@pytest.mark.parametrize("budget", ["CHECKPOINT_BYTES", "CHECKPOINT_ROWS"])
def test_reopen_keeps_the_real_tail_budget_but_excludes_the_window(
    tmp_path: Path, budget: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer, history = _initial(tmp_path)
    sid = writer.session.session_id
    path = tmp_path / f"{sid}.jsonl"
    start = path.stat().st_size
    history.append([Message(role="assistant", content="new line")])
    assert _commit(writer, history).payload["relation"] == "append"
    tail = path.read_bytes()[start:]
    size, rows = len(tail), len(tail.splitlines())
    monkeypatch.setattr(rollout, budget, size if budget == "CHECKPOINT_BYTES" else rows)

    store = JsonlSessionStore(tmp_path)
    session = store.load_execution(sid)
    result = session.restored_rollout
    assert result and result.commit == writer.latest_commit
    assert store.checkpoint_growth(sid) == (size, rows)
    recorder = SessionRolloutRecorder(store, session, result.commit)
    result.history.append([Message(role="assistant", content="roll over")])
    recorder.commit(
        history=result.history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
    )
    assert recorder.segment_id != writer.segment_id
    assert store.checkpoint_growth(sid) == (0, 0)

    again = JsonlSessionStore(tmp_path)
    reopened = again.load_execution(sid)
    restored = reopened.restored_rollout
    assert restored and restored.commit == recorder.latest_commit
    assert again.checkpoint_growth(sid) == (0, 0)
    resumed = SessionRolloutRecorder(again, reopened, restored.commit)
    restored.history.append([Message(role="assistant", content="bounded delta")])
    before = path.stat().st_size
    resumed.commit(
        history=restored.history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
    )
    assert resumed.segment_id == recorder.segment_id
    assert sum(row.type == "model_transcript_item" for row in _rows(path, before)) == 1


def test_discarded_replacement_does_not_publish_or_invalidate_old_segment(tmp_path: Path) -> None:
    writer, history = _initial(tmp_path)
    sid, original = writer.session.session_id, writer.segment_id
    store = JsonlSessionStore(tmp_path)
    rejected = SessionModelHistory(items=[Message(role="assistant", content="not accepted")])
    _stage(writer, rejected)
    staged = store.read_checkpoint(sid)
    assert staged and staged.restored_rollout
    assert staged.restored_rollout.commit == writer.latest_commit
    writer.discard_request()
    history.append([Message(role="assistant", content="accepted delta")])
    commit = _commit(writer, history)
    assert commit.payload["segment_id"] == original
    assert commit.payload["relation"] == "append"
    assert not commit.meta.get("independent_window")
    latest = JsonlSessionStore(tmp_path).read_checkpoint(sid)
    assert latest and latest.restored_rollout
    assert latest.restored_rollout.commit == writer.latest_commit
    assert latest.restored_rollout.history.items == history.items


def test_migration_keeps_redaction_until_all_affected_messages_are_replaced(tmp_path: Path) -> None:
    writer, history = _initial(tmp_path)
    history.items[-1].meta["api_key"] = "redacted-value"
    _commit(writer, history)
    store = JsonlSessionStore(tmp_path)
    loaded = store.load(writer.session.session_id)
    parent = restore_rollout(loaded).commit
    assert parent and not parent.exact_eligible
    recorder = SessionRolloutRecorder(store, loaded, parent)
    checkpoint = recorder.commit_recovery_checkpoint(parent)
    assert not checkpoint.exact_eligible
    assert checkpoint.exact_ineligibility_reason == "credential_redacted"
    assert checkpoint.serialized_messages == parent.serialized_messages
    restored = restore_rollout(store.load(loaded.session_id))
    assert restored.commit == checkpoint and restored.reason == "credential_redacted"

    restored.history.items = [Message(role="assistant", content="clean window")]
    recorder.commit(
        history=restored.history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
        force_checkpoint=True,
    )
    assert restore_rollout(store.load(loaded.session_id)).exact_continuation_candidate
    assert b"redacted-value" not in (tmp_path / f"{loaded.session_id}.jsonl").read_bytes()


def test_hint_failure_does_not_turn_success_into_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer, history = _initial(tmp_path)
    confirm = Mock(side_effect=OSError("busy"))
    monkeypatch.setattr(writer.store, "confirm_checkpoint", confirm, raising=False)
    writer.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
        force_checkpoint=True,
    )
    confirm.assert_called_once()
    assert restore_rollout(writer.session).commit == writer.latest_commit
