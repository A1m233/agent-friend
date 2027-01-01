"""Independent checkpoint readback is the gate for per-session sidecar retirement."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from agent.messages import Message
from agent.sessions import (
    Event,
    JsonlSessionStore,
    Session,
    SessionCorruptError,
    SessionPersistError,
    SessionWriterConflictError,
    restore_rollout,
)
from agent.sessions.query import CancelCheck
from agent.system_prompt import DESKTOP_CHAT_SURFACE

from .legacy_execution import create_legacy_snapshot, try_legacy_snapshot
from .test_execution_snapshot_suffix import _base, _extend
from .test_session_rollout import _create_legacy_session, _manager, _RecordingLLM
from .test_session_write_compatibility import _commit, _open, _seed, _stage
from .test_tool_image_history import IMAGE


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))


def _legacy(root: Path, version: int = 2) -> tuple[Path, Path]:
    path = _seed(root, version)
    store = JsonlSessionStore(path.parent)
    session = store.load(path.stem)
    assert create_legacy_snapshot(store, session, restore_rollout(session).commit)
    return path, store.legacy_execution_path(path.stem)


def _bind(root: Path, path: Path) -> None:
    model = _RecordingLLM()
    manager = _manager(root, model)
    try:
        manager.start_conversation(manager.open_for_execution(path.stem))
    finally:
        manager.close()
    assert not model.received


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("case", ["valid", "malformed", "orphan", "missing"])
def test_migrate_when_bound_then_continue_twice_without_snapshot(
    tmp_path: Path, version: int, case: str
) -> None:
    path, snapshot = _legacy(tmp_path, version)
    sid = path.stem
    other = snapshot.with_name("another-session.json")
    other.write_bytes(b"untouched")
    if case in ("orphan", "missing"):
        snapshot.unlink()
    if case == "malformed":
        snapshot.write_bytes(b"broken")
    if case == "orphan":
        snapshot.with_suffix(".tmp").write_bytes(b"interrupted")
        snapshot.with_suffix(".tail").write_bytes(b"orphaned")
    original = path.read_bytes()
    manager = _manager(tmp_path, _RecordingLLM())
    try:
        manager.open(sid)
        manager.composer_session(sid)
        assert path.read_bytes() == original
        if case == "valid":
            assert snapshot.is_file()
        manager.start_conversation(manager.open_for_execution(sid))
    finally:
        manager.close()
    migrated = path.read_bytes()
    assert migrated.startswith(original) and len(migrated) > len(original)
    delta = [json.loads(row) for row in migrated[len(original) :].splitlines()]
    assert [
        event["type"] for event in delta if event.get("meta", {}).get("independent_window")
    ] == ["rollout_segment", "rollout_commit"]
    assert not list(snapshot.parent.glob(f"{snapshot.stem}.*"))
    assert other.read_bytes() == b"untouched"
    _bind(tmp_path, path)
    assert path.read_bytes() == migrated
    model = _RecordingLLM(["first reply", "second reply"])
    for text in ("first new turn", "second new turn"):
        store = JsonlSessionStore(path.parent)
        manager = _manager(tmp_path, model, store=store)
        try:
            with patch.object(store._execution_cache, "try_load", side_effect=AssertionError):
                session = manager.open_for_execution(sid)
                assert session.restored_rollout is not None
                growth = store.checkpoint_growth(sid)
                assert growth == (
                    path.stat().st_size - len(migrated),
                    len(path.read_bytes()[len(migrated) :].splitlines()),
                )
                full = restore_rollout(store.load(sid))
                assert full.commit == session.restored_rollout.commit
                conversation = manager.start_conversation(session)
                list(conversation.stream(text, surface=DESKTOP_CHAT_SURFACE))
        finally:
            manager.close()
    assert len(model.received) == 2
    last = [m.get("content") for m in model.received[-1]]
    assert last.count("accepted prefix" if version == 1 else "model only") == 1
    assert last.count("first new turn") == last.count("first reply") == 1
    assert last.count("second new turn") == 1
    assert path.read_bytes().startswith(migrated)
    assert not list(snapshot.parent.glob(f"{snapshot.stem}.*"))


@pytest.mark.parametrize("failure", ["verification", "window", "order", "unlink", "new-file"])
def test_skip_cleanup_on_incomplete_or_changed_readback_then_retry(
    tmp_path: Path, failure: str
) -> None:
    path, snapshot = _legacy(tmp_path)
    store = JsonlSessionStore(path.parent)
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    read = store.read_checkpoint
    unlink = Path.unlink

    def inspect(sid: str, *, cancel_check: CancelCheck = None) -> Session | None:
        fresh = read(sid, cancel_check=cancel_check)
        assert fresh is not None and fresh.restored_rollout is not None
        if failure == "verification":
            return None
        if failure == "window":
            fresh.restored_rollout = replace(fresh.restored_rollout, reason="unexpected")
        if failure == "order":
            fresh.events = list(reversed(fresh.events))
        if failure == "new-file":
            snapshot.write_bytes(b"replacement")
        return fresh

    def attempt(item: Path, missing_ok: bool = False) -> None:
        if item == snapshot and failure == "unlink":
            raise PermissionError("file in use")
        unlink(item, missing_ok=missing_ok)

    try:
        old = manager.open_for_execution(path.stem)
        with (
            patch.object(store, "read_checkpoint", side_effect=inspect) as verify,
            patch.object(Path, "unlink", attempt),
        ):
            manager.start_conversation(old)
            assert verify.call_count == 1
    finally:
        manager.close()
    assert snapshot.exists()
    if failure == "new-file":
        assert snapshot.read_bytes() == b"replacement"
    migrated = path.read_bytes()
    _bind(tmp_path, path)
    assert not snapshot.exists()
    assert path.read_bytes() == migrated


def test_source_changed_before_cleanup_preserves_legacy_files(tmp_path: Path) -> None:
    path, snapshot = _legacy(tmp_path)
    store = JsonlSessionStore(path.parent)
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    read = store.read_checkpoint

    def race(sid: str, *, cancel_check: CancelCheck = None) -> Session | None:
        fresh = read(sid, cancel_check=cancel_check)
        with path.open("ab") as output:
            output.write(b"\n")
        return fresh

    try:
        loaded = manager.open_for_execution(path.stem)
        with (
            patch.object(store, "read_checkpoint", side_effect=race),
            pytest.raises(SessionWriterConflictError),
        ):
            manager.start_conversation(loaded)
    finally:
        manager.close()
    assert snapshot.exists()


def test_cancel_during_checkpoint_verification_keeps_files_for_retry(tmp_path: Path) -> None:
    path, snapshot = _legacy(tmp_path)
    store = JsonlSessionStore(path.parent)
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    original = snapshot.read_bytes()
    cancel = False

    def check() -> None:
        nonlocal cancel
        if cancel:
            cancel = False
            raise RuntimeError("cancel verification")

    def cancel_read(sid: str, *, cancel_check: CancelCheck = None) -> Session | None:
        nonlocal cancel
        assert sid == path.stem and cancel_check
        cancel = True
        cancel_check()
        return None

    try:
        old = manager.open_for_execution(path.stem)
        with (
            patch.object(store, "read_checkpoint", side_effect=cancel_read),
            pytest.raises(RuntimeError, match="cancel verification"),
        ):
            manager.start_conversation(old, cancel_check=check)
    finally:
        manager.close()
    assert snapshot.read_bytes() == original
    migrated = path.read_bytes()
    _bind(tmp_path, path)
    assert path.read_bytes() == migrated
    assert not snapshot.exists()


@pytest.mark.parametrize("attempt", ["prepared", "interrupted", "no-rollout"])
def test_reopen_twice_before_successful_reply_keeps_recovery_state(
    tmp_path: Path, attempt: str
) -> None:
    if attempt == "no-rollout":
        store = JsonlSessionStore(tmp_path / "sessions")
        original = _create_legacy_session(store)
        path = tmp_path / "sessions" / f"{original.session_id}.jsonl"
        snapshot = store.legacy_execution_path(path.stem)
        snapshot.parent.mkdir(exist_ok=True)
        snapshot.write_bytes(b"obsolete")
        expected = "legacy_migrated"
    else:
        path, snapshot = _legacy(tmp_path)
        writer, state = _open(path)
        state.history.append([Message(role="assistant", content="pending marker")])
        _stage(writer, state)
        if attempt == "interrupted":
            _commit(writer, state, terminal=False)
        expected = "exact" if attempt == "prepared" else "interrupted"
    previous = path.read_bytes()
    _bind(tmp_path, path)
    new = path.read_bytes()
    assert new.startswith(previous) and len(new) > len(previous)
    assert not snapshot.exists()
    for _ in range(2):
        store = JsonlSessionStore(path.parent)
        restored = store.read_checkpoint(path.stem)
        assert restored is not None and restored.restored_rollout is not None
        result = restored.restored_rollout
        assert result.disposition == expected
        assert result.commit == restore_rollout(store.load(path.stem)).commit
        assert result.exact_continuation_candidate == (attempt == "prepared")
        assert ("pending marker" in [item.content for item in result.history.items]) == (
            attempt == "interrupted"
        )
        _bind(tmp_path, path)
        assert path.read_bytes() == new


def test_binding_after_full_history_read_does_not_duplicate_window(tmp_path: Path) -> None:
    path, _ = _legacy(tmp_path)
    _bind(tmp_path, path)
    migrated = path.read_bytes()
    manager = _manager(tmp_path, _RecordingLLM())
    try:
        manager.start_conversation(manager.open(path.stem))
    finally:
        manager.close()
    assert path.read_bytes() == migrated


def test_migration_verifies_tool_image_and_retires_snapshot_on_first_bind(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    writer, state = _open(path)
    call = {"tool_call_id": "image-call", "tool_name": "view_image"}
    ts = datetime.now(UTC)
    events = [
        Event("tool_call_request", "request", ts, {**call, "args": {}}),
        Event(
            "tool_call_result",
            "result",
            ts,
            {
                **call,
                "content": "frame",
                "images": [IMAGE.to_dict()],
                "is_error": False,
            },
        ),
    ]
    assert isinstance(writer.store, JsonlSessionStore)
    writer.store.append_events(path.stem, events)
    for event in events:
        writer.session.append(event)
    state.history.reconcile(writer.session)
    message = state.history.items[-1]
    assert message.role == "tool" and message.images == (IMAGE,)
    _commit(writer, state)
    store = JsonlSessionStore(path.parent)
    session = store.load(path.stem)
    old = restore_rollout(session).commit
    assert old is not None and create_legacy_snapshot(store, session, old)
    _bind(tmp_path, path)
    assert not store.legacy_execution_path(path.stem).exists()
    fresh = JsonlSessionStore(path.parent).read_checkpoint(path.stem)
    assert fresh is not None and fresh.restored_rollout is not None
    new = fresh.restored_rollout.commit
    assert new is not None and new.serialized_messages == old.serialized_messages
    assert new.messages[-1] == message and new.messages[-1].images == (IMAGE,)
    assert new.item_sources == old.item_sources
    assert fresh.raw_event_by_id("result") == events[-1]


def test_checkpoint_keeps_applied_and_pending_business_suffix_separate(tmp_path: Path) -> None:
    path, snapshot = _legacy(tmp_path)
    store = JsonlSessionStore(path.parent)
    store.append_events(
        path.stem,
        [
            Event(
                type="user_message",
                uuid="applied",
                ts=datetime.now(UTC),
                payload={"content": "accepted after reply"},
            ),
            Event(
                type="user_input_received",
                uuid="not-yet",
                ts=datetime.now(UTC),
                payload={"content": "awaiting adoption"},
            ),
        ],
    )
    old = restore_rollout(store.load(path.stem))
    assert old.reason == "business_history_changed" and old.commit is not None
    _bind(tmp_path, path)
    assert not snapshot.exists()
    store = JsonlSessionStore(path.parent)
    session = store.read_checkpoint(path.stem)
    assert session is not None and session.restored_rollout is not None
    fresh = session.restored_rollout
    assert fresh.reason == old.reason and fresh.history == old.history
    assert not fresh.exact_continuation_candidate and fresh.commit is not None
    assert fresh.commit.messages == old.commit.messages
    assert fresh.commit.active_event_uuids == old.commit.active_event_uuids
    assert session.raw_event_by_id("not-yet") is not None
    assert [item.content for item in fresh.history.items][-1:] == ["accepted after reply"]


def test_failed_migration_fsync_leaves_snapshot_for_next_owner(tmp_path: Path) -> None:
    path, snapshot = _legacy(tmp_path)
    previous = snapshot.read_bytes()
    manager = _manager(tmp_path, _RecordingLLM())
    sync = os.fsync

    def fail(fd: int) -> None:
        if os.path.samestat(os.fstat(fd), path.stat()):
            raise OSError("migration fsync failed")
        sync(fd)

    try:
        old = manager.open_for_execution(path.stem)
        with patch("os.fsync", side_effect=fail), pytest.raises(SessionPersistError):
            manager.start_conversation(old)
    finally:
        manager.close()
    assert snapshot.read_bytes() == previous
    flushed = path.read_bytes()
    _bind(tmp_path, path)
    assert not snapshot.exists()
    assert path.read_bytes() == flushed


def test_crash_before_migration_commit_retries_without_adopting_partial_segment(
    tmp_path: Path,
) -> None:
    path, snapshot = _legacy(tmp_path)
    previous = snapshot.read_bytes()
    original = path.read_bytes()
    old = restore_rollout(JsonlSessionStore(path.parent).load(path.stem))
    _bind(tmp_path, path)
    tail = path.read_bytes()[len(original) :].splitlines(keepends=True)
    assert json.loads(tail[-1])["type"] == "rollout_commit"
    path.write_bytes(original + b"".join(tail[:-1]))
    snapshot.write_bytes(previous)
    before = path.read_bytes()
    store = JsonlSessionStore(path.parent)
    assert restore_rollout(store.load(path.stem)).commit == old.commit
    _bind(tmp_path, path)
    assert not snapshot.exists()
    assert path.read_bytes().startswith(before)
    fresh = JsonlSessionStore(path.parent).read_checkpoint(path.stem)
    assert fresh is not None and fresh.restored_rollout is not None
    assert fresh.restored_rollout.history == old.history
    assert fresh.restored_rollout.exact_continuation_candidate


def test_partial_first_window_without_any_parent_fails_closed(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = _create_legacy_session(store)
    path = store._path(session.session_id)
    before = path.read_bytes()
    _bind(tmp_path, path)
    records = path.read_bytes()[len(before) :].splitlines(keepends=True)
    assert json.loads(records[-1])["type"] == "rollout_commit"
    snapshot = store.legacy_execution_path(path.stem)
    snapshot.parent.mkdir(exist_ok=True)
    snapshot.write_bytes(b"unverified")
    # Without a verified predecessor no owner can prove that the surviving
    # business events describe the last valid model history.
    for count in range(1, len(records)):
        torn = before + b"".join(records[:count])
        path.write_bytes(torn)
        model = _RecordingLLM()
        manager = _manager(tmp_path, model)
        try:
            with pytest.raises(SessionCorruptError):
                manager.start_conversation(manager.open_for_execution(path.stem))
        finally:
            manager.close()
        assert not model.received
        assert path.read_bytes() == torn
        assert snapshot.read_bytes() == b"unverified"


@pytest.mark.parametrize("tail", ["new-commit", "accepted-delivery"])
def test_pre_checkpoint_v3_and_legacy_business_index_upgrade(tmp_path: Path, tail: str) -> None:
    # Keep the current serializer, but reproduce the pre-218 v3 wire format
    # without the new optional segment markers and its supporting index tables.
    seed, initial, _ = _base(tmp_path / "sessions", 5)
    path = seed._path(initial.session.session_id)
    sid = path.stem
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    for row in rows:
        row.get("meta", {}).pop("independent_window", None)
    path.write_bytes(b"".join((json.dumps(row) + "\n").encode() for row in rows))
    writer, state = _open(path)
    assert isinstance(writer.store, JsonlSessionStore)
    store = writer.store
    snapshot = store.legacy_execution_path(sid)
    assert create_legacy_snapshot(store, writer.session, state.commit)
    _extend(store, writer, state.history)
    assert create_legacy_snapshot(store, writer.session, writer.latest_commit)
    assert snapshot.with_suffix(".tail").exists()
    if tail == "accepted-delivery":
        store.append_event(
            sid,
            Event(
                type="user_message",
                uuid="accepted",
                ts=datetime.now(UTC),
                payload={"content": "accepted after reply" * 15_000},
            ),
        )
        old = store.load_execution(sid)
        assert old.restored_rollout and old.restored_rollout.reason == "business_history_changed"
        assert create_legacy_snapshot(store, old, old.restored_rollout.commit)
    verified = try_legacy_snapshot(store, sid)
    assert verified is not None and verified.restored_rollout is not None
    previous = verified.restored_rollout
    version = store._history_version(sid, None)
    index = store._business_index
    with closing(sqlite3.connect(index.path(sid))) as db:
        db.execute("DROP TABLE IF EXISTS journal_bounds")
        db.execute("DROP TABLE IF EXISTS cold_fields")
        db.execute("DROP TABLE IF EXISTS run_records")
        db.commit()
    assert not index.has_execution(sid, version)
    before = path.read_bytes()
    _bind(tmp_path, path)
    assert not list(snapshot.parent.glob(f"{snapshot.stem}.*"))
    migrated = path.read_bytes()
    assert migrated.startswith(before) and len(migrated) > len(before)
    upgraded = JsonlSessionStore(path.parent)
    assert upgraded._business_index.has_execution(sid, upgraded.reader.version(sid))
    fresh = upgraded.read_checkpoint(sid)
    assert fresh is not None and fresh.restored_rollout is not None
    assert fresh.restored_rollout.history == previous.history
    assert fresh.restored_rollout.reason == previous.reason
    _bind(tmp_path, path)
    assert path.read_bytes() == migrated
