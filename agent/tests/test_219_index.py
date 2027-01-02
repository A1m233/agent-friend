"""Directory snapshots, bounded delivery and seek-based navigation."""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agent.sessions.navigation import index as directory
from agent.sessions.navigation.index import (
    DirectoryCursorError,
    NavigationCorruptError,
    NavigationIndex,
)
from agent.sessions.store import SessionSummary

NOW = datetime(2026, 12, 31, 23, 59, 59, 998_000, tzinfo=UTC)


def _summary(sid: str, at: int = 0) -> SessionSummary:
    return SessionSummary(sid, f"对话 {sid}", NOW, NOW + timedelta(microseconds=at), "a", "m")


def _put(index: NavigationIndex, item: SessionSummary) -> str | None:
    return index.upsert(item, index.root / f"{item.session_id}.jsonl", None)


def test_directory_binds_identity_to_the_actual_file_and_tracks_pending(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    assert not index.ready()
    journal = tmp_path / "unrelated.jsonl"
    item = _summary("legacy")
    index.mark_pending(item.session_id)
    index.mark_pending(item.session_id)
    assert index.pending() == ["legacy"]
    token = index.upsert(item, journal, [1, 2, 3])
    assert token and not index.pending()
    index.set_ready()
    reopened = NavigationIndex(tmp_path)
    assert reopened.ready()
    assert reopened.watermark() == token
    known = reopened.lookup("legacy")
    assert known and known.path == journal
    assert known.summary == item and known.fingerprint == [1, 2, 3]
    assert reopened.lookup_path(journal) == known
    assert reopened.entries() == [known]
    reopened.mark_pending("legacy")
    assert reopened.upsert(item, journal, [7]) is None
    assert not reopened.pending()
    moved = replace(item, reasoning_preset="high", model="other")
    assert reopened.upsert(moved, journal, [8]) is None
    assert reopened.page(ids=["legacy"]).items == [moved]
    assert reopened.watermark() == token
    assert not reopened.changes(token).items
    with pytest.raises(sqlite3.IntegrityError):
        reopened.upsert(_summary("other"), journal, None)
    assert reopened.page().total == 1 and reopened.lookup("other") is None
    with pytest.raises(ValueError):
        reopened.upsert(item, tmp_path.parent / "unsafe.jsonl", None)
    reopened.mark_pending("legacy")
    with pytest.raises(OSError, match="interrupted"), reopened.bulk():
        assert reopened.remove("legacy")
        assert not reopened.pending()
        assert not reopened.lookup_path(journal)
        raise OSError("interrupted")
    assert index.pending() == ["legacy"] and index.watermark() == token
    assert index.remove("legacy") and not index.pending()
    index.mark_pending("legacy")
    assert index.remove("legacy") is None and not index.pending()
    assert index.changes(token).removed == ["legacy"]
    assert index.page().total == 0


def test_directory_never_copies_management_approvals(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    item = _summary("managed")
    before = index.watermark()
    token = _put(index, replace(item, approval_mode="session_auto", approval_mode_version=17))
    assert token is not None
    assert index.page().items == index.changes(before).items == [item]
    assert _put(index, replace(item, approval_mode="per_request", approval_mode_version=18)) is None
    assert index.watermark() == token
    with closing(sqlite3.connect(index.path)) as db:
        body = db.execute("SELECT body FROM entries").fetchone()[0]
        assert "approval_mode" not in body and "session_auto" not in body
        db.execute("UPDATE entries SET body=json_set(body,'$.approval_mode','session_auto')")
        db.commit()
    with pytest.raises(NavigationCorruptError):
        index.page()


def test_directory_totals_visibility_and_coalesced_delivery(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    base = index.watermark()
    first = replace(_summary("inner", 10), origin_kind="inner_world")
    second = replace(first, session_id="second", created_at=NOW + timedelta(seconds=1))
    scheduled = replace(_summary("timer", 20), origin_kind="scheduled_task")
    assert _put(index, scheduled) is None
    assert index.latest_non_scheduled_id() is None
    assert _put(index, second) is None and _put(index, first) is None
    assert index.oldest_inner_id() == "inner"
    assert index.latest_non_scheduled_id() == "inner"
    assert index.watermark() == base
    assert not index.page(scope="all").items
    assert not index.page(scope="all", ids=["inner", "timer"]).items
    item = _summary("visible")
    newest = replace(item, title="StrAße_中文 %", updated_at=NOW + timedelta(seconds=5))
    archived = replace(newest, archived_at=NOW)
    with index.bulk():
        _put(index, item)
        _put(index, newest)
        _put(index, archived)
        _put(index, _summary("other"))
    assert index.page().total == index.page(scope="archived").total == 1
    assert index.page(scope="all").total == 2
    assert index.latest_non_scheduled_id() == "visible"
    assert index.page(scope="all", q=" STRASSE_中 ").items == [archived]
    assert index.page(scope="all", q="%").items == [archived]
    assert not index.page(scope="active", q="中").items
    assert [row for batch in index.iter_visible() for row in batch] == [archived, _summary("other")]
    changes = index.changes(base)
    assert not changes.reset
    assert changes.items == [archived, _summary("other")] and not changes.removed
    mark = changes.watermark
    assert _put(index, replace(archived, origin_kind="inner_world"))
    assert index.page(scope="archived").total == 0
    assert index.changes(mark).removed == ["visible"]
    assert index.remove("inner") is None
    assert index.oldest_inner_id() == "visible"
    assert _put(index, item)
    assert index.page().total == 2
    assert index.changes(mark).items == [item]
    assert index.changes(mark).removed == []
    assert index.oldest_inner_id() == "second"


def test_exact_title_resolves_normalized_visible_matches_in_one_snapshot(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    archived = replace(_summary("old", 2), title="  ＡＢＣ　Straße  ", archived_at=NOW)
    with index.bulk():
        for origin in ("inner_world", "scheduled_task"):
            _put(index, replace(archived, session_id=origin, origin_kind=origin))
        _put(index, replace(_summary("empty"), title=" "))
        _put(index, replace(_summary("alias"), title="abc strasse [example]"))
        _put(index, archived)
    assert index.exact_title("   ") == []
    assert index.exact_title("abc") == []
    assert index.exact_title("ABC  STRASSE") == [archived]
    assert index.page(q="ABC STRASSE", scope="archived").items == []
    duplicates = [replace(_summary(str(i)), title="abc strasse") for i in range(9)]
    with index.bulk():
        for item in reversed(duplicates):
            _put(index, item)
    assert index.exact_title("abc strasse") == [archived, *duplicates[:4]]
    other_reader = NavigationIndex(tmp_path)
    with index.bulk():
        _put(index, replace(archived, title="New name"))
        index.remove("0")
        assert other_reader.exact_title("abc strasse") == [archived, *duplicates[:4]]
    assert other_reader.exact_title("abc strasse") == duplicates[1:6]
    assert other_reader.exact_title("new name") == [replace(archived, title="New name")]


def test_bidirectional_pages_across_ties_and_identity_filters(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    data = [_summary(f"row-{i:04}", i % 3) for i in range(237)]
    with index.bulk():
        for item in reversed(data):
            _put(index, item)
    expected = sorted(data, key=lambda row: row.updated_at, reverse=True)
    traversed = []
    page = index.page(limit=31)
    assert page.prev_cursor is None
    while True:
        assert page.total == len(data)
        traversed.extend(page.items)
        if page.next_cursor is None:
            break
        prev = page
        page = index.page(limit=31, cursor=prev.next_cursor)
        assert page.prev_cursor
        assert index.page(limit=31, cursor=page.prev_cursor).items == prev.items
    assert traversed == expected
    assert [row for batch in index.iter_visible() for row in batch] == expected
    for limit in (1, 2, 9, 10, 100):
        for position in (0, 5, 116, 234, 236):
            middle = index.page(around_id=expected[position].session_id, limit=limit)
            start = min(max(position - limit // 2, 0), len(data) - limit)
            assert middle.items == expected[start : start + limit]
            assert bool(middle.prev_cursor) == (start > 0)
            assert bool(middle.next_cursor) == (start + limit < len(data))
    assert index.page(ids=[]).items == []
    ids = ["unknown", "row-0018", "row-0018", "row-0019"]
    assert index.page(ids=ids, around_id=ids[-1]).items == [data[19], data[18]]
    selection = index.page(ids=ids, limit=1)
    assert selection.next_cursor
    assert index.page(ids=list(reversed(ids)), cursor=selection.next_cursor).items == [data[18]]
    with pytest.raises(ValueError):
        index.page(ids=ids[:-1], cursor=selection.next_cursor)
    with pytest.raises(ValueError):
        index.page(ids=["same"] * 101)
    with pytest.raises(DirectoryCursorError):
        index.page(ids=ids, around_id="row-0001")


def test_cursor_binds_generation_and_query_not_current_anchor_existence(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    for name in ("a", "b", "c", "d"):
        _put(index, _summary(name))
    start = index.page(limit=2)
    assert start.next_cursor
    index.remove("b")
    _put(index, _summary("new", 80))
    assert index.page(cursor=start.next_cursor).items == [_summary("c"), _summary("d")]
    assert index.changes(start.watermark).removed == ["b"]
    with pytest.raises(ValueError):
        index.page(scope="archived", cursor=start.next_cursor)
    with pytest.raises(ValueError):
        index.page(q="a", cursor=start.next_cursor)
    with pytest.raises(ValueError):
        index.page(cursor=start.next_cursor, around_id="a")
    with pytest.raises(DirectoryCursorError):
        index.page(around_id="b")
    index.remove("new")
    index.remove("a")
    assert index.page(cursor=start.next_cursor).prev_cursor is None
    for invalid in ("", "oops", "e30=", "n" * 9000):
        with pytest.raises(ValueError):
            index.page(cursor=invalid)
    index.set_ready()
    token = index.reset()
    assert not index.ready() and token != start.watermark
    assert index.changes(start.watermark).reset
    with pytest.raises(DirectoryCursorError):
        index.page(cursor=start.next_cursor)


def test_change_gap_and_overflow_require_a_new_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = NavigationIndex(tmp_path)
    monkeypatch.setattr(directory, "_RETENTION", 10)
    monkeypatch.setattr(directory, "_CHANGE_LIMIT", 3)
    old = index.watermark()
    for i in range(4):
        _put(index, _summary(str(i)))
    assert index.changes(old).reset
    old = index.watermark()
    for i in range(10):
        _put(index, _summary("same", i))
    assert index.changes(old).items == [_summary("same", 9)]
    _put(index, _summary("same", 10))
    assert index.changes(old).reset
    with closing(sqlite3.connect(index.path)) as db:
        assert db.execute("SELECT count(*) FROM changes").fetchone()[0] == 10
        db.execute("DELETE FROM changes WHERE serial=10")
        db.commit()
    epoch = old.partition(":")[0]
    for invalid in ("", "?", f"{epoch}:7", f"{epoch}:99", f"{epoch}:-1"):
        assert index.changes(invalid).reset


@pytest.mark.parametrize(
    "damage", ["missing", "overwritten", "table", "payload", "state", "version"]
)
def test_directory_damage_rebuild_is_local_and_explicit(tmp_path: Path, damage: str) -> None:
    source = tmp_path / "test.jsonl"
    source.write_text("original", encoding="utf-8")
    management = tmp_path / "management.sqlite3"
    management.write_bytes(b"authoritative")
    index = NavigationIndex(tmp_path)
    before = _put(index, _summary("test"))
    assert before
    index.set_ready()
    if damage == "missing":
        index.path.unlink()
        assert not index.ready() and index.changes(before).reset
    else:
        if damage == "overwritten":
            index.path.write_bytes(b"not SQLite")
        else:
            with closing(sqlite3.connect(index.path)) as db:
                db.execute(
                    {
                        "table": "DROP TABLE entries",
                        "payload": "UPDATE entries SET body='{}'",
                        "state": "DELETE FROM state",
                        "version": "PRAGMA user_version=200",
                    }[damage]
                )
                db.commit()
        with pytest.raises(NavigationCorruptError):
            index.page()
    index.reset()
    assert not index.ready()
    assert index.changes(before).reset
    assert index.page().items == []
    assert source.read_bytes() == b"original"
    assert management.read_bytes() == b"authoritative"


def test_committed_change_cannot_look_like_deletion_when_a_row_disappears(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    before = index.watermark()
    _put(index, _summary("test"))
    with closing(sqlite3.connect(index.path)) as db:
        db.execute("DELETE FROM entries")
        db.commit()
    with pytest.raises(NavigationCorruptError):
        index.changes(before)
    with pytest.raises(NavigationCorruptError):
        index.page()


def test_independent_writers_publish_distinct_positions_and_atomic_batches(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)

    def write(offset: int) -> str:
        writer = NavigationIndex(tmp_path)
        with writer.bulk():
            for n in range(offset, offset + 15):
                _put(writer, _summary(str(n)))
            return writer.watermark()

    with ThreadPoolExecutor(max_workers=4) as workers:
        marks = list(workers.map(write, (0, 15, 30, 45)))
    assert len(set(marks)) == 4
    assert sorted(int(mark.split(":")[1]) for mark in marks) == [15, 30, 45, 60]
    state = index.page(limit=100)
    assert len(state.items) == state.total == 60
    assert state.watermark in marks
    other = NavigationIndex(tmp_path)
    with index.bulk():
        _put(index, _summary("fresh", 1))
        index.remove("15")
        # Publication and the feed are both invisible until the whole
        # transaction commits, even when reading through another process.
        assert other.page(limit=100) == state
        assert other.changes(state.watermark).items == []
    changes = other.changes(state.watermark)
    assert changes.watermark != state.watermark and not changes.reset
    assert changes.items == [_summary("fresh", 1)]
    assert changes.removed == ["15"]


def test_reopening_while_busy_is_not_treated_as_corruption(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    before = index.watermark()
    with closing(sqlite3.connect(index.path)) as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            index.mark_pending("test")
        db.rollback()
    assert index.watermark() == before
    assert not index.pending()


def test_page_size_choice_is_limited_to_new_databases(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    mark = _put(index, _summary("old"))
    with closing(sqlite3.connect(index.path)) as db:
        assert db.execute("PRAGMA page_size").fetchone()[0] == 2048
        # Simulate a compatible directory created with another page size.
        db.execute("PRAGMA page_size=4096")
        db.execute("VACUUM")
    reopened = NavigationIndex(tmp_path)
    assert reopened.watermark() == mark
    _put(reopened, _summary("new"))
    with reopened.transaction() as db:
        assert db.execute("PRAGMA page_size").fetchone()[0] == 4096
    assert reopened.page().total == 2


def _exit_during_publication(root: Path) -> None:
    index = NavigationIndex(root)
    _put(index, _summary("committed"))
    index.mark_pending("original")
    with index.bulk(), index.transaction() as db:
        # Force uncommitted pages to spill to disk before the process exits.
        db.execute("PRAGMA cache_size=2")
        index.remove("original")
        for i in range(64):
            _put(index, _summary(f"partial-{i}"))
        os._exit(42)


def test_reopening_after_writer_exit_recovers_committed_feed_and_pending(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    mark = _put(index, _summary("original"))
    assert mark
    index.set_ready()
    process = multiprocessing.get_context("spawn").Process(
        target=_exit_during_publication, args=(tmp_path,)
    )
    process.start()
    try:
        process.join(60)
        assert process.exitcode == 42
    finally:
        if process.is_alive():
            process.terminate()
            process.join(10)
        process.close()
    assert index.path.with_name(index.path.name + "-journal").stat().st_size > 2048
    reopened = NavigationIndex(tmp_path)
    assert reopened.ready()
    assert reopened.pending() == ["original"]
    assert reopened.page().items == [_summary("committed"), _summary("original")]
    assert reopened.page().total == 2
    changes = reopened.changes(mark)
    assert changes.items == [_summary("committed")] and not changes.removed and not changes.reset
    assert _put(reopened, _summary("original", 1))
    assert not reopened.pending()
    with reopened.transaction() as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
