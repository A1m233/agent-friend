"""Compatibility, source binding and incremental work across a rollout boundary."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from agent.messages import Message
from agent.sessions import (
    Event,
    JsonlSessionStore,
    Session,
    SessionCacheEpoch,
    SessionModelContext,
    SessionModelHistory,
    SessionRolloutRecorder,
    restore_rollout,
    rollout,
)
from agent.sessions.rollout_encoding import RolloutEncoder


def _new(store: JsonlSessionStore) -> Session:
    session = Session.new(title="history", persona="default", model="fake")
    store.create(session)
    return session


def _commit(recorder: SessionRolloutRecorder, history: SessionModelHistory) -> None:
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
    )


def _seed_v1(store: JsonlSessionStore) -> Session:
    """Old inline records with an actual model-only item, no v2 fields."""
    session = _new(store)
    item = Message(role="assistant", content="accepted prefix").to_dict()
    common = {"schema_version": 1, "rollout_id": "old", "segment_id": "one"}
    epoch = rollout.serialize_epoch(
        SessionCacheEpoch(), history_generation=0, compaction_id=None, schema_version=1
    )
    store.append_events(
        session.session_id,
        [
            Event("rollout_segment", "one", session.created_at, common),
            Event(
                "model_transcript_item",
                "item",
                session.created_at,
                {
                    **common,
                    "message": item,
                    "message_sha256": rollout._digest("model-message", item),
                },
            ),
            Event(
                "rollout_commit",
                "parent",
                session.created_at,
                {
                    **common,
                    "commit_id": "parent",
                    "relation": "append",
                    "item_event_uuids": ["item"],
                    "item_count": 1,
                    "transcript_sha256": rollout._digest("model-transcript", [item]),
                    "active_event_uuids": [session.session_id],
                    "history_generation": 0,
                    "epoch_manifest": epoch,
                    "model_context": {},
                    "turn_terminal": True,
                },
            ),
        ],
    )
    return store.load(session.session_id)


def test_read_v1_then_append_a_v3_segment_over_the_verified_parent(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path)
    session = _seed_v1(store)
    path = store.base_dir / f"{session.session_id}.jsonl"
    original = path.read_bytes()
    previous = restore_rollout(session)
    assert previous.exact_continuation_candidate
    assert previous.commit is not None and previous.commit.schema_version == 1
    recorder = SessionRolloutRecorder(store, session, restored=previous.commit)
    assert path.read_bytes() == original
    previous.history.append([Message(role="assistant", content="tail")])
    _commit(recorder, previous.history)
    upgraded = store.load(session.session_id)
    segment, item, terminal = [
        event for event in upgraded.events if event.payload.get("schema_version") == 3
    ]
    assert segment.type == "rollout_segment"
    assert segment.payload["parent_commit_id"] == "parent"
    assert terminal.payload["base_commit_id"] == "parent"
    assert terminal.payload["epoch_manifest"]["transcript_schema_version"] == 3
    assert terminal.payload["relation"] == "append"
    assert item.payload["ordinal"] == 1
    assert path.read_bytes().startswith(original)
    restored = restore_rollout(upgraded)
    assert restored.exact_continuation_candidate
    assert [m.content for m in restored.history.items] == ["accepted prefix", "tail"]
    # A process stopped after declaring the segment has not committed its tail.
    interrupted = restore_rollout(Session.from_events(upgraded.events[:-1]))
    assert interrupted.commit == previous.commit
    assert [m.content for m in interrupted.history.items] == ["accepted prefix"]
    another = replace(terminal, payload={**terminal.payload, "schema_version": 1})
    downgraded = restore_rollout(Session.from_events([*upgraded.events[:-1], another]))
    assert downgraded.disposition == "corrupt_committed_history"
    assert downgraded.commit == previous.commit


@pytest.mark.parametrize(
    "target",
    [
        "source_event_uuids",
        "segment_id",
        "ordinal",
        "active_event_uuids",
        "model_context",
        "provider_request_count",
        "recovery_source_commit_id",
        "session_identity",
        "missing_segment",
    ],
)
def test_v2_rejects_a_rebound_item_even_with_valid_message_hash(
    tmp_path: Path, target: str
) -> None:
    store = JsonlSessionStore(tmp_path)
    session = _new(store)
    reminder = Event("todo_reminder", "reminder", session.created_at, {"title": "check"})
    store.append_event(session.session_id, reminder)
    session.append(reminder)
    history = SessionModelHistory.from_session(session)
    _commit(SessionRolloutRecorder(store, session), history)
    loaded = store.load(session.session_id)
    item = next(e for e in loaded.events if e.type == "model_transcript_item")
    assert item.payload["message"]["uuid"] == "reminder-reminder-state"
    assert item.payload["source_event_uuids"] == ["reminder"]
    if target == "missing_segment":
        loaded.events = [e for e in loaded.events if e.type != "rollout_segment"]
    elif target in {"source_event_uuids", "segment_id", "ordinal"}:
        item.payload[target] = {
            "source_event_uuids": ["wrong"],
            "segment_id": "wrong",
            "ordinal": 1,
        }[target]
    else:
        loaded.events[-1].payload[target] = {
            "active_event_uuids": [session.session_id],
            "model_context": {"surface": "other"},
            "provider_request_count": 7,
            "recovery_source_commit_id": "made-up",
            "session_identity": "other",
        }[target]
    restored = restore_rollout(loaded)
    assert restored.runtime_blocked and restored.commit is None
    assert restored.history.items == []


@pytest.mark.parametrize("first", [True, False])
def test_first_segment_must_not_open_an_ambiguous_migration(tmp_path: Path, first: bool) -> None:
    store = JsonlSessionStore(tmp_path)
    session = _new(store)
    session.append(Event("user_message", "initial", session.created_at, {"content": "start"}))
    recorder = SessionRolloutRecorder(store, session)
    recorder.commit(
        history=SessionModelHistory.from_session(session),
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="user_input_accepted" if first else "legacy_migration",
        turn_terminal=False,
    )
    interrupted = restore_rollout(Session.from_events(session.events[:-1]))
    assert interrupted.runtime_blocked is not first
    assert [m.content for m in interrupted.history.items] == (["start"] if first else [])


def test_only_suffix_is_serialized_and_a_mutated_private_source_invalidates_reuse(
    tmp_path: Path,
) -> None:
    store = JsonlSessionStore(tmp_path)
    session = _new(store)
    history = SessionModelHistory.from_session(session)
    history.append(
        [
            Message(role="assistant", content=str(i), meta={"nested": {"number": 1}})
            for i in range(100)
        ]
    )
    recorder = SessionRolloutRecorder(store, session)
    _commit(recorder, history)
    history.append([Message(role="assistant", content="answer")])
    with (
        patch.object(rollout, "serialize_message", wraps=rollout.serialize_message) as serialized,
        patch.object(
            rollout, "deserialize_message", wraps=rollout.deserialize_message
        ) as deserialized,
    ):
        _commit(recorder, history)
    assert serialized.call_count == deserialized.call_count == 1
    assert serialized.call_args.args[0].content == "answer"
    assert session.events[-1].payload["relation"] == "append"
    assert restore_rollout(store.load(session.session_id)).history.items == history.items
    history.items[0].meta["nested"]["number"] = True
    _commit(recorder, history)
    assert session.events[-1].payload["relation"] == "splice"
    assert session.events[-1].payload["edits"] == [[0, 1, 1]]
    assert len(session.events[-1].payload["item_event_uuids"]) == 1
    restored = restore_rollout(store.load(session.session_id))
    assert restored.history.items[0].meta["nested"]["number"] is True


def test_active_delta_encodes_only_new_identities_after_restart(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path)
    session = _new(store)
    encoder = RolloutEncoder()
    ids = [f"old-{i}" for i in range(1000)]
    encoder.seed("before", tuple(ids))
    event = Event(
        "rollout_commit",
        "next",
        session.created_at,
        {
            "active_event_uuids": [*ids, "new"],
            "base_commit_id": "before",
        },
    )
    encoded = encoder.encode(event)[-1]
    delta = encoded.payload["active_event_delta"]
    assert delta["prefix"] == len(ids)
    assert delta["suffix"] == ["new"]


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("valid", [True, False])
def test_unmigrated_checkpoint_is_verified_before_materializing_once(
    tmp_path: Path, version: int, valid: bool
) -> None:
    from agent.context.checkpoints import checkpoint_prefix_digest

    store = JsonlSessionStore(tmp_path)
    session = _new(store)
    sid, stamp = session.session_id, session.created_at
    checkpoint = Event(
        "compaction",
        "summary",
        stamp,
        {
            "summary": "important facts",
            "checkpoint_version": version,
            "summary_source_from_uuid": "old",
            "summary_message_uuid": "marker",
            "scope": "model",
            "model_prefix_sha256": checkpoint_prefix_digest(["old", "answer"]),
            "covered_through_uuid": "answer" if valid else "missing",
            "retained_from_uuid": "latest",
        },
    )
    store.append_events(
        sid,
        [
            Event("user_message", "old", stamp, {"content": "old question"}),
            Event("assistant_message", "answer", stamp, {"content": "old answer"}),
            Event("user_message", "latest", stamp, {"content": "still needed"}),
            checkpoint,
        ],
    )
    path = store.base_dir / f"{sid}.jsonl"
    before = path.read_bytes()
    session = store.load(sid)
    restored = restore_rollout(session)
    assert path.read_bytes() == before
    if not valid:
        assert restored.runtime_blocked
        assert restored.reason == "unverified_legacy_checkpoint"
        assert not restored.migration_required
        assert not restored.history.items
        return
    assert restored.migration_required
    summary, tail = restored.history.items
    assert summary.meta["compaction_id"] == checkpoint.uuid
    assert "important facts" in summary.content
    assert tail.uuid == "latest"
    SessionRolloutRecorder(store, session).commit_legacy_migration(
        history=restored.history,
        model_context=restored.model_context,
        cache_epoch=restored.cache_epoch,
    )
    assert path.read_bytes().startswith(before)
    reloaded = store.load(sid)
    second = restore_rollout(reloaded)
    assert not second.migration_required
    assert not second.runtime_blocked
    assert second.history.items == restored.history.items
    assert reloaded.model_summary(second.history.items).status == "materialized"


def test_discard_preserves_the_previous_commit_and_drops_stale_diagnostics(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path)
    session = _new(store)
    history = SessionModelHistory.from_session(session)
    recorder = SessionRolloutRecorder(store, session)
    _commit(recorder, history)
    before = recorder.commit_id
    recorder.stage_request(
        history=(Message("assistant", "not accepted"),),
        model_context=SessionModelContext().snapshot,
        cache_epoch=SessionCacheEpoch().prepare(
            persona_id=None, system_prompt="test", tools=None, settings={}, model_route="{}"
        ),
        history_generation=0,
        run_id="attempt",
    )
    recorder.note_final_wire(None, {"request": "discarded"})
    recorder.discard_request()
    assert recorder.commit_id == before
    history.append([Message("assistant", "kept")])
    _commit(recorder, history)
    reloaded = restore_rollout(store.load(session.session_id))
    assert reloaded.commit is not None
    assert reloaded.commit.cache_diagnostics is None
    assert [m.content for m in reloaded.history.items] == ["kept"]


def test_old_checkpoint_cannot_cover_input_adopted_after_it(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path)
    session = _new(store)
    stamp = session.created_at
    store.append_events(
        session.session_id,
        [
            Event("user_message", "old", stamp, {"content": "original task"}),
            Event("user_input_received", "revision", stamp, {"content": "correction"}),
            Event(
                "compaction",
                "cut",
                stamp,
                {
                    "summary": "before the correction",
                    "covered_through_uuid": "revision",
                },
            ),
            Event("input_applied", "apply", stamp, {"message_ids": ["revision"]}, {"run_id": "r"}),
        ],
    )
    loaded = store.load(session.session_id)
    assert loaded.business_llm_messages[-1].uuid == "revision"
    restored = restore_rollout(loaded)
    assert restored.runtime_blocked
    assert restored.reason == "unverified_legacy_checkpoint"
    assert not restored.migration_required


def test_accepted_summary_item_and_its_checkpoint_share_one_binding(tmp_path: Path) -> None:
    from agent.context.checkpoints import summary_message

    store = JsonlSessionStore(tmp_path)
    session = _new(store)
    recorder = SessionRolloutRecorder(store, session)
    history = SessionModelHistory.from_session(session)
    _commit(recorder, history)
    base = recorder.commit_id
    epoch = SessionCacheEpoch()
    history.append([summary_message("facts", "item", "checkpoint")])
    context = SessionModelContext()
    recorder.stage_request(
        history=tuple(history.items),
        model_context=context.snapshot,
        cache_epoch=epoch.prepare(
            persona_id=None, system_prompt="test", tools=None, settings={}, model_route="{}"
        ),
        history_generation=0,
        run_id="attempt",
        compaction_id="checkpoint",
    )
    recorder.commit(
        history=history,
        model_context=context,
        cache_epoch=epoch,
        boundary="provider_input_accepted",
        turn_terminal=False,
        context_events=[
            Event("compaction", "checkpoint", session.created_at, {"summary": "facts"})
        ],
    )
    loaded = store.load(session.session_id)
    item = next(e for e in loaded.events if e.type == "model_transcript_item")
    prepared = next(e for e in loaded.events if e.type == "rollout_request_prepared")
    assert prepared.payload["epoch_manifest"]["compaction_id"] == "checkpoint"
    assert loaded.events[-1].payload["item_event_uuids"] == [item.uuid]
    assert item.payload["source_event_uuids"] == ["checkpoint"]
    assert restore_rollout(loaded).history.items == history.items
    checkpoint = next(e for e in loaded.events if e.type == "compaction")
    checkpoint.payload["summary"] = "replaced"
    changed = restore_rollout(loaded)
    assert changed.runtime_blocked and changed.commit is not None
    assert changed.commit.commit_id == base


@pytest.mark.parametrize("failure", ["after_sync", "uncertain_sync", "different", "missing"])
def test_lost_write_reply_only_publishes_a_confirmed_identical_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from agent.sessions.errors import SessionPersistError

    store = JsonlSessionStore(tmp_path)
    session = _new(store)
    recorder = SessionRolloutRecorder(store, session)
    history = SessionModelHistory.from_session(session)
    _commit(recorder, history)
    before = recorder.commit_id
    history.append([Message("assistant", "completed")])
    durable_append = store.append_events
    appends: list[str] = []

    def fail_after_write(sid: str, rows: list[Event]) -> None:
        appends.append(rows[-1].uuid)
        if failure == "different":
            last = rows[-1]
            rows = [
                *rows[:-1],
                replace(last, payload={**last.payload, "provider_request_count": 99}),
            ]
        durable_append(sid, rows[:-1] if failure == "missing" else rows)
        raise SessionPersistError("lost write reply")

    monkeypatch.setattr(store, "append_events", fail_after_write)
    if failure == "uncertain_sync":
        monkeypatch.setattr(store, "has_unconfirmed_write", lambda _: True)
    if failure == "after_sync":
        _commit(recorder, history)
        assert recorder.commit_id == appends[0]
        restored = restore_rollout(store.load(session.session_id))
        assert restored.commit is not None and restored.commit.commit_id == appends[0]
        assert restored.history.items == history.items
    else:
        with pytest.raises(SessionPersistError, match="lost write reply"):
            _commit(recorder, history)
        assert recorder.commit_id == before
        assert all(event.uuid not in appends for event in session.events)
    assert len(appends) == 1
