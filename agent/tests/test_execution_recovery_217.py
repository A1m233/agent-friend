"""Restart at a business boundary without claiming a model commit or a byte proof."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from agent.messages import Message
from agent.sessions import (
    Event,
    JsonlSessionStore,
    SessionRolloutRecorder,
    edit_journal,
    restore_rollout,
    rollout_items,
)
from agent.sessions.errors import SessionCorruptError
from agent.sessions.execution_cache import _encode
from agent.sessions.rollout import RolloutRestoreResult
from agent.sessions.steering import received_input_event

from .legacy_execution import create_legacy_snapshot, try_legacy_snapshot
from .test_execution_snapshot_suffix import _base, _extend, _legacy_base
from .test_session_write_compatibility import _commit, _open, _seed


def _no_replay(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("verified base must not hash or replay the whole journal")


def _assert_changed(actual: RolloutRestoreResult | None, full: RolloutRestoreResult) -> None:
    assert actual is not None and actual.commit is not None
    assert actual.cache_epoch.epoch_id != actual.commit.cache_epoch.epoch_id
    assert actual.cache_epoch.epoch_id != full.cache_epoch.epoch_id
    # An interrupted recovery must open a fresh epoch on *each* attempt.
    assert (
        replace(actual, cache_epoch=replace(actual.cache_epoch, epoch_id=full.cache_epoch.epoch_id))
        == full
    )


@pytest.mark.parametrize("base", ["terminal", "tail", "missing"])
@pytest.mark.parametrize("receipt", ["none", "durable", "pending"])
def test_four_late_facts_across_restarts_and_next_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str, receipt: str
) -> None:
    store, recorder, history = _legacy_base(tmp_path)
    session = recorder.session
    sid = session.session_id
    snapshot = store._execution_cache.path(sid)
    if base == "tail":
        _extend(store, recorder, history)
        assert create_legacy_snapshot(store, session, recorder.latest_commit)
        assert snapshot.with_suffix(".tail").exists()
    elif base == "missing":
        snapshot.unlink()
        store._checkpoints.delete(sid)
    old = snapshot.read_bytes() if snapshot.is_file() else None
    tail = snapshot.with_suffix(".tail")
    old_tail = tail.read_bytes() if tail.is_file() else None
    events = []
    for n in range(2):
        events.extend(
            [
                Event(
                    "system_trigger",
                    f"trigger-{n}",
                    session.created_at,
                    {"source_kind": "todo_reminder", "system_prompt_addendum": "等" * 768},
                ),
                Event(
                    "assistant_message",
                    f"answer-{n}",
                    session.created_at,
                    {"content": f"{n}" * 768},
                ),
            ]
        )
    store.append_events(sid, events)
    if base == "missing":
        # The first full replay must be reusable even without another model turn.
        first = JsonlSessionStore(tmp_path).load_execution(sid)
        _assert_changed(first.restored_rollout, restore_rollout(store.load(sid)))
        assert not snapshot.exists()
    cold = JsonlSessionStore(tmp_path)
    if receipt != "none":
        writer = cold if receipt == "pending" else store
        lease = writer.acquire_writer_lease(sid)
        try:
            writer.append_event(
                sid,
                received_input_event(
                    "pending", "new", {"content": "continue"}, request_fingerprint="uid", source={}
                ),
            )
        finally:
            lease.release()
    expected = store.load(sid)
    expected_state = restore_rollout(expected)
    assert expected_state.reason == "business_history_changed"
    for reader in (cold, JsonlSessionStore(tmp_path)):
        monkeypatch.setattr(reader, "iter_events", _no_replay)
        monkeypatch.setattr(reader, "_hash_source", _no_replay)
        if base != "missing":
            legacy = try_legacy_snapshot(reader, sid)
            assert legacy is not None and legacy.active_events == expected.active_events
            _assert_changed(legacy.restored_rollout, expected_state)
            proof = reader.execution_cache_observation(sid)
            assert proof.status == "hit" and proof.snapshot_bytes > 0
            assert proof.source_bytes <= 16384 + proof.suffix_bytes
        loaded = reader.load_execution(sid)
        result = loaded.restored_rollout
        _assert_changed(result, expected_state)
        assert result is not None
        assert not result.exact_continuation_candidate and not result.runtime_blocked
        assert loaded.active_events == expected.active_events
        observed = reader.execution_cache_observation(sid)
        assert observed.status == "hit"
        if base == "terminal":
            assert observed.suffix_rows == 4 + (receipt != "none")
        assert observed.snapshot_bytes == 0
        path = reader._path(sid)
        marker = reader._checkpoints.read(sid, reader._source_version(path))
        assert marker is not None
        start, end = marker.start, marker.end
        with path.open("rb") as source:
            header = len(source.readline())
        assert observed.suffix_bytes == path.stat().st_size - end
        # No parent commit. Never scan the unrelated business prefix.
        assert observed.source_bytes == 16384 + header + 1 + end - start + observed.suffix_bytes
        assert reader.revalidate_execution_snapshot(loaded)
        assert reader.execution_cache_observation(sid).lease_source_bytes == 8192
    if receipt == "none":
        restored = loaded.restored_rollout
        assert restored is not None
        resumed = SessionRolloutRecorder(reader, loaded, restored=restored.commit)
        _extend(reader, resumed, restored.history)
        again = JsonlSessionStore(tmp_path)
        monkeypatch.setattr(again, "iter_events", _no_replay)
        next_turn = again.load_execution(sid)
        assert next_turn.restored_rollout == restore_rollout(store.load(sid))
        assert next_turn.restored_rollout is not None
        assert next_turn.restored_rollout.exact_continuation_candidate
    assert (snapshot.read_bytes() if snapshot.is_file() else None) == old
    assert (tail.read_bytes() if tail.is_file() else None) == old_tail


@pytest.mark.parametrize("damage", ["append", "replace", "truncate"])
def test_source_changes_during_version_read_cannot_publish_candidate(
    tmp_path: Path, damage: str
) -> None:
    store, recorder, _ = _legacy_base(tmp_path)
    sid = recorder.session.session_id
    path = tmp_path / f"{sid}.jsonl"
    cold = JsonlSessionStore(tmp_path)
    version = cold._source_version(path)

    @contextmanager
    def race(end: int) -> Iterator[Any]:
        with cold._snapshot_revision(path, None, end) as pinned:
            yield pinned
        if damage == "append":
            store.append_event(
                sid, Event("user_message", "late", recorder.session.created_at, {"content": "more"})
            )
        elif damage == "replace":
            other = path.with_suffix(".new")
            other.write_bytes(path.read_bytes())
            other.replace(path)
        else:
            with path.open("r+b") as handle:
                handle.truncate(end - 1)

    assert (
        cold._execution_cache.try_load(
            sid,
            source_version=version,
            read_source=_no_replay,
            read_revision=race,
            is_current=lambda: cold._source_version(path) == version,
        )
        is None
    )
    assert cold.execution_cache_observation(sid).status == "source_changed"
    assert cold._source_digests.snapshot_prefix(sid, version) is None


def test_hidden_middle_edit_is_outside_revision_but_fails_authoritative_recovery(
    tmp_path: Path,
) -> None:
    _, recorder, _ = _base(tmp_path)
    sid = recorder.session.session_id
    path = tmp_path / f"{sid}.jsonl"
    original = path.read_bytes()
    cold = JsonlSessionStore(tmp_path)
    loaded = cold.load_execution(sid)
    version = loaded.loaded_source_version
    assert version is not None
    marker = Event("turn_rewrite", "pending", recorder.session.created_at, {})
    with path.open("r+b") as source:
        digest = cold._source_digests.digest(sid, version)
        assert digest is None
        intent = edit_journal.publish(
            path,
            source,
            session_id=sid,
            operation=marker.uuid,
            size=len(original),
            verified_digest=digest,
            chunks=[marker.to_jsonl().encode() + b"\n"],
        )
        with intent.open("rb") as log:
            assert json.loads(log.readline())["prefix"] == sha256(original).hexdigest()
        modified = original.replace(b"run-500", b"run-XYZ", 1)
        assert modified != original and modified[:4096] == original[:4096]
        assert modified[-4096:] == original[-4096:]
        source.seek(0)
        source.write(modified)
        source.flush()
        # Simulate the metadata-equivalent edit in isolation, without
        # overriding the actual pending edit check during replay.
        from agent.sessions.execution_cache.revision import revision

        assert revision(source, version, version[2]).token == loaded.execution_snapshot_digest
    with pytest.raises(SessionCorruptError, match="不匹配"):
        edit_journal.recover_if_needed(path, timeout=1)
    assert intent.exists() and path.read_bytes() == modified


@pytest.mark.parametrize("legacy", [2, 3])
def test_unanchored_snapshot_requires_full_byte_proof(tmp_path: Path, legacy: int) -> None:
    store, recorder, _ = _legacy_base(tmp_path, 0)
    sid = recorder.session.session_id
    path = store._execution_cache.path(sid)
    data = json.loads(path.read_bytes())["body"]
    data["semantics"] = legacy
    del data["source_anchor"]
    path.write_bytes(_encode({"body": data, "sha256": sha256(_encode(data)).hexdigest()}))
    cold = JsonlSessionStore(tmp_path)
    previous = path.read_bytes()
    session = try_legacy_snapshot(cold, sid)
    assert session is not None
    original = (tmp_path / f"{sid}.jsonl").read_bytes()
    assert session.loaded_source_version is not None
    assert (
        cold._source_digests.digest(sid, session.loaded_source_version)
        == sha256(original).hexdigest()
    )
    assert cold.execution_cache_observation(sid).source_bytes == len(original) + 8192
    assert cold.revalidate_execution_snapshot(session)
    assert cold.execution_cache_observation(sid).lease_source_bytes == 8192
    fresh = JsonlSessionStore(tmp_path)
    recovered = try_legacy_snapshot(fresh, sid)
    assert recovered is not None and recovered.restored_rollout == session.restored_rollout
    assert fresh.execution_cache_observation(sid).source_bytes == len(original) + 8192
    assert path.read_bytes() == previous


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("corrupt", [False, True])
def test_spilled_window_materializes_only_the_final_trusted_commit(
    tmp_path: Path, version: int, corrupt: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _seed(tmp_path, version)
    recorder, state = _open(path)
    state.history.items[:] = [Message(role="assistant", content=f"{i}" * 1024) for i in range(20)]
    _commit(recorder, state)
    previous = recorder.latest_commit
    assert previous is not None
    state.history.items[:] = [Message(role="assistant", content="small")]
    _commit(recorder, state)
    session = JsonlSessionStore(path.parent).load(path.stem)
    if corrupt:
        final = next(row for row in reversed(session.events) if row.type == "rollout_commit")
        final.payload["transcript_sha256"] = "f" * 64
    monkeypatch.setattr(rollout_items, "_RECENT_BYTES", 0)
    resolved = []
    original = rollout_items.RolloutItems.resolve

    def resolve(store: rollout_items.RolloutItems, entry: rollout_items.ReplayItem) -> Any:
        resolved.append(entry)
        return original(store, entry)

    monkeypatch.setattr(rollout_items.RolloutItems, "resolve", resolve)
    result = restore_rollout(session)
    assert result.runtime_blocked is corrupt
    assert result.commit == (previous if corrupt else recorder.latest_commit)
    assert result.commit is not None
    assert len(resolved) == len(result.commit.messages)
    assert all(isinstance(item, rollout_items.SpilledItem) for item in resolved)


@pytest.mark.parametrize("batch", [None, [], ["one", "two"]])
def test_snapshot_array_rejects_malformed_batch(batch: object) -> None:
    from agent.sessions.execution_cache.blocks import _read_value

    records = iter([("array", 1), ("batch", batch)])
    with pytest.raises(ValueError, match="batch"):
        _read_value(lambda: next(records))


def test_superseded_windows_are_not_materialized_again_at_restart(tmp_path: Path) -> None:
    from agent.sessions.residency import retained_bytes

    def costs(rounds: int) -> tuple[int, int, int, int]:
        root = tmp_path / str(rounds)
        root.mkdir()
        path = _seed(root)
        recorder, state = _open(path)
        current = state.history.items.copy()
        for n in range(rounds):
            state.history.items[:] = [Message(role="assistant", content=f"{n:04}" * 2048)]
            _commit(recorder, state)
        state.history.items[:] = current
        _commit(recorder, state)
        store = JsonlSessionStore(path.parent)
        store._execution_cache.path(path.stem).unlink(missing_ok=True)
        first = store.load_execution(path.stem)
        fresh = JsonlSessionStore(path.parent)
        restored = fresh.load_execution(path.stem)
        assert restored.restored_rollout == first.restored_rollout
        assert restored.restored_rollout is not None
        assert restored.restored_rollout.history.items == current
        assert fresh.revalidate_execution_snapshot(restored)
        observed = fresh.execution_cache_observation(path.stem)
        assert observed.status == "hit"
        assert observed.lease_source_bytes == 8192 and observed.snapshot_bytes == 0
        assert 8192 < observed.source_bytes < path.stat().st_size
        return (
            path.stat().st_size,
            observed.source_bytes,
            retained_bytes(restored),
            len(restored.events),
        )

    short = costs(10)
    long = costs(100)
    assert long[0] > 5 * short[0]
    assert long[1] <= short[1] + 256
    assert long[2] <= short[2] + 1024
    assert long[3] == short[3]
