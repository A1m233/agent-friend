"""Durability and visibility of a staged edit across read and write entry points."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agent.sessions import edit_journal
from agent.sessions.errors import HistoryRecoveryError, SessionCorruptError, SessionPersistError
from agent.sessions.manager import SessionManager
from agent.sessions.turn_origin import history_before_rewrite

from agent import Event, JsonlSessionStore, Session


def _setup(root: Path, padding: int = 10) -> tuple[JsonlSessionStore, Path, list[Event]]:
    store = JsonlSessionStore(root)
    session = Session.new("history", "default", "test/model", session_id="one")
    store.create(session)
    now = datetime.now(UTC)
    store.append_events(
        "one",
        [
            Event("user_message", "prefix", now, {"content": "x" * padding}),
            Event("user_message", "old", now, {"content": "before"}),
        ],
    )
    edit = [
        Event(
            "turn_rewrite",
            "operation",
            now,
            {
                "inactive_event_uuids": ["old"],
                "target_user_uuid": "old",
                "replacement_user_uuid": "new",
            },
        ),
        Event("user_message", "new", now, {"content": "after 中文"}),
    ]
    return store, root / "one.jsonl", edit


@pytest.mark.parametrize("matched", [False, True])
def test_edit_never_substitutes_business_messages_for_an_unverified_prefix(
    tmp_path: Path, matched: bool
) -> None:
    store, _, _ = _setup(tmp_path)
    session = store.load("one")
    prefix = session.active_events[:2]
    # A truly old session has no model journal and can still be edited.
    assert [m.uuid for m in history_before_rewrite(session, "old", prefix)] == ["prefix"]
    session.events.insert(
        2,
        Event(
            "rollout_commit",
            "broken",
            session.created_at,
            {
                "active_event_uuids": ["one", "prefix" if matched else "other"],
                "schema_version": 1,
                "commit_id": "broken",
                "transcript_sha256": "invalid",
            },
        ),
    )
    with pytest.raises(HistoryRecoveryError) as exc:
        history_before_rewrite(session, "old", prefix)
    assert exc.value.reason == "unverified_edit_prefix"


def _interrupt(
    store: JsonlSessionStore, path: Path, events: list[Event], monkeypatch: pytest.MonkeyPatch
) -> bytes:
    before = path.read_bytes()
    publish = edit_journal.publish

    def crash(*args: Any, **kwargs: Any) -> None:
        publish(*args, **kwargs)
        raise OSError("lost writer")

    with monkeypatch.context() as patch:
        patch.setattr(edit_journal, "publish", crash)
        with pytest.raises(SessionPersistError, match="lost writer"):
            store.append_events("one", events)
    assert path.read_bytes() == before
    return b"".join((event.to_jsonl() + "\n").encode() for event in events)


@pytest.mark.parametrize("entry", ["indexed", "raw", "execution", "window", "diagnostic", "append"])
def test_read_or_append_after_half_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    store, path, events = _setup(tmp_path)
    before = path.read_bytes()
    encoded = _interrupt(store, path, events, monkeypatch)
    with path.open("ab") as handle:
        handle.write(encoded[: encoded.index(b"\n") + 9])
    reopened = JsonlSessionStore(tmp_path)
    if entry == "indexed":
        assert reopened.reader.event("one", "old") is None
    elif entry == "raw":
        assert reopened.load("one").events[-1].uuid == "new"
    elif entry == "execution":
        assert reopened.load_execution("one").events[-1].uuid == "new"
    elif entry == "window":
        reopened.history_window("one", turn_limit=5)
    elif entry == "diagnostic":
        list(reopened.diagnostic_stream("one", turn_limit=None))
    else:
        later = Event("user_message", "later", datetime.now(UTC), {"content": "later"})
        reopened.append_event("one", later)
        encoded += (later.to_jsonl() + "\n").encode()
    assert not edit_journal.pending_path(path).exists()
    assert path.read_bytes() == before + encoded
    assert reopened.edit_published("one", "operation")
    assert store.reader.event("one", "old") is None
    assert store.reader.event("one", "new") == events[1]


@pytest.mark.parametrize("damage", ["foreign_tail", "changed_prefix", "invalid_intent"])
def test_conflicting_write_blocks_repair_without_modifying_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    store, path, events = _setup(tmp_path)
    _interrupt(store, path, events, monkeypatch)
    target = edit_journal.pending_path(path)
    if damage == "changed_prefix":
        path.write_bytes(path.read_bytes().replace(b"before", b"BEFORE"))
    elif damage == "invalid_intent":
        target.write_bytes(target.read_bytes()[:-5])
    else:
        with path.open("ab") as handle:
            handle.write(b"other")
    original = path.read_bytes(), target.read_bytes()
    with pytest.raises(SessionCorruptError):
        JsonlSessionStore(tmp_path).load("one")
    with pytest.raises(SessionCorruptError):
        store.append_event("one", events[-1])
    assert (path.read_bytes(), target.read_bytes()) == original


@pytest.mark.parametrize("padding", [100, 1024 * 1024])
def test_verified_incremental_commit_and_crash_after_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, padding: int
) -> None:
    store, path, events = _setup(tmp_path, padding)
    before = path.read_bytes()

    def no_rescan(*args: object) -> None:
        raise AssertionError("re-read verified prefix")

    def lose_ack(record: Path) -> None:
        assert record.stat().st_size < 2048
        raise OSError("before removing edit record")

    with monkeypatch.context() as patch:
        patch.setattr(edit_journal, "_prefix_digest", no_rescan)
        patch.setattr(edit_journal, "complete", lose_ack)
        with pytest.raises(SessionPersistError, match="before removing"):
            store.append_events("one", events)
    saved = path.read_bytes()
    assert saved == before + b"".join((event.to_jsonl() + "\n").encode() for event in events)
    assert JsonlSessionStore(tmp_path).edit_published("one", "operation")
    assert path.read_bytes() == saved
    assert not edit_journal.pending_path(path).exists()


def test_edit_publication_failure_keeps_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, path, events = _setup(tmp_path)
    before = path.read_bytes()

    def fail(*args: object) -> None:
        raise OSError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(SessionPersistError, match="unavailable"):
            store.append_events("one", events)
    assert path.read_bytes() == before
    assert not edit_journal.pending_path(path).exists()
    assert store.reader.event("one", "old") is not None


def test_writes_are_serial_per_session_not_per_manager(tmp_path: Path) -> None:
    store, _, _ = _setup(tmp_path)
    store.create(Session.new("other", "default", "test/model", session_id="two"))
    manager = SessionManager(store)
    entered = threading.Event()
    attempted = threading.Event()
    unblock = threading.Event()

    def hold() -> None:
        with manager.mutation("one"):
            entered.set()
            assert unblock.wait(timeout=10)

    def append(sid: str) -> None:
        if sid == "one":
            attempted.set()
        manager.append_external_event(
            sid, Event("user_message", "m", datetime.now(UTC), {"content": sid})
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        owner = pool.submit(hold)
        try:
            assert entered.wait(timeout=5)
            blocked = pool.submit(append, "one")
            assert attempted.wait(timeout=5)
            pool.submit(append, "two").result(timeout=5)
            assert not blocked.done()
            assert store.reader.event("one", "m") is None
        finally:
            unblock.set()
        owner.result()
        blocked.result()
    for sid in ("one", "two"):
        saved = store.reader.event(sid, "m")
        assert saved is not None and saved.payload["content"] == sid
    manager.close()


@pytest.mark.parametrize("published", [False, True])
def test_reconcile_pending_edit_only_under_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: bool
) -> None:
    store, path, events = _setup(tmp_path)
    outcomes: list[bool] = []

    class Pending:
        def all_pending_source_operations(self) -> list[tuple[str, str, str]]:
            return [("one", "rewrite", "operation")]

        def pending_source_operations(self, session_id: str) -> list[tuple[str, str]]:
            return [("rewrite", "operation")]

        def finish_source_rewrite(self, session_id: str, operation_id: str) -> None:
            outcomes.append(True)

        def abort_source_rewrite(self, session_id: str, operation_id: str) -> None:
            outcomes.append(False)

    memory: Any = Pending()
    writer = store.acquire_writer_lease("one")
    try:
        SessionManager(JsonlSessionStore(tmp_path), memory=memory).close()
        assert not outcomes
        if published:
            _interrupt(store, path, events, monkeypatch)
    finally:
        writer.release()
    SessionManager(JsonlSessionStore(tmp_path), memory=memory).close()
    assert outcomes == [published]
