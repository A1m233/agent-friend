"""Directory watcher coverage, using temporary roots and no application services."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from pathlib import Path
from queue import Queue
from time import monotonic
from unittest.mock import Mock, call

import pytest
from agent.sessions.metadata import SessionMetadataStore
from agent.sessions.navigation import watcher
from agent.sessions.navigation.watcher import DirectoryWatcher
from watchfiles import Change


def test_batches_are_targeted_and_only_cursor_gaps_require_another_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    metadata = Mock(path=root / "metadata.json", database_path=root / "metadata.json.sqlite3")
    metadata.change_cursor.return_value = ("a", 1)
    metadata.changes_since.side_effect = [
        (("a", 3), ("one", "two")),
        (("a", 3), ()),
        (("b", 1), None),
        (("b", 2), ("three",)),
    ]
    observed: list[object] = []
    feed = DirectoryWatcher(
        root,
        metadata,
        paths=observed.append,
        changed=observed.append,
        invalidate=lambda: observed.append("scan"),
    )

    def batches(directory: Path, **kwargs: object) -> Iterator[set[tuple[Change, str]]]:
        assert directory == root
        assert kwargs["recursive"] is kwargs["force_polling"] is False
        assert kwargs["yield_on_timeout"] is True
        yield {
            (Change.modified, str(root / "a.jsonl")),
            (Change.added, str(root / "a.jsonl")),
            (Change.deleted, str(root / "b.jsonl")),
            (Change.added, str(metadata.path)),
            (Change.modified, str(metadata.database_path)),
        }
        for _ in range(10):
            yield set()
            yield {
                (Change.modified, str(root / ".navigation" / "index.sqlite3")),
                (Change.modified, str(root / "session-revisions.json")),
                (Change.modified, str(root / "metadata.json.lock")),
                (Change.modified, str(root / "metadata.json.sqlite3-journal")),
                (Change.modified, str(root / "a.jsonl.tmp")),
                (Change.modified, str(root / "nested" / "b.jsonl")),
                (Change.modified, str(root.parent / "outside.jsonl")),
            }
        for _ in range(3):
            yield {(Change.modified, str(metadata.database_path))}

    monkeypatch.setattr(watcher, "watch", batches)
    feed._subscribe()
    assert observed == [
        "scan",
        {root / "a.jsonl", root / "b.jsonl"},
        ("one", "two"),
        "scan",
        ("three",),
    ]
    assert metadata.changes_since.call_args_list == [
        call(("a", 1)),
        call(("a", 3)),
        call(("a", 3)),
        call(("b", 1)),
    ]


def test_failed_subscription_rearms_before_rescan_and_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[int] = []
    observed: list[object] = []
    ready = threading.Event()
    attempts = 0

    def batches(
        directory: Path, *, stop_event: threading.Event, **kwargs: object
    ) -> Iterator[set[tuple[Change, str]]]:
        nonlocal attempts
        attempts += 1
        try:
            yield set()
            if attempts == 1:
                raise OSError("native subscription lost")
            yield {(Change.modified, str(directory / "other.jsonl"))}
            ready.set()
            stop_event.wait(5)
        finally:
            closed.append(attempts)

    monkeypatch.setattr(watcher, "watch", batches)
    feed = DirectoryWatcher(
        tmp_path,
        None,
        paths=observed.append,
        changed=observed.append,
        invalidate=lambda: observed.append("scan"),
    )
    try:
        feed.start()
        feed.start()
        assert ready.wait(5)
        assert feed.healthy
    finally:
        feed.close()
        feed.close()
    assert observed == ["scan", "scan", {tmp_path / "other.jsonl"}]
    assert closed == [1, 2]
    assert not feed.healthy
    assert feed._thread is not None and not feed._thread.is_alive()


def test_root_replacement_stops_delivery_from_old_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "sessions"
    root.mkdir()
    paths = Mock()
    invalidate = Mock()
    feed = DirectoryWatcher(root, None, paths=paths, changed=Mock(), invalidate=invalidate)

    def batches(directory: Path, **kwargs: object) -> Iterator[set[tuple[Change, str]]]:
        yield set()
        root.rename(tmp_path / "previous")
        root.mkdir()
        yield {(Change.deleted, str(directory / "stale.jsonl"))}

    monkeypatch.setattr(watcher, "watch", batches)
    feed._subscribe()
    invalidate.assert_called_once()
    paths.assert_not_called()


def test_missing_root_does_not_create_user_data(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    metadata = Mock()
    invalidate = Mock()
    feed = DirectoryWatcher(root, metadata, paths=Mock(), changed=Mock(), invalidate=invalidate)
    feed.start()
    feed.close()
    assert not root.exists()
    assert not feed.healthy
    assert not metadata.mock_calls
    invalidate.assert_not_called()


def test_native_watch_survives_late_root_and_same_size_replacement(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    registered = threading.Event()
    changes: Queue[set[Path]] = Queue()
    feed = DirectoryWatcher(
        root, None, paths=changes.put, changed=Mock(), invalidate=registered.set
    )
    target = root / "imported.jsonl"

    def wait_for_target() -> None:
        deadline = monotonic() + 6
        while True:
            batch = changes.get(timeout=max(0.0, deadline - monotonic()))
            assert batch <= {target}
            if target in batch:
                return

    try:
        feed.start()
        root.mkdir()
        assert registered.wait(6)
        target.write_bytes(b"first")
        wait_for_target()
        previous = target.stat()
        other = root / "incoming.tmp"
        other.write_bytes(b"other")
        os.utime(other, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        other.replace(target)
        wait_for_target()
        target.unlink()
        wait_for_target()
    finally:
        feed.close()
    assert not feed.healthy
    assert feed._thread is not None and not feed._thread.is_alive()


def test_external_management_writes_reconcile_only_the_affected_ids(tmp_path: Path) -> None:
    reader = SessionMetadataStore(tmp_path / "metadata.json")
    writer = SessionMetadataStore(reader.path)
    changes: Queue[tuple[str, ...]] = Queue()
    invalidations: Queue[str] = Queue()
    paths = Mock()
    feed = DirectoryWatcher(
        tmp_path,
        reader,
        paths=paths,
        changed=changes.put,
        invalidate=lambda: invalidations.put("scan"),
    )
    try:
        feed.start()
        assert invalidations.get(timeout=6) == "scan"
        assert not reader.path.exists() and not reader.database_path.exists()
        writer.set_display_title("first", "another process")
        assert changes.get(timeout=6) == ("first",)
        writer.set_display_title("second", "later")
        assert changes.get(timeout=6) == ("second",)
        writer.delete("first")
        assert changes.get(timeout=6) == ("first",)
    finally:
        feed.close()
    paths.assert_not_called()
    assert invalidations.empty() and changes.empty()
