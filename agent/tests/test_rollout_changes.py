"""Replay invariants for parent-relative persistence, including interrupted requests."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from itertools import product
from pathlib import Path
from typing import Any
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
from agent.sessions.rollout_changes import Changes, changes_between
from agent.sessions.rollout_encoding import fingerprint
from agent.sessions.rollout_integrity import commit_binding, item_binding


def _commit(recorder: SessionRolloutRecorder, history: SessionModelHistory) -> Event:
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
    )
    return recorder.session.events[-1]


def _stage(recorder: SessionRolloutRecorder, history: SessionModelHistory) -> Event:
    recorder.stage_request(
        history=tuple(history.items),
        model_context=SessionModelContext().snapshot,
        cache_epoch=SessionCacheEpoch().prepare(
            persona_id=None, system_prompt="", tools=None, settings={}, model_route="{}"
        ),
        history_generation=history.generation,
        relation="rewrite",
        run_id="run",
    )
    return recorder.session.events[-1]


def _initial(path: Path) -> tuple[SessionRolloutRecorder, SessionModelHistory]:
    session = Session.new(title="edits", persona="default", model="fake")
    store = JsonlSessionStore(path)
    store.create(session)
    history = SessionModelHistory.from_session(session)
    history.append([Message(role="assistant", content=str(i)) for i in range(8)])
    recorder = SessionRolloutRecorder(store, session)
    _commit(recorder, history)
    return recorder, history


def test_disjoint_local_edits_reuse_surviving_rows_and_reopen(tmp_path: Path) -> None:
    recorder, history = _initial(tmp_path)
    store = recorder.store
    segment = recorder.segment_id
    original = history.items
    # Same text but distinct identity, same identity but changed content,
    # a deletion and an insertion at the end.
    history.items = [
        replace(original[0], uuid="other"),
        original[1],
        replace(original[2], content="corrected"),
        original[3],
        *original[5:],
        replace(original[7], uuid="other-7"),
    ]
    history.last_relation = "rewrite"
    history.generation += 1
    with patch.object(rollout, "serialize_message", wraps=rollout.serialize_message) as serialize:
        prepared = _stage(recorder, history)
        assert serialize.call_count == 3
        terminal = _commit(recorder, history)
        assert serialize.call_count == 3
    assert terminal.payload["prepared_id"] == prepared.uuid
    assert terminal.payload["edits"] == [[0, 1, 1], [2, 1, 1], [4, 1, 0], [8, 0, 1]]
    assert terminal.payload["segment_id"] == segment
    loaded = store.load(recorder.session.session_id)
    items = [e for e in loaded.events if e.uuid in terminal.payload["item_event_uuids"]]
    assert [e.payload["ordinal"] for e in items] == [0, 2, 7]
    restored = restore_rollout(loaded)
    assert restored.exact_continuation_candidate and restored.commit is not None
    assert restored.history.items == history.items
    assert terminal.payload["transcript_sha256"] == rollout._digest(
        "model-transcript", [m.to_dict() for m in history.items]
    )
    recorder = SessionRolloutRecorder(store, loaded, restored.commit)
    restored.history.items.pop()
    truncated = _commit(recorder, restored.history)
    assert truncated.payload["edits"] == [[7, 1, 0]]
    assert not truncated.payload["item_event_uuids"]
    restored.history.append([original[4]])
    assert _commit(recorder, restored.history).payload["relation"] == "append"
    assert restore_rollout(store.load(loaded.session_id)).history.items == restored.history.items


def test_normalized_metadata_does_not_force_rewrites_or_upgrade_redactions(tmp_path: Path) -> None:
    recorder, history = _initial(tmp_path)
    history.items[-1].meta = {"access_token": "do-not-save", "entries": (1, "value")}
    history.last_relation = "rewrite"
    _commit(recorder, history)
    for _ in range(2):
        prepared = _stage(recorder, history)
        terminal = _commit(recorder, history)
        assert terminal.payload["prepared_id"] == prepared.uuid
        assert terminal.payload["item_event_uuids"] == []
        assert not terminal.payload["exact_eligible"]
        loaded = recorder.store.load(recorder.session.session_id)
        restored = restore_rollout(loaded)
        assert restored.reason == "credential_redacted"
        assert restored.history.items[-1].meta == {"entries": [1, "value"]}
        recorder = SessionRolloutRecorder(recorder.store, loaded, restored.commit)
    assert b"do-not-save" not in (tmp_path / f"{loaded.session_id}.jsonl").read_bytes()


@pytest.mark.parametrize("move", ["drop", "restage", "mutate", "rebind"])
def test_stale_or_abandoned_candidate_cannot_publish(tmp_path: Path, move: str) -> None:
    recorder, history = _initial(tmp_path)
    history.items[1] = replace(history.items[1], content="new")
    abandoned = _stage(recorder, history)
    if move == "drop":
        recorder.discard_request()
    elif move == "restage":
        _stage(recorder, history)
    elif move == "mutate":
        history.items[1].meta["extra"] = "updated"
    else:
        item = history.items[1]
        event = Event("assistant_message", item.uuid, item.timestamp, {"content": item.content})
        recorder.store.append_event(recorder.session.session_id, event)
        recorder.session.append(event)
        history.active_event_uuids += (item.uuid,)
    terminal = _commit(recorder, history)
    assert terminal.payload["prepared_id"] != abandoned.uuid
    assert terminal.payload["item_event_uuids"] != abandoned.payload["item_event_uuids"]
    loaded = recorder.store.load(recorder.session.session_id)
    result = restore_rollout(loaded)
    assert result.exact_continuation_candidate
    assert result.history.items == history.items
    if move == "rebind":
        assert result.commit and result.commit.item_sources
        assert result.commit.item_sources[1] == (history.items[1].uuid,)
    terminal = loaded.events[-1]
    terminal.payload["prepared_id"] = abandoned.uuid
    terminal.payload["commit_sha256"] = commit_binding(terminal.payload)
    assert restore_rollout(loaded).runtime_blocked


@pytest.mark.parametrize(
    "damage",
    [
        [],
        [[True, 1, 1]],
        [[-1, 1, 1]],
        [[8, 1, 1]],
        [[1, 1, 10**12]],
        [[1, 0, 0]],
        [[1, 2, 1], [2, 1, 0]],
        [[4, 1, 0], [1, 1, 1]],
        [[1, 1, 0]],
        [[2, 1, 1]],
        "unknown",
        None,
    ],
)
def test_invalid_or_misplaced_edits_keep_last_verified_parent(tmp_path: Path, damage: Any) -> None:
    recorder, history = _initial(tmp_path)
    parent = recorder.commit_id
    history.items[1] = replace(history.items[1], content="new")
    _commit(recorder, history)
    loaded = recorder.store.load(recorder.session.session_id)
    terminal = loaded.events[-1]
    terminal.payload["edits"] = damage
    terminal.payload["commit_sha256"] = commit_binding(terminal.payload)
    result = restore_rollout(loaded)
    assert result.runtime_blocked and result.commit and result.commit.commit_id == parent
    assert result.history.items[1].content == "1"


@pytest.mark.parametrize("damage", ["ordinal", "source", "duplicate", "parent", "candidate"])
def test_recomputed_envelope_cannot_hide_invalid_item_links(tmp_path: Path, damage: str) -> None:
    recorder, history = _initial(tmp_path)
    parent = recorder.commit_id
    history.items[1] = replace(history.items[1], content="changed")
    history.items[5] = replace(history.items[5], content="changed")
    if damage == "candidate":
        _stage(recorder, history)
    _commit(recorder, history)
    loaded = recorder.store.load(recorder.session.session_id)
    terminal = loaded.events[-1]
    refs = terminal.payload["item_event_uuids"]
    rows = [e for e in loaded.events if e.uuid in refs]
    if damage == "ordinal":
        rows[0].payload["ordinal"] = 5
    elif damage == "source":
        rows[0].payload.update(source_kind="business", source_event_uuids=["inactive"])
    elif damage == "duplicate":
        refs[1] = refs[0]
    elif damage == "parent":
        terminal.payload["base_commit_id"] = "foreign"
    else:
        prepared = next(e for e in loaded.events if e.type == "rollout_request_prepared")
        prepared.payload["model_context"] = deepcopy(prepared.payload["model_context"])
        prepared.payload["model_context"]["channel"] = "other"
        del prepared.payload["prepared_sha256"]
        prepared.payload["prepared_sha256"] = fingerprint([prepared.uuid, prepared.payload])
    terminal.payload["item_bindings_sha256"] = fingerprint([item_binding(e) for e in rows])
    terminal.payload["commit_sha256"] = commit_binding(terminal.payload)
    result = restore_rollout(loaded)
    assert result.runtime_blocked and result.commit and result.commit.commit_id == parent


def test_short_histories_round_trip_with_repeated_identities_and_changed_values() -> None:
    # Distinct occurrences can share an ID or content. Exhaust all ordered pairs
    # of short parents and children, including the empty window and reorderings.
    first = Message(role="assistant", content="a", uuid="1")
    cases = (first, replace(first, content="b"), replace(first, uuid="2"))
    windows = [rows for n in range(5) for rows in product(cases, repeat=n)]

    def check(parent: tuple[Message, ...], child: tuple[Message, ...]) -> None:
        changes = changes_between(parent, child, lambda i, j: parent[i] == child[j])
        fresh = tuple(child[i] for i in changes.ordinals())
        decoded = Changes.read(
            {
                **changes.fields(),
                "schema_version": 3,
                "item_event_uuids": [str(i) for i in changes.ordinals()],
                "item_count": len(child),
            },
            len(parent),
        )
        assert decoded == changes
        assert decoded.apply(parent, fresh) == child

    for parent in windows:
        for child in windows:
            check(parent, child)
