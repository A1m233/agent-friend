"""Legacy JSONL history can continue only across a verified, consecutive suffix."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from mmap import mmap
from pathlib import Path
from re import Match, Pattern
from typing import BinaryIO
from unittest.mock import Mock

import pytest
from agent.file_fingerprint import file_fingerprint
from agent.sessions.query import CancelCheck
from agent.sessions.read_views import journal
from agent.sessions.read_views.checkpoint import MAX_BYTES

from agent import Event, JsonlSessionStore, Session

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def history(
    root: Path, turns: int, *, controls: bool = False, inactive: list[str] | None = None
) -> JsonlSessionStore:
    store = JsonlSessionStore(root)
    store.create(Session.new("Legacy", "default", "test/model", session_id="one"))
    events: list[Event] = []
    for i in range(turns):
        if controls:
            events.append(
                Event(
                    "user_input_received",
                    f"u{i}",
                    NOW,
                    {"content": "hello"},
                    {"run_id": "r", "input_starts_run": i % 8 == 0},
                )
            )
            if i not in (2, 15, turns - 1):
                events.append(Event("input_applied", f"cp{i}", NOW, {"message_ids": [f"u{i}"]}))
        else:
            events.append(Event("user_message", f"u{i}", NOW, {"content": "hello"}))
        events.append(Event("assistant_message", f"a{i}", NOW, {"content": "answer"}))
    if controls:
        events.extend(
            [
                Event(
                    "input_applied",
                    "late",
                    NOW,
                    {"message_ids": list(dict.fromkeys(("u2", "u15", f"u{turns - 1}")))},
                ),
                Event("run_terminal", "end", NOW, {"status": "interrupted"}, {"run_id": "r"}),
            ]
        )
    if inactive is not None:
        events.append(Event("turn_rewrite", "edit", NOW, {"inactive_event_uuids": inactive}))
    store.append_events("one", events)
    store.discard_business_index("one")
    return store


def require_change_token(path: Path) -> None:
    with path.open("rb") as source:
        if file_fingerprint(source) is None:
            pytest.skip("this filesystem cannot certify a reusable history suffix")


def track_scan(monkeypatch: pytest.MonkeyPatch, blocks: list[int] | None = None) -> list[int]:
    ends: list[int] = []
    original = journal.records_reverse

    def observed(
        data: mmap,
        end: int,
        cancel_check: CancelCheck,
        starts: Pattern[bytes] = journal._HISTORY_STARTS,
    ) -> Iterator[tuple[int, int, str | None]]:
        ends.append(end)
        if blocks is None:
            yield from original(data, end, cancel_check, starts)
        else:

            def measured(buffer: mmap, left: int, right: int) -> Iterator[Match[bytes]]:
                blocks.append(right - left)
                return starts.finditer(buffer, left, right)

            pattern = Mock(spec_set=["finditer"])
            pattern.finditer.side_effect = measured
            yield from original(data, end, cancel_check, pattern)

    monkeypatch.setattr(journal, "records_reverse", observed)
    return ends


@pytest.mark.parametrize("controls", [False, True])
def test_consecutive_pages_match_journal_and_skip_the_verified_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, controls: bool
) -> None:
    path = tmp_path / "one.jsonl"
    store = history(
        tmp_path, 200, controls=controls, inactive=["a2", "a130", "u181"] if controls else None
    )
    require_change_token(path)
    version = store._source_version(path)
    before = None
    blocks: list[int] = []
    ends = track_scan(monkeypatch, blocks)
    common = optimized = 0
    original_span = continued_span = 0
    count_reads = 0
    original = journal._event

    def decode(data: mmap, start: int, stop: int) -> Event:
        nonlocal count_reads
        count_reads += 1
        return original(data, start, stop)

    monkeypatch.setattr(journal, "_event", decode)
    for index in range(40):
        count_reads = 0
        blocks.clear()
        expected = journal.read_window(path, version, turn_limit=5, before=before)
        common += count_reads
        original_span += sum(blocks)
        count_reads = 0
        blocks.clear()
        # A fresh store at every boundary also exercises persistence across restart.
        page = JsonlSessionStore(tmp_path).history_window("one", turn_limit=5, before=before)
        optimized += count_reads
        continued_span += sum(blocks)
        assert page == expected
        assert ends[-1] == (version[2] if before is None else int(before.split(":")[1]))
        before = page.history_cursor
        if index < 39:
            assert before is not None
    assert before is None
    assert optimized * 8 < common, (optimized, common)
    assert continued_span * 5 < original_span, (continued_span, original_span)


@pytest.mark.parametrize(
    "uncertainty", ["no-token", "missing-proof", "damaged-proof", "many-ids", "large-id"]
)
def test_no_or_incomplete_proof_rechecks_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uncertainty: str
) -> None:
    ids = (
        [f"absent{i}" for i in range(300)]
        if uncertainty == "many-ids"
        else ["x" * (MAX_BYTES + 1)]
        if uncertainty == "large-id"
        else []
    )
    store = history(tmp_path, 16, inactive=ids)
    path = tmp_path / "one.jsonl"
    if uncertainty == "no-token":
        monkeypatch.setattr(journal, "file_fingerprint", lambda _handle: None)
    else:
        require_change_token(path)
    first = store.history_window("one", turn_limit=5)
    assert first.history_cursor
    if uncertainty in {"damaged-proof", "missing-proof"}:
        with closing(sqlite3.connect(store._business_index.path("one"))) as db, db:
            if uncertainty == "missing-proof":
                db.execute("DROP TABLE chat_tail_frontier")
            else:
                db.execute("UPDATE chat_tail_frontier SET carry=x'00'")
    ends = track_scan(monkeypatch)
    actual = store.history_window("one", turn_limit=5, before=first.history_cursor)
    assert ends == [path.stat().st_size]
    expected = journal.read_window(
        path, store._source_version(path), turn_limit=5, before=first.history_cursor
    )
    assert actual == expected
    if uncertainty == "no-token":
        ends.clear()
        store.history_window("one", turn_limit=5)
        assert ends == [path.stat().st_size]


@pytest.mark.parametrize("first_read", ["older", "latest", "legacy_cache"])
def test_same_length_restored_mtime_refuses_stale_frontier_and_cached_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_read: str
) -> None:
    store = history(tmp_path, 16, controls=True, inactive=["a10"])
    path = tmp_path / "one.jsonl"
    require_change_token(path)
    first = store.history_window("one", turn_limit=5)
    assert first.history_cursor
    if first_read == "legacy_cache":
        with closing(sqlite3.connect(store._business_index.path("one"))) as db, db:
            db.execute("DROP TABLE chat_tail_frontier")
    original_version = store._source_version(path)
    # Simulate the same weak version on Unix too. NTFS Python st_ctime is creation time.
    monkeypatch.setattr(store, "_source_version", lambda _path: original_version)
    stat = path.stat()
    old = path.read_bytes()
    new = old.replace(b'["a10"]', b'["a09"]').replace(b'"answer"', b'"newest"')
    assert old != new and len(new) == len(old)
    with path.open("r+b") as source:
        source.write(new)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    ends = track_scan(monkeypatch)
    if first_read == "latest":
        refreshed = store.history_window("one", turn_limit=5)
        assert refreshed.history_cursor == first.history_cursor
        assert ends == [stat.st_size]
        assert any(e.payload.get("content") == "newest" for e in refreshed.active_events)
    older = store.history_window("one", turn_limit=5, before=first.history_cursor)
    assert ends == (
        [stat.st_size, int(first.history_cursor.split(":")[1])]
        if first_read == "latest"
        else [stat.st_size]
    )
    assert "a10" in {e.uuid for e in older.active_events}
    latest = store.history_window("one", turn_limit=5)
    assert any(e.payload.get("content") == "newest" for e in latest.active_events)
    expected = journal.read_window(path, original_version, turn_limit=5)
    assert (latest.active_events, latest.history_cursor, latest.history_epoch) == (
        expected.active_events,
        expected.history_cursor,
        expected.history_epoch,
    )
    assert latest.recovery is not None and expected.recovery is not None
    assert (
        latest.recovery.source_run_id,
        latest.recovery.root_run_id,
        latest.recovery.user_event.uuid,
    ) == (
        expected.recovery.source_run_id,
        expected.recovery.root_run_id,
        expected.recovery.user_event.uuid,
    )


def test_changed_handle_during_continuation_cannot_publish_an_older_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = history(tmp_path, 20)
    require_change_token(tmp_path / "one.jsonl")
    first = store.history_window("one", turn_limit=5)
    assert first.history_cursor
    calls = 0

    def changing(source: BinaryIO) -> list[int] | None:
        nonlocal calls
        calls += 1
        token = file_fingerprint(source)
        assert token is not None
        return token if calls == 1 else [*token[:-1], token[-1] + 1]

    with monkeypatch.context() as scoped:
        scoped.setattr(journal, "file_fingerprint", changing)
        with pytest.raises(ValueError, match="History changed"):
            store.history_window("one", turn_limit=5, before=first.history_cursor)
    with closing(sqlite3.connect(store._business_index.path("one"))) as db:
        assert db.execute("SELECT floor FROM chat_tail_frontier").fetchone() == (
            int(first.history_cursor.split(":")[1]),
        )


def test_cancellation_keeps_the_previous_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = history(tmp_path, 20)
    require_change_token(tmp_path / "one.jsonl")
    first = store.history_window("one", turn_limit=5)
    assert first.history_cursor
    original = journal._event

    class Stop(Exception):
        pass

    with monkeypatch.context() as local:

        def cancelled(data: mmap, start: int, stop: int) -> Event:
            event = original(data, start, stop)
            if event.uuid == "u12":
                raise Stop()
            return event

        local.setattr(journal, "_event", cancelled)
        with pytest.raises(Stop):
            store.history_window("one", turn_limit=5, before=first.history_cursor)
    ends = track_scan(monkeypatch)
    store.history_window("one", turn_limit=5, before=first.history_cursor)
    assert ends == [int(first.history_cursor.split(":")[1])]
