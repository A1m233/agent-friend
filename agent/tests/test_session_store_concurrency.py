"""Session readers parse immutable snapshots without retaining the file lock."""

from __future__ import annotations

import errno
import io
import os
import sqlite3
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier, current_thread
from threading import Event as ThreadEvent
from typing import BinaryIO, cast

import pytest
from agent.sessions.business_index import receipt_reuse
from agent.sessions.query import CancelCheck
from agent.sessions.store_types import SessionReadState

from agent import Event, JsonlSessionStore, Session


@pytest.mark.skipif(os.name != "nt", reason="Windows byte-range lock enforcement")
def test_snapshot_permission_retry_respects_original_offset_cancellation_and_bounds() -> None:
    class Locked(io.BytesIO):
        def __init__(self, failures: int) -> None:
            super().__init__(b"prefixbodytail")
            self.seek(6)
            self.calls = 0
            self.failures = failures

        def read(self, size: int | None = -1) -> bytes:
            self.calls += 1
            if self.calls <= self.failures:
                super().read(1)
                raise PermissionError(errno.EACCES, "locked")
            return super().read(size)

    read = JsonlSessionStore._read_snapshot_bytes
    once = Locked(1)
    assert b"".join(read(cast(BinaryIO, once), 4, None)) == b"body"
    assert once.tell() == 10
    blocked = Locked(100)
    with pytest.raises(PermissionError):
        list(read(cast(BinaryIO, blocked), 4, None))
    assert 1 < blocked.calls <= 5

    cancelled = Locked(100)

    def check() -> None:
        if cancelled.calls:
            raise RuntimeError("cancel")

    with pytest.raises(RuntimeError, match="cancel"):
        list(read(cast(BinaryIO, cancelled), 4, check))
    assert cancelled.calls == 1


