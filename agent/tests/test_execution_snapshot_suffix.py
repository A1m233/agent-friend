"""Terminal writes must not recapture the entire business journal on each turn."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from agent.sessions import (
    Event,
    Session,
    SessionCacheEpoch,
    SessionModelContext,
    SessionModelHistory,
)
from agent.sessions.execution_cache.codec import decode_state, encode_state
from agent.sessions.rollout import SessionRolloutRecorder, restore_rollout
from agent.sessions.steering import received_input_event
from agent.sessions.store import JsonlSessionStore

from .legacy_execution import create_legacy_snapshot, try_legacy_snapshot
from .test_session_request_history import _measure


def _base(
    path: Path, size: int = 1000
) -> tuple[JsonlSessionStore, SessionRolloutRecorder, SessionModelHistory]:
    store = JsonlSessionStore(path)
    session = Session.new("synthetic", "default", "deepseek/deepseek-chat")
    for index in range(size):
        session.append(Event("run_started", f"run-{index}", session.created_at, {}))
    session.append(Event("user_message", "base", session.created_at, {"content": "a" * 8192}))
    store.create(session)
    session.use_committed_history()
    recorder = SessionRolloutRecorder(store=store, session=session)
    history = SessionModelHistory.from_session(session)
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
    )
    return store, recorder, history


def _legacy_base(
    path: Path, size: int = 1000
) -> tuple[JsonlSessionStore, SessionRolloutRecorder, SessionModelHistory]:
    store, recorder, history = _base(path, size)
    assert create_legacy_snapshot(store, recorder.session, recorder.latest_commit)
    return store, recorder, history


def _extend(
    store: JsonlSessionStore, recorder: SessionRolloutRecorder, history: SessionModelHistory
) -> None:
    session = recorder.session
    event = Event(
        "user_message", f"next-{len(history.items)}", session.created_at, {"content": "b"}
    )
    store.append_event(session.session_id, event)
    session.append(event)
    history.reconcile(session)
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
    )


@pytest.mark.parametrize("size", [0, 1_000, 100_000])
def test_terminal_maintenance_skips_verified_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    store, recorder, history = _legacy_base(tmp_path, size)
    session = recorder.session
    sid = session.session_id
    counts = _measure(monkeypatch)
    _extend(store, recorder, history)
    assert counts["copied"] == 0 and counts["visits"] <= 40
    counts["visits"] = 0
    copied = 0
    encode = Event.to_json_object

    def count(event: Event) -> dict[str, Any]:
        nonlocal copied
        copied += 1
        return encode(event)

    monkeypatch.setattr(Event, "to_json_object", count)
    assert create_legacy_snapshot(store, session, recorder.latest_commit)
    observed = store.execution_cache_observation(sid)
    assert copied == 0
    assert counts["copied"] == 0 and counts["visits"] <= 16
    assert observed.suffix_bytes > 0
    assert observed.snapshot_bytes < 1_024
    # A fresh process checks both boundaries and replays only changed records.
    cold = JsonlSessionStore(tmp_path)
    loaded = try_legacy_snapshot(cold, sid)
    assert loaded is not None and loaded.restored_rollout is not None
    assert loaded.restored_rollout.commit == recorder.latest_commit
    verification = cold.execution_cache_observation(sid)
    assert verification.status == "hit"
    assert verification.source_bytes == 2 * 8192 + observed.suffix_bytes
    assert verification.source_bytes < (tmp_path / f"{sid}.jsonl").stat().st_size
    assert verification.suffix_bytes == observed.suffix_bytes


@pytest.mark.parametrize("receipt", [False, True])
def test_verified_suffix_matches_replay_including_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, receipt: bool
) -> None:
    store, recorder, history = _legacy_base(tmp_path)
    session = recorder.session
    sid = session.session_id
    path = store._execution_cache.path(sid)
    prefix = path.read_bytes()
    for _ in range(3):
        _extend(store, recorder, history)
        assert create_legacy_snapshot(store, session, recorder.latest_commit)
        assert path.read_bytes() == prefix
    cold = JsonlSessionStore(tmp_path)
    if receipt:
        lease = cold.acquire_writer_lease(sid)
        try:
            cold.append_event(
                sid,
                received_input_event(
                    "pending", "new", {"content": "continue"}, request_fingerprint="uid", source={}
                ),
            )
        finally:
            lease.release()

    expected = store.load(sid)

    def no_replay(*args: object, **kwargs: object) -> None:
        raise AssertionError("valid snapshot prefix should skip replay")

    monkeypatch.setattr(cold, "iter_events", no_replay)
    loaded = try_legacy_snapshot(cold, sid)
    assert loaded is not None and loaded.restored_rollout == restore_rollout(expected)
    assert loaded.active_events == expected.active_events
    assert loaded.execution_snapshot_digest and loaded.execution_snapshot_digest.startswith(
        "edges-v1:"
    )
    assert loaded.loaded_source_version is not None
    assert cold._source_digests.digest(sid, loaded.loaded_source_version) is None
    assert cold.revalidate_execution_snapshot(loaded)
    assert cold.execution_cache_observation(sid).lease_source_bytes == 8192
    assert cold.execution_cache_observation(sid).suffix_bytes > 0
    # A verified cold load and the lease recheck preserve the same base.
    marker = Event("run_started", "further", session.created_at, {})
    cold.append_event(sid, marker)
    loaded.append(marker)
    assert create_legacy_snapshot(cold, loaded, recorder.latest_commit)
    assert path.read_bytes() == prefix
    assert path.with_suffix(".tail").exists()
    cold.delete(sid)
    assert not path.with_suffix(".tail").exists()


@pytest.mark.parametrize("damaged", ["prefix", "suffix", "proof", "stale", "missing"])
def test_incomplete_or_corrupt_suffix_proof_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damaged: str
) -> None:
    store, recorder, history = _legacy_base(tmp_path)
    session = recorder.session
    sid = session.session_id
    _extend(store, recorder, history)
    marker = Event("run_started", "tail-event", session.created_at, {})
    store.append_event(sid, marker)
    session.append(marker)
    assert create_legacy_snapshot(store, session, recorder.latest_commit)
    path = tmp_path / f"{sid}.jsonl"
    proof = store._execution_cache.path(sid).with_suffix(".tail")
    assert proof.is_file()
    cold = JsonlSessionStore(tmp_path)
    if damaged in ("prefix", "suffix"):
        version = store._source_version(path)
        raw = path.read_bytes()
        token = b"run-0" if damaged == "prefix" else b"tail-event"
        tampered = raw.replace(token, b"!" * len(token), 1)
        assert tampered != raw
        path.write_bytes(tampered)
        monkeypatch.setattr(cold, "_source_version", lambda _: version)
        monkeypatch.setattr(cold, "_handle_version", lambda *_: version)
    elif damaged == "proof":
        proof.write_bytes(proof.read_bytes()[:-1])
    elif damaged == "missing":
        proof.unlink()
    else:
        store.append_event(sid, Event("run_started", "late", session.created_at, {}))
    expected = store.load(sid)
    assert try_legacy_snapshot(cold, sid) is None
    loaded = cold.load_execution(sid)
    assert loaded.active_events == expected.active_events
    assert loaded.restored_rollout == restore_rollout(expected)
    # Even an invalid legacy proof must remain until migration is verified.
    assert proof.exists() == (damaged != "missing")


def test_cumulative_growth_merges_base_without_unbounded_suffix(tmp_path: Path) -> None:
    store, recorder, _ = _legacy_base(tmp_path, 0)
    session = recorder.session
    sid = session.session_id
    path = store._execution_cache.path(sid)
    prefix = path.read_bytes()
    # Two append batches are each smaller than the threshold. Together they cross it.
    for index in range(2):
        event = Event(
            "run_started", str(index), session.created_at, {"data": "a" * (len(prefix) // 3)}
        )
        store.append_event(sid, event)
        session.append(event)
        assert create_legacy_snapshot(store, session, recorder.latest_commit)
        assert path.with_suffix(".tail").exists() == (index == 0)
    assert path.read_bytes() != prefix
    assert store.execution_cache_observation(sid).suffix_bytes == 0
    reopened = try_legacy_snapshot(JsonlSessionStore(tmp_path), sid)
    assert reopened is not None and reopened.active_events == session.active_events


@pytest.mark.parametrize("version", [1, 2])
def test_snapshot_preserves_rollout_version_and_usage_reset(tmp_path: Path, version: int) -> None:
    _, recorder, _ = _legacy_base(tmp_path, 0)
    session = recorder.session
    assert recorder.latest_commit is not None
    commit = replace(
        recorder.latest_commit,
        schema_version=version,
        usage_reset_through_event_uuid="no-longer-active" if version == 2 else None,
    )
    encoded = encode_state(session, commit)
    loaded = decode_state(encoded, session.session_id)
    assert loaded.restored_rollout is not None
    assert loaded.restored_rollout.commit == commit
    encoded["commit"]["usage_reset_through_event_uuid"] = 42
    with pytest.raises(ValueError, match="usage reset"):
        decode_state(encoded, session.session_id)
    encoded["commit"]["schema_version"] = 3 - version
    with pytest.raises(ValueError, match="rollout version"):
        decode_state(encoded, session.session_id)


def test_verified_bytes_still_require_valid_suffix_semantics(tmp_path: Path) -> None:
    store, recorder, _ = _legacy_base(tmp_path, 0)
    session = recorder.session
    sid = session.session_id
    # A complete, durably appended row can still be incompatible. A proof
    # that the bytes have not changed cannot stand in for the replay check.
    store.append_event(
        sid, Event("rollout_segment", "future", session.created_at, {"schema_version": 99})
    )
    assert create_legacy_snapshot(store, session, recorder.latest_commit)
    assert store.execution_cache_observation(sid).suffix_bytes > 0
    cold = JsonlSessionStore(tmp_path)
    assert try_legacy_snapshot(cold, sid) is None
    loaded = cold.load_execution(sid)
    assert loaded.restored_rollout is not None
    expected = restore_rollout(store.load(sid))
    assert loaded.restored_rollout.commit == expected.commit
    assert loaded.restored_rollout.reason == expected.reason == "incompatible_rollout_schema"
    assert loaded.restored_rollout.runtime_blocked
    assert not loaded.restored_rollout.exact_continuation_candidate


def test_abandoned_context_never_appears_in_cached_projection(tmp_path: Path) -> None:
    store, recorder, history = _legacy_base(tmp_path)
    session = recorder.session
    sid = session.session_id
    store.append_event(
        sid,
        Event(
            "compaction",
            "torn",
            session.created_at,
            {"summary": "abandoned"},
            {"rollout_commit_id": "missing", "rollout_parent_commit_id": recorder.commit_id},
        ),
    )
    _extend(store, recorder, history)
    assert create_legacy_snapshot(store, session, recorder.latest_commit)
    cold = JsonlSessionStore(tmp_path)
    loaded = try_legacy_snapshot(cold, sid)
    assert loaded is not None and loaded.execution_snapshot_digest is not None
    assert loaded.latest_compaction() is None
    assert loaded.active_events == store.load(sid).active_events
