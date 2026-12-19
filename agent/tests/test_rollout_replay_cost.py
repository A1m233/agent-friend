from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from agent.messages import Message
from agent.sessions import (
    CacheEnvelopeState,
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
from agent.sessions.rollout_encoding import RolloutDecoder, RolloutEncoder
from agent.sessions.rollout_items import RolloutItems


@pytest.mark.parametrize("case", ["fresh", "matching", "changed", "business"])
def test_commit_only_compares_reusable_staged_history(tmp_path: Path, case: str) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(title="rollout", persona="default", model="test")
    store.create(session)
    history = SessionModelHistory.from_session(session)
    message = Message(role="assistant", content="答复")
    history.items.append(message)
    recorder = SessionRolloutRecorder(store=store, session=session)
    context = SessionModelContext()
    epoch = SessionCacheEpoch()
    if case != "fresh":
        recorder.stage_request(
            history=tuple(history.items),
            model_context=context.snapshot,
            cache_epoch=epoch.prepare(
                persona_id=None, system_prompt="", tools=None, settings={}, model_route="{}"
            ),
            history_generation=history.generation,
            run_id="run",
        )
    business = []
    if case == "changed":
        history.items[0] = replace(message, content="修正后的答复")
    if case == "business":
        business.append(
            Event(
                type="assistant_message",
                uuid=message.uuid,
                ts=message.timestamp,
                payload={"content": message.content},
            )
        )
        history.active_event_uuids += (message.uuid,)

    with (
        patch.object(rollout, "serialize_message", wraps=rollout.serialize_message) as serialized,
        patch.object(rollout, "_digest", wraps=rollout._digest) as digested,
    ):
        recorder.commit(
            history=history,
            model_context=context,
            cache_epoch=epoch,
            boundary="assistant_completed",
            turn_terminal=True,
            business_events=business,
        )
    # A matching staged request already has verified bytes. A changed candidate
    # or a new business source must be bound once, with no second full digest.
    assert serialized.call_count == (0 if case == "matching" else len(history.items))
    assert all(call.args[0] != "model-transcript" for call in digested.call_args_list)

    loaded = store.load(session.session_id)
    commit = loaded.events[-1].payload
    expected = rollout._canonical([item.to_dict() for item in history.items]).encode()
    expected_hash = sha256(b"agent-friend:model-transcript:v1\0" + expected).hexdigest()
    assert commit["transcript_sha256"] == expected_hash
    if case != "fresh":
        staged = next(e.payload for e in loaded.events if e.type == "rollout_request_prepared")
        assert (staged["item_event_uuids"] == commit["item_event_uuids"]) == (case == "matching")
    restored = restore_rollout(loaded)
    assert restored.exact_continuation_candidate
    assert restored.history.items == history.items


def _put(items: RolloutItems, key: str, content: str) -> bytes:
    message = Message(role="assistant", content=content)
    raw = message.to_dict()
    canonical = rollout._canonical(raw).encode()
    items.put(key, canonical, raw, message)
    return canonical


def test_replay_appends_without_seeking_until_an_evicted_item_is_read() -> None:
    with RolloutItems() as items, patch.object(items, "_file", wraps=items._file) as spool:
        first = _put(items, "first", "旧")
        second = _put(items, "second", "保留")
        for i in range(256):
            _put(items, str(i), "填充")
        assert items.get("255")[2].content == "填充"
        spool.seek.assert_not_called()
        spool.tell.assert_not_called()

        assert items.get("first")[1] == first
        new = _put(items, "first", "替换旧条目，必须追加")
        for i in range(256):
            _put(items, str(i), "新填充")
        assert spool.seek.call_count == 2
        assert items.get("second")[1] == second
        assert items.get("first")[1] == new
        spool.truncate(0)
        with pytest.raises(OSError, match="index truncated"):
            items.get("first")


def _epoch() -> SessionCacheEpoch:
    return SessionCacheEpoch(
        envelope=CacheEnvelopeState(None, "雪" * 4096, "[]", "{}", "{}"),
    )


def _commit(session: Session, index: int, manifest: dict[str, Any]) -> Event:
    return Event(
        type="rollout_commit",
        uuid=f"commit-{index}",
        ts=session.created_at,
        payload={
            "schema_version": 1,
            "commit_id": str(index),
            "base_commit_id": str(index - 1) if index else None,
            "relation": "append",
            "item_event_uuids": [],
            "item_count": 0,
            "transcript_sha256": sha256(b"agent-friend:model-transcript:v1\0[]").hexdigest(),
            "active_event_uuids": [session.session_id],
            "epoch_manifest": manifest,
            "model_context": {},
            "turn_terminal": True,
        },
    )


@pytest.mark.parametrize("count", [10, 1000])
def test_epoch_digest_reused_only_for_adjacent_identical_manifests(count: int) -> None:
    session = Session.new(title="epoch", persona="default", model="test")
    epoch = _epoch()
    first = rollout.serialize_epoch(epoch, history_generation=0, compaction_id=None)
    changed = rollout.serialize_epoch(epoch, history_generation=0, compaction_id="cut")

    def records() -> Iterator[Event]:
        encoder, decoder = RolloutEncoder(), RolloutDecoder()
        yield decoder.decode(_commit(session, 0, first))  # legacy inline envelope
        for i in range(1, count + 2):
            event = _commit(session, i, changed if i == count else first)
            for record in encoder.encode(event):
                yield decoder.decode(record)

    with patch.object(rollout, "_digest", wraps=rollout._digest) as digested:
        for replay in (1, 2):
            restored = restore_rollout(session, events=records())
            assert restored.exact_continuation_candidate
            assert restored.cache_epoch == epoch
            assert digested.call_count == 3 * replay


@pytest.mark.parametrize(
    ("field", "change"),
    [
        ("fingerprint", "tampered"),
        ("system_prompt", "changed"),
        ("version", True),
        ("generation", 0.0),
        ("extra", {"nested": 1}),
    ],
)
def test_epoch_replay_rechecks_mutated_manifest_alias(field: str, change: object) -> None:
    session = Session.new(title="epoch", persona="default", model="test")
    epoch = _epoch()
    manifest = rollout.serialize_epoch(epoch, history_generation=0, compaction_id=None)

    def records() -> Iterator[Event]:
        yield _commit(session, 0, manifest)
        target = manifest["envelope"] if field == "system_prompt" else manifest
        target[field] = change
        yield _commit(session, 1, manifest)

    restored = restore_rollout(session, events=records())
    assert restored.disposition == "corrupt_committed_history"
    assert restored.commit is not None
    assert restored.commit.commit_id == "0"
    assert restored.commit.cache_epoch == epoch