def _event(event_id: str, text: str) -> Event:
    return Event(
        type="user_message",
        uuid=event_id,
        ts=datetime.now(UTC),
        payload={"content": text},
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows byte-range lock enforcement")
def test_receipt_reuse_retries_only_the_locked_journal_ranges() -> None:
    session = Session.new("synthetic", "default", "test/model")
    message = _event("msg", "hello")
    model = Event("model_transcript_item", "item", message.ts, {"body": "x" * 8192})
    events = [session.events[0], message, model]
    rows = [(e.to_jsonl() + "\n").encode() for e in events]
    offsets = [0, len(rows[0]), len(rows[0]) + len(rows[1])]
    calls: list[tuple[int, int]] = []
    locked = set(offsets[1:])

    class Journal(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            assert size is not None and size > 0
            calls.append((self.tell(), size))
            if self.tell() in locked:
                locked.remove(self.tell())
                super().read(1)
                raise PermissionError(errno.EACCES, "concurrent receipt confirmation")
            return super().read(size)

    data = b"".join(rows)
    with closing(sqlite3.connect(":memory:")) as db, Journal(data) as journal:
        db.execute("CREATE TABLE receipt_positions(pos, size, uuid, kind)")
        db.executemany(
            "INSERT INTO receipt_positions VALUES (?,?,?,?)",
            [
                (pos, len(row), e.uuid, e.type)
                for pos, row, e in zip(offsets, rows, events, strict=True)
            ],
        )
        recovered = list(
            receipt_reuse._events(
                db,
                cast(BinaryIO, journal),
                session.session_id,
                (1, 1, len(data), 0, 0),
                SessionReadState(),
                None,
                JsonlSessionStore._read_snapshot_bytes,
            )
        )
    assert recovered[:2] == events[:2]
    assert recovered[2].uuid == model.uuid and not recovered[2].payload
    assert len(calls) == 5 and calls[0] == (0, len(rows[0]))
    assert calls[1] == calls[2] == (offsets[1], len(rows[1]))
    assert calls[3] == calls[4]
    assert calls[-1][0] == offsets[2] and calls[-1][1] < len(rows[2])


def test_writer_commits_before_snapshot_bytes_are_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    session = Session.new("synthetic", "default", "test/model")
    store.create(session)
    ready, release = ThreadEvent(), ThreadEvent()
    read = store._read_snapshot_bytes

    def paused_read(binary: BinaryIO, length: int, cancel_check: CancelCheck) -> Iterable[bytes]:
        if current_thread().name.startswith("pinned-reader"):
            ready.set()
            assert release.wait(timeout=5)
        return read(binary, length, cancel_check)

    monkeypatch.setattr(store, "_read_snapshot_bytes", paused_read)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="pinned-reader") as pool:
        reader = pool.submit(store.load, session.session_id)
        try:
            assert ready.wait(timeout=5)
            store.append_event(session.session_id, _event("later", "committed after snapshot"))
        finally:
            release.set()
        old = reader.result(timeout=5)
    assert len(old.events) == 1
    assert not store.can_reuse_loaded(old)
    assert store.load(session.session_id).events[-1].uuid == "later"


def test_readers_and_other_appends_progress_while_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    session = Session.new("synthetic", "default", "test/model")
    store.create(session)
    encoding = ThreadEvent()
    release = ThreadEvent()
    original = Event.to_jsonl

    def encode(event: Event) -> str:
        if event.uuid == "slow":
            encoding.set()
            assert release.wait(timeout=5)
        return original(event)

    monkeypatch.setattr(Event, "to_jsonl", encode)
    with ThreadPoolExecutor(max_workers=2) as executor:
        slow = executor.submit(
            store.append_event, session.session_id, _event("slow", "large payload")
        )
        try:
            assert encoding.wait(timeout=5)
            # Both operations must finish before encoding can finish, not just
            # eventually succeed after a lock timeout or retry.
            reader = executor.submit(store.load, session.session_id)
            assert len(reader.result(timeout=2).events) == 1
            writer = executor.submit(
                store.append_event, session.session_id, _event("fast", "result")
            )
            writer.result(timeout=2)
        finally:
            release.set()
        slow.result(timeout=5)
    assert [e.uuid for e in store.load(session.session_id).events[1:]] == ["fast", "slow"]


@pytest.mark.parametrize("reader_count", [1, 4])
def test_writers_progress_while_readers_parse_their_original_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader_count: int
) -> None:
    store = JsonlSessionStore(tmp_path)
    session = Session.new("synthetic", "default", "test/model", session_id="session-a")
    store.create(session)
    original_events = [
        _event(f"original-{index}", "synthetic history " * 1000) for index in range(96)
    ]
    store.append_events(session.session_id, original_events)
    parsing_started = Barrier(reader_count + 1)
    release_parsing = ThreadEvent()
    original_parse = Event.from_jsonl

    def parse_with_barrier(line: str) -> Event:
        if current_thread().name.startswith("snapshot-reader") and '"session_meta"' in line:
            parsing_started.wait(timeout=5)
            if not release_parsing.wait(timeout=5):
                raise AssertionError("writer could not finish while readers were parsing")
        return original_parse(line)

    monkeypatch.setattr(Event, "from_jsonl", parse_with_barrier)
    additions = [_event("new-first", "new batch first"), _event("new-second", "new batch second")]
    with (
        ThreadPoolExecutor(
            max_workers=reader_count, thread_name_prefix="snapshot-reader"
        ) as readers,
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="snapshot-writer") as writers,
    ):
        read_futures = [readers.submit(store.load, session.session_id) for _ in range(reader_count)]
        try:
            parsing_started.wait(timeout=5)
            write_future = writers.submit(store.append_events, session.session_id, additions)
            # Synchronization, not elapsed-time comparison, proves the writer
            # finishes before any reader is permitted to finish parsing.
            write_future.result(timeout=5)
        finally:
            release_parsing.set()
        snapshots = [future.result(timeout=5) for future in read_futures]

    old_ids = [session.events[0].uuid, *(event.uuid for event in original_events)]
    assert all([event.uuid for event in snapshot.events] == old_ids for snapshot in snapshots)
    fresh = store.load(session.session_id)
    assert [event.uuid for event in fresh.events] == [*old_ids, "new-first", "new-second"]
