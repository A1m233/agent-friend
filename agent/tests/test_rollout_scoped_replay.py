"""Compatibility and failure boundaries for the transient rollout item index."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from agent.messages import Message
from agent.sessions import (
    JsonlSessionStore,
    SessionRolloutRecorder,
    restore_rollout,
    rollout,
    rollout_items,
)
from agent.sessions.rollout_items import RolloutItems

from .test_session_write_compatibility import _commit, _seed, _stage


def _put(items: RolloutItems, key: str, content: str, *, scoped: bool = True) -> bytes:
    message = Message(role="assistant", content=content)
    raw = message.to_dict()
    canonical = rollout._canonical(raw).encode()
    items.put(key, canonical, raw, message, scoped=scoped)
    return canonical


def test_scoped_replay_keeps_exact_ids_but_drops_retired_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rollout_items, "_MAX_OFFSETS", 5)
    with RolloutItems() as items, patch.object(items, "_file", wraps=items._file) as spool:
        for n in range(30):
            assert str(n) not in items
            raw = _put(items, str(n), f"value-{n}")
            assert items.get(str(n))[1] == raw
            items.committed()
        spool.write.assert_not_called()
        assert not items._recent and not items._recent_bytes
        assert len(items._offsets) <= 5
        assert all(str(n) in items for n in range(30))
        with pytest.raises(KeyError):
            items.get("0")
        assert "00" not in items


@pytest.mark.parametrize("bound", ["bytes", "rows"])
def test_oversized_batch_keeps_each_pending_item_readable(
    monkeypatch: pytest.MonkeyPatch, bound: str
) -> None:
    monkeypatch.setattr(rollout_items, "_MAX_OFFSETS", 1)
    if bound == "bytes":
        monkeypatch.setattr(rollout_items, "_RECENT_BYTES", 256)
    else:
        monkeypatch.setattr(rollout_items, "_SCOPED_ITEMS", 1)
    with RolloutItems() as items, patch.object(items, "_file", wraps=items._file) as spool:
        first = _put(items, "first", "a")
        second = _put(items, "second", "中" * 300)
        assert items.get("first")[1] == first
        assert items.get("second")[1] == second
        last = _put(items, "last", "c")
        assert items.get("last")[1] == last
        assert items.get("second")[1] == second
        assert items.get("first")[1] == first
        assert spool.write.call_count == 2


def test_legacy_spill_preserves_replacements_and_earlier_offsets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rollout_items, "_MAX_OFFSETS", 3)
    with RolloutItems() as items:
        first = _put(items, "a", "original", scoped=False)
        _put(items, "旧", "before", scoped=False)
        replacement = b""
        for i in range(600):
            if i == 300:
                replacement = _put(items, "旧", "replacement", scoped=False)
            _put(items, str(i), str(i), scoped=False)
        assert items.get("a")[1] == first
        assert items.get("旧")[1] == replacement
        assert "Ａ" not in items


@pytest.mark.parametrize("version", [1, 2])
def test_old_id_cannot_be_reused_after_verified_v3_commit(
    tmp_path: Path, version: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rollout_items, "_MAX_OFFSETS", 1)
    path = _seed(tmp_path, version)
    store = JsonlSessionStore(path.parent)
    session = store.load(path.stem)
    state = restore_rollout(session)
    recorder = SessionRolloutRecorder(store, session, state.commit)
    state.history.append([Message(role="assistant", content=str(i)) for i in range(6)])
    _stage(recorder, state)
    _commit(recorder, state)
    loaded = JsonlSessionStore(path.parent).load(path.stem)
    expected = restore_rollout(loaded)
    assert expected.exact_continuation_candidate
    assert expected.history.items == state.history.items
    items = [e for e in loaded.events if e.type == "model_transcript_item"]
    for prior in (items[0], items[-2]):
        loaded.events.append(replace(items[-1], uuid=prior.uuid))
        invalid = restore_rollout(loaded)
        assert invalid.runtime_blocked
        assert invalid.reason == "corrupt_committed_history"
        assert invalid.commit == expected.commit
        loaded.events.pop()


def test_cancellation_closes_both_temporary_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rollout_items, "_MAX_OFFSETS", 1)
    path = _seed(tmp_path, 2)
    loaded = JsonlSessionStore(path.parent).load(path.stem)
    items = RolloutItems()

    def cancel() -> None:
        if items._index is not None:
            raise InterruptedError("cancelled")

    with (
        patch.object(rollout, "RolloutItems", return_value=items),
        pytest.raises(InterruptedError, match="cancelled"),
    ):
        restore_rollout(loaded, cancel_check=cancel)
    assert items._file.closed and items._index is not None
    with pytest.raises(sqlite3.ProgrammingError):
        items._index.execute("SELECT 1")


def test_spill_io_error_cannot_make_duplicate_appear_new(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rollout_items, "_MAX_OFFSETS", 1)
    with RolloutItems() as items:
        _put(items, "old", "verified")
        _put(items, "new", "verified")
        assert items._index is not None
        items._index.close()
        with pytest.raises(OSError, match="index read failed"):
            assert "old" in items
        with pytest.raises(OSError, match="index write failed"):
            _put(items, "other", "cannot append")
