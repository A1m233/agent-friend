"""A window locator is disposable and never overrides journal evidence."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from agent.sessions import Event, JsonlSessionStore, restore_rollout
from agent.sessions.errors import HistoryRecoveryError

from .test_218_continuation import _journal
from .test_218_migration import _legacy
from .test_rollout_changes import _initial


@pytest.mark.parametrize(
    "damage", ["missing", "truncated", "owner", "range", "anchor", "source", "unconfirmed"]
)
def test_repair_disposable_positions_from_one_full_read(tmp_path: Path, damage: str) -> None:
    journal = _journal(tmp_path, 3)
    sid = journal.stem
    store = JsonlSessionStore(journal.parent)
    before = journal.read_bytes()
    session = store.load_execution(sid)
    marker = store._checkpoints.path(sid)
    data = json.loads(marker.read_bytes())
    assert marker.stat().st_size < 512
    assert data[:2] == [1, sid]
    assert len(data) == 7 and b"prior text" not in marker.read_bytes()
    if damage == "missing":
        marker.unlink()
    elif damage == "truncated":
        marker.write_bytes(b"[1,")
    elif damage == "unconfirmed":
        store._checkpoints.invalidate(sid)
    else:
        if damage == "owner":
            data[1] = "other"
        elif damage == "range":
            data[3] += 1
        elif damage == "source":
            data[2][2] = float(data[2][2])
        else:
            data[5] = "0" * 64
        marker.write_text(json.dumps(data), encoding="utf-8")

    fresh = JsonlSessionStore(journal.parent)
    assert fresh.read_checkpoint(sid) is None
    with patch.object(fresh, "_iter_journal", wraps=fresh._iter_journal) as scans:
        assert fresh.load_execution(sid).restored_rollout == session.restored_rollout
        assert scans.call_count == 1
    reread = JsonlSessionStore(journal.parent).read_checkpoint(sid)
    assert reread and reread.restored_rollout == session.restored_rollout
    assert before == journal.read_bytes()
    assert not store.legacy_execution_path(sid).exists()


def test_malformed_business_projection_cannot_mask_the_journal(tmp_path: Path) -> None:
    journal = _journal(tmp_path, 3)
    sid = journal.stem
    store = JsonlSessionStore(journal.parent)
    expected = store.load_execution(sid)
    with (
        patch.object(store._business_index, "read_execution", side_effect=KeyError("offset")),
        patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans,
    ):
        actual = store.load_execution(sid)
        assert scans.call_count == 1
    assert actual.restored_rollout == expected.restored_rollout
    assert actual.events == expected.events


def test_legacy_position_conflict_forces_independent_replay(tmp_path: Path) -> None:
    journal, snapshot = _legacy(tmp_path)
    sid = journal.stem
    store = JsonlSessionStore(journal.parent)
    original = journal.read_bytes(), snapshot.read_bytes()
    with (
        patch.object(
            store._business_index,
            "attach_existing",
            side_effect=HistoryRecoveryError("source_conflict"),
        ) as upgrade,
        patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans,
    ):
        session = store.load_execution(sid)
    assert upgrade.call_count == scans.call_count == 1
    assert session.restored_rollout and session.restored_rollout.commit
    assert (journal.read_bytes(), snapshot.read_bytes()) == original


def test_previous_commit_proof_is_rebuilt_without_rescanning_the_gap(tmp_path: Path) -> None:
    recorder, _ = _initial(tmp_path)
    session = recorder.session
    sid = session.session_id
    parent = recorder.latest_commit
    assert parent is not None
    gap = Event("run_started", "control", session.created_at, {"note": "a" * 500_000})
    recorder.store.append_event(sid, gap)
    session.append(gap)
    commit = recorder.commit_recovery_checkpoint(parent)
    store = JsonlSessionStore(tmp_path)
    marker = store._checkpoints.path(sid)
    before = json.loads(marker.read_bytes())
    assert before[-1][1] == parent.commit_id
    for attempt in range(2):
        cold = JsonlSessionStore(tmp_path)
        current = cold.read_checkpoint(sid)
        assert current and current.restored_rollout and current.restored_rollout.commit == commit
        assert cold.execution_cache_observation(sid).source_bytes < 50_000
        if not attempt:
            before[-1][0] += 1
            marker.write_text(json.dumps(before), encoding="utf-8")
            assert store.read_checkpoint(sid) is None
            fallback = store.load_execution(sid)
            assert fallback.restored_rollout and fallback.restored_rollout.commit == commit
    assert restore_rollout(store.load(sid)).commit == commit
