"""Execution locators are disposable and never publish an unverified suffix."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from agent.sessions import Event, JsonlSessionStore
from agent.sessions.cold_history import ColdHistory, _Row, encode_event, is_projected
from agent.sessions.errors import HistoryRecoveryError
from agent.sessions.events import run_terminal_event
from agent.sessions.recovery import ToolTransactionReconciler
from agent.sessions.store_types import SessionReadState, version_of

from .test_rollout_changes import _commit, _initial


def _build(store: JsonlSessionStore, sid: str) -> Path:
    state = SessionReadState()
    path = store._path(sid)
    version = version_of(path.stat())
    assert store._business_index.rebuild_stream(
        sid,
        version,
        store.iter_events(sid, state),
        state,
        lambda: version_of(path.stat()) == version,
    )
    return path


def test_execution_body_and_segment_locations(tmp_path: Path) -> None:
    recorder, history = _initial(tmp_path)
    store = JsonlSessionStore(tmp_path)
    sid = recorder.session.session_id
    row = Event("assistant_message", "large", recorder.session.created_at, {"content": "a" * 9000})
    store.append_event(sid, row)
    path = _build(store, sid)
    version = version_of(path.stat())
    index = store._business_index
    origin = index.segment_location(sid, version)
    assert origin and origin.parent_offset is None and origin.parent_id is None
    assert origin.commit_id == origin.latest_commit_id == recorder.commit_id
    assert Event.from_jsonl(path.read_bytes()[origin.offset :].splitlines()[0].decode()).type == (
        "rollout_segment"
    )
    loaded = index.read_execution(sid, version, source_path=path)
    assert loaded is not None
    event = loaded.events[-1]
    assert is_projected(event)
    assert event.payload["content"] == row.payload["content"]
    assert loaded == index.read_existing(sid, version, None)
    recorder.session.append(row)
    history.reconcile(recorder.session)
    _commit(recorder, history)
    assert index.segment_location(sid, version) is None
    version = version_of(path.stat())
    newer = index.segment_location(sid, version)
    assert newer and newer.latest_commit_id == recorder.commit_id
    assert event.payload["content"] == row.payload["content"]
    path.write_bytes(path.read_bytes().replace(b"a" * 500, b"b" * 500))
    with pytest.raises(HistoryRecoveryError):
        event.payload["content"]


@pytest.mark.parametrize("kind", ["business", "model", "orphan", "replacement"])
def test_catch_up_unpublished_gap(tmp_path: Path, kind: str) -> None:
    recorder, history = _initial(tmp_path)
    store = recorder.store
    assert isinstance(store, JsonlSessionStore)
    sid = recorder.session.session_id
    index = store._business_index
    path = _build(store, sid)
    first = version_of(path.stat())
    event = Event(
        "compaction" if kind == "orphan" else "user_message",
        "new",
        recorder.session.created_at,
        {"content": "word"},
    )
    with patch.object(index, "advance", side_effect=BlockingIOError()):
        store.append_event(sid, event)
        if kind == "model":
            recorder.session.append(event)
            history.reconcile(recorder.session)
            _commit(recorder, history)
    if kind == "replacement":
        path.write_bytes(path.read_bytes().replace(b"edits", b"other", 1))
    current = version_of(path.stat())
    assert not index.matches(sid, current)
    if kind in ("replacement", "orphan"):
        assert not index.catch_up(sid, current, path)
        assert index.matches(sid, first)
    else:
        assert index.catch_up(sid, current, path)
        assert index.matches(sid, current)
        loaded = index.read_execution(sid, current, source_path=path)
        assert loaded is not None and loaded.events[-1] == event
        assert index.catch_up(sid, current, path)


def test_run_details_only_read_on_explicit_access(tmp_path: Path) -> None:
    recorder, _ = _initial(tmp_path)
    store = JsonlSessionStore(tmp_path)
    sid = recorder.session.session_id
    ts = recorder.session.created_at
    owner = {"owner_runtime_instance_id": "old", "run_id": "first"}
    start = Event("run_started", "start", ts, {"run_id": "first", "evidence": "old detail"}, owner)
    end = run_terminal_event(
        run_id="first", status="completed", reason_code="completed", owner_runtime_instance_id="old"
    )
    unfinished = Event(
        "run_started",
        "later",
        ts,
        {"run_id": "later", "started_at": "earlier"},
        {**owner, "run_id": "later"},
    )
    store.append_events(sid, [start, end, unfinished])
    index = store._business_index
    path = _build(store, sid)
    version = version_of(path.stat())
    with patch.object(_Row, "load", side_effect=AssertionError("unnecessary history I/O")):
        loaded = index.read_execution(sid, version)
        assert loaded is not None
        loaded.use_committed_history()
        loaded.model_event_uuids()
        assert loaded.events[-3].payload.get("run_id") == "first"
        assert loaded.events[-2].payload.get("status") == "completed"
        reconciler = ToolTransactionReconciler(store, runtime_instance_id="new")
        assert reconciler.needs_reconciliation(loaded)
    assert loaded.events[-3:] == [start, end, unfinished]
    assert loaded.events[-2].to_jsonl() == end.to_jsonl()
    assert dict(loaded.events[-3].payload) == start.payload
    path.write_bytes(path.read_bytes().replace(b"old detail", b"bad detail"))
    with pytest.raises(HistoryRecoveryError):
        loaded.events[-3].payload["evidence"]


def test_upgrade_attaches_only_matching_legacy_history(tmp_path: Path) -> None:
    recorder, _ = _initial(tmp_path)
    store = JsonlSessionStore(tmp_path)
    sid = recorder.session.session_id
    ts = recorder.session.created_at
    store.append_events(
        sid,
        [
            Event("assistant_message", "big", ts, {"content": "z" * 6000}),
            Event("user_message", "tail", ts, {"content": "input"}),
        ],
    )
    index = store._business_index
    path = _build(store, sid)
    version = version_of(path.stat())
    existing = index.read_execution(sid, version)
    assert existing and is_projected(existing.events[-2])
    with closing(sqlite3.connect(index.path(sid))) as db, db:
        for table in ("journal_bounds", "cold_fields", "run_records"):
            db.execute("DROP TABLE " + table)
    assert not index.has_execution(sid, version)
    misaligned = replace(existing, events=existing.events[:-1])
    with pytest.raises(HistoryRecoveryError):
        index.attach_existing(misaligned, version, path)
    assert not index.has_execution(sid, version)
    mismatched = replace(
        existing, events=[*existing.events[:-1], replace(existing.events[-1], uuid="x")]
    )
    with pytest.raises(HistoryRecoveryError):
        index.attach_existing(mismatched, version, path)
    assert not index.has_execution(sid, version)
    with patch.object(_Row, "load", side_effect=AssertionError("opened a reader per row")):
        assert index.attach_existing(existing, version, path)
        assert index.has_execution(sid, version)
        attached = index.read_execution(sid, version)
        assert attached and is_projected(attached.events[-2])
    assert attached.events[-2].payload["content"] == "z" * 6000
    store.append_event(sid, Event("user_message", "more", ts, {"content": "new"}))
    with pytest.raises(HistoryRecoveryError):
        index.attach_existing(existing, version, path)


@pytest.mark.parametrize("fault", ["metadata", "offset", "digest", "field"])
@pytest.mark.parametrize("with_index", [True, False])
def test_legacy_cold_facts_are_not_their_own_proof(
    tmp_path: Path, fault: str, with_index: bool
) -> None:
    recorder, _ = _initial(tmp_path)
    store = JsonlSessionStore(tmp_path)
    sid = recorder.session.session_id
    ts = recorder.session.created_at
    index = store._business_index
    original = Event(
        "assistant_message",
        "large",
        ts,
        {"content": "z" * 7000, "title": "real"},
        {"run_id": "real"},
    )
    store.append_event(sid, original)
    path = _build(store, sid)
    version = version_of(path.stat())
    old = index.read_execution(sid, version)
    assert old is not None
    fields = encode_event(old.events[-1])
    if fault == "metadata":
        fields["meta"] = {"run_id": "spoof"}
    elif fault == "offset":
        fields["cold"]["offset"] -= 1
    elif fault == "digest":
        fields["cold"]["digest"] = "a" * 64
    else:
        fields["payload"]["title"] = "spoof"
    bad = ColdHistory(path, version).decode_event(fields)
    old = replace(old, events=[*old.events[:-1], bad])
    if with_index:
        with closing(sqlite3.connect(index.path(sid))) as db, db:
            db.execute("DELETE FROM cold_fields")
            db.execute("DELETE FROM journal_bounds")
    else:
        index.delete(sid)
    with pytest.raises(HistoryRecoveryError) as exc:
        index.attach_existing(old, version, path)
    assert exc.value.reason == "source_conflict"
    assert not index.has_execution(sid, version)
    store._checkpoints.path(sid).unlink(missing_ok=True)
    legacy = store.legacy_execution_path(sid)
    legacy.parent.mkdir(exist_ok=True)
    legacy.write_bytes(b"legacy")
    with (
        patch.object(store._execution_cache, "try_load", return_value=old),
        patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans,
    ):
        restored = store.load_execution(sid)
        assert scans.call_count == 1
    assert restored.events[-1] == original
    assert legacy.read_bytes() == b"legacy"
    current = index.read_execution(sid, version)
    assert current and current.events[-1] == original


def test_legacy_upgrade_reads_only_cold_ranges_plus_edges(tmp_path: Path) -> None:
    recorder, _ = _initial(tmp_path)
    store = JsonlSessionStore(tmp_path)
    sid = recorder.session.session_id
    ts = recorder.session.created_at
    index = store._business_index
    cold = [Event("assistant_message", str(i), ts, {"content": "z" * 8000}) for i in range(3)]
    store.append_events(
        sid, [cold[0], Event("user_message", "other", ts, {"content": "x" * 120000}), *cold[1:]]
    )
    path = _build(store, sid)
    version = version_of(path.stat())
    old = index.read_execution(sid, version)
    assert old
    with closing(sqlite3.connect(index.path(sid))) as db, db:
        db.execute("DELETE FROM cold_fields")
        db.execute("DELETE FROM journal_bounds")
    with (
        path.open("rb") as reader,
        patch.object(Path, "open", return_value=reader) as opened,
        patch.object(reader, "read", wraps=reader.read) as reads,
        patch.object(reader, "readline", wraps=reader.readline) as lines,
    ):
        assert index.attach_existing(old, version, path)
        assert opened.call_count == 1
        assert [call.args[0] for call in lines.call_args_list] == [
            len(row.to_jsonl().encode("utf-8")) + 1 for row in cold
        ]
        assert sum(call.args[0] for call in reads.call_args_list) <= 8192 + len(cold)


def test_legacy_advance_cannot_retag_stale_run_records(tmp_path: Path) -> None:
    recorder, _ = _initial(tmp_path)
    store = JsonlSessionStore(tmp_path)
    sid = recorder.session.session_id
    ts = recorder.session.created_at
    index = store._business_index
    begin = Event("run_started", "start", ts, {"run_id": "original", "started_at": "time"})
    store.append_event(sid, begin)
    path = _build(store, sid)
    new = Event("user_message", "more", ts, {"content": "new"})
    with patch.object(index, "advance"):
        store.append_event(sid, new)
    version = version_of(path.stat())
    # v217 advances its own base tables while leaving unknown optional tables untouched.
    with closing(sqlite3.connect(index.path(sid))) as db, db:
        count = db.execute("SELECT count FROM state").fetchone()[0]
        index._insert(db, count, new)
        db.execute(
            "UPDATE state SET count=count+1,version=?",
            (json.dumps(version, separators=(",", ":")),),
        )
        db.execute("UPDATE run_records SET run_id='stale'")
    old = index.read_execution(sid, version)
    assert old and old.events[-2:] == [begin, new]
    assert index.attach_existing(old, version, path)
    loaded = JsonlSessionStore(tmp_path)._business_index.read_execution(sid, version)
    assert loaded and loaded.events[-2:] == [begin, new]
    assert loaded.events[-2].payload["run_id"] == "original"


@pytest.mark.parametrize("legacy", [False, True])
def test_dropped_terminal_requires_one_replay_then_recovers(tmp_path: Path, legacy: bool) -> None:
    recorder, history = _initial(tmp_path)
    store = JsonlSessionStore(tmp_path)
    sid = recorder.session.session_id
    ts = recorder.session.created_at
    start = Event(
        "run_started",
        "start",
        ts,
        {"run_id": "old"},
        {"run_id": "old", "owner_runtime_instance_id": "previous"},
    )
    end = run_terminal_event(
        run_id="old",
        status="completed",
        reason_code="completed",
        owner_runtime_instance_id="previous",
    )
    store.append_events(sid, [start, end])
    recorder.session.append(start)
    recorder.session.append(end)
    _commit(recorder, history)
    assert recorder.latest_commit is not None
    recorder.commit_recovery_checkpoint(recorder.latest_commit)
    version = store.reader.version(sid)
    index = store._business_index
    assert index.has_execution(sid, version)
    with closing(sqlite3.connect(index.path(sid))) as db, db:
        db.execute("DELETE FROM events WHERE uuid=?", (end.uuid,))
        if legacy:
            db.execute("DELETE FROM journal_bounds")
    reconciler = ToolTransactionReconciler(store, runtime_instance_id="now")
    with patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans:
        loaded = store.load_execution(sid)
        assert scans.call_count == 1
        assert loaded.events[-1] == end
        assert not reconciler.needs_reconciliation(loaded)
        assert index.has_execution(sid, version)
    fresh = JsonlSessionStore(tmp_path)
    with patch.object(fresh, "_iter_journal", side_effect=AssertionError("lost rebuilt rows")):
        again = fresh.load_execution(sid)
        assert again.events == loaded.events
        assert not reconciler.needs_reconciliation(again)
