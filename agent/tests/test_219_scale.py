"""Fixed-result navigation work, including side effects of a real append.

Count opens and VM steps. An OFFSET or a scan within a timestamp tie
can otherwise look like one page.
"""

from __future__ import annotations

import builtins
import io
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from agent.sessions.changes import SessionChangeBroker, SessionRevisionStore
from agent.sessions.steering import received_input_event
from agent.sessions.store import NotifyingSessionStore

from agent import Event, JsonlSessionStore, Session, SessionManager, SessionMetadataStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)
PAGE = 8


def _id(i: int) -> str:
    return f"thread-{i:05d}"


def _seed(root: Path, size: int) -> None:
    """Keep one archived result and many equally recent active rows."""
    root.mkdir()
    titles: dict[str, dict[str, str]] = {}
    revisions = {}
    for i in range(size + 1):
        sid = _id(i)
        session = Session.new("original", "default", "test/model", session_id=sid, created_at=NOW)
        message = Event("user_message", f"u-{i}", NOW, {"content": "hello"})
        (root / f"{sid}.jsonl").write_text(
            f"{session.events[0].to_jsonl()}\n{message.to_jsonl()}\n", encoding="utf-8"
        )
        titles[sid] = {"display_title": f"title {i}"}
        revisions[sid] = {"revision": 7, "deleted": False}
    titles[_id(size)]["archived_at"] = (NOW + timedelta(days=1)).isoformat()
    for name, records in (("metadata", titles), ("session-revisions", revisions)):
        (root / f"{name}.json").write_text(
            json.dumps({"version": 1, "sessions": records}), encoding="utf-8"
        )


@dataclass
class _Work:
    steps: int = 0
    scans: int = 0
    unrelated_opens: int = 0
    global_writes: int = 0


@contextmanager
def _observe(
    patch: pytest.MonkeyPatch, root: Path, costs: dict[str, int], name: str
) -> Iterator[None]:
    work = _Work()
    connect, scan, listdir, open_file = sqlite3.connect, os.scandir, os.listdir, io.open
    replace = os.replace
    markers = {root / "metadata.json", root / "session-revisions.json"}
    sources = (root.as_uri() + "/", root.as_posix() + "/")

    class CountedConnection(sqlite3.Connection):
        def set_progress_handler(
            self, progress_handler: Callable[[], int | None] | None, n: int
        ) -> None:
            # The receipt reader installs its own cancellation hook after opening.
            ticks = 0

            def step() -> int:
                nonlocal ticks
                work.steps += 1
                ticks += 1
                if progress_handler and n > 0 and ticks % n == 0:
                    return progress_handler() or 0
                return 0

            super().set_progress_handler(step, 1)

    def measured_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        path = str(args[0] if args else kwargs.get("database")).replace("\\", "/")
        if path.startswith(sources):
            kwargs["factory"] = CountedConnection
        db: sqlite3.Connection = connect(*args, **kwargs)
        if isinstance(db, CountedConnection):
            db.set_progress_handler(None, 0)
        return db

    def track_enumeration(path: Any) -> None:
        if isinstance(path, (str, os.PathLike)) and Path(path) == root:
            work.scans += 1

    def measured_scan(path: Any = ".") -> Any:
        track_enumeration(path)
        return scan(path)

    def measured_listdir(path: Any = ".") -> Any:
        track_enumeration(path)
        return listdir(path)

    def measured_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, (str, os.PathLike)):
            path = Path(file)
            if path.parent == root:
                if path.suffix == ".jsonl" and path.stem != _id(0):
                    work.unrelated_opens += 1
                if path in markers and any(c in mode for c in "wax+"):
                    work.global_writes += 1
        return open_file(file, mode, *args, **kwargs)

    def measured_replace(src: Any, dst: Any, **kwargs: Any) -> None:
        if isinstance(dst, (str, os.PathLike)) and Path(dst) in markers:
            work.global_writes += 1
        replace(src, dst, **kwargs)

    with patch.context() as scoped:
        scoped.setattr(os, "scandir", measured_scan)
        scoped.setattr(os, "listdir", measured_listdir)
        scoped.setattr(os, "replace", measured_replace)
        scoped.setattr(io, "open", measured_open)
        scoped.setattr(builtins, "open", measured_open)
        scoped.setattr(sqlite3, "connect", measured_connect)
        yield
    assert not (work.scans or work.unrelated_opens or work.global_writes), (name, work)
    assert work.steps > 0, f"{name}: measurement did not cover SQLite"
    costs[name] = work.steps


def _measure(root: Path, size: int, patch: pytest.MonkeyPatch) -> dict[str, int]:
    _seed(root, size)
    revisions = SessionRevisionStore(root / "session-revisions.json")
    broker = SessionChangeBroker(revisions)
    store = NotifyingSessionStore(JsonlSessionStore(root), broker)
    manager = SessionManager(
        store,
        metadata_store=SessionMetadataStore(root / "metadata.json"),
        session_change_broker=broker,
    )
    costs: dict[str, int] = {}
    sid = _id(0)
    try:
        directory = manager.directory
        assert directory is not None
        # Bootstrap and fetch the cursor for the final page outside the probe.
        assert revisions.current_revision(sid) == 7
        page = directory.page(limit=PAGE)
        for _ in range(size // PAGE - 2):
            assert page.next_cursor
            page = directory.page(limit=PAGE, cursor=page.next_cursor)
        assert page.next_cursor
        with _observe(patch, root, costs, "deep"):
            last = directory.page(limit=PAGE, cursor=page.next_cursor)
            assert [r.session_id for r in last.items] == [_id(i) for i in range(size - PAGE, size)]
            assert last.next_cursor is None
        assert last.prev_cursor
        with _observe(patch, root, costs, "reverse"):
            earlier = directory.page(limit=PAGE, cursor=last.prev_cursor)
            assert earlier.items == page.items
        with _observe(patch, root, costs, "first"):
            first = directory.page(limit=PAGE)
            assert [r.session_id for r in first.items] == [_id(i) for i in range(PAGE)]
        with _observe(patch, root, costs, "around"):
            anchor = _id(size - 4)
            nearby = directory.page(limit=PAGE, around_id=anchor)
            assert len(nearby.items) == PAGE
            assert anchor in {item.session_id for item in nearby.items}
        with _observe(patch, root, costs, "archived"):
            archived = directory.page(scope="archived", limit=PAGE)
            assert [r.session_id for r in archived.items] == [_id(size)]
        with _observe(patch, root, costs, "lookup"):
            filtered = directory.page(ids=[_id(size - 1), "missing"])
            assert [r.session_id for r in filtered.items] == [_id(size - 1)]
        with _observe(patch, root, costs, "exact"):
            assert directory.exact_title("absent") == []
            matched = directory.exact_title(f"title {size - 1}")
            assert [r.session_id for r in matched] == [_id(size - 1)]
        session = Session.new("original", "default", "test/model", session_id=sid, created_at=NOW)
        with _observe(patch, root, costs, "approval"):
            mode = manager.approval_mode_state(session)
            assert (mode.mode, mode.version) == ("per_request", 0)
        assert not store.reader.input_run_exists(sid, "run")
        stamp = NOW + timedelta(minutes=1)
        receipt = received_input_event(
            "new", "run", {"content": "next"}, request_fingerprint="new", source={}, ts=stamp
        )
        with _observe(patch, root, costs, "append"):
            accepted = manager.append_received_input(sid, receipt, expected_created_at=NOW)
            assert revisions.current_revision(sid) == 8
            delta = directory.changes(first.watermark)
            assert not delta.reset and not delta.removed
            assert [(r.session_id, r.updated_at) for r in delta.items] == [(sid, stamp)]
        with _observe(patch, root, costs, "retry"):
            assert manager.append_received_input(sid, receipt, expected_created_at=NOW) == accepted
            assert revisions.current_revision(sid) == 8
            assert directory.changes(delta.watermark).watermark == delta.watermark
        with _observe(patch, root, costs, "rename"):
            manager.rename(sid, "new title")
            assert revisions.current_revision(sid) == 9
            renamed = directory.changes(delta.watermark)
            assert not renamed.reset and not renamed.removed
            assert [(r.session_id, r.title) for r in renamed.items] == [(sid, "new title")]
        with _observe(patch, root, costs, "empty"):
            empty = directory.changes(renamed.watermark)
            assert not empty.reset and not empty.items and not empty.removed
    finally:
        manager.close()
    return costs


def test_directory_cost_follows_changed_rows_and_page_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    small = _measure(tmp_path / "small", 24, monkeypatch)
    large = _measure(tmp_path / "large", 504, monkeypatch)
    # Allow a deeper B-tree, not a skipped scan of the first 480 records.
    for operation, cost in small.items():
        assert large[operation] <= cost + 300, (operation, small, large)
