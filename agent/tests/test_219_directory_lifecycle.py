"""The list and startup tool checks share discovery, not authorization."""

from __future__ import annotations

import os
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Lock, current_thread
from threading import Event as Signal
from threading import enumerate as live_threads
from typing import BinaryIO
from unittest.mock import patch

import pytest
from agent.sessions import SessionPersistError

from agent import Event, JsonlSessionStore, Session, SessionManager, SessionMetadataStore

NOW = datetime(2026, 2, 3, tzinfo=UTC)


def _seed(root: Path, sid: str) -> None:
    session = Session.new("title", "default", "test/model", session_id=sid, created_at=NOW)
    (root / f"{sid}.jsonl").write_text(session.events[0].to_jsonl() + "\n", encoding="utf-8")


@pytest.mark.skipif(os.name != "nt", reason="Windows first-open contention")
def test_parallel_discovery_is_cold_only_ordered_and_closes_on_error(tmp_path: Path) -> None:
    for index in range(33):
        _seed(tmp_path, f"old-{index}")
    store = JsonlSessionStore(tmp_path)
    baseline = list(store.discover_sources(None))
    gate = Barrier(4, timeout=5)
    lock = Lock()
    workers: set[int | None] = set()
    handles: list[BinaryIO] = []

    def capture(path: Path, session: Session, token: list[int] | None, source: BinaryIO) -> None:
        with lock:
            workers.add(current_thread().ident)
            handles.append(source)
            first = len(handles) <= 4
        if first:
            gate.wait()

    result = list(store.discover_sources(None, capture, cold_inventory=True))
    assert result == baseline and len(handles) == len(baseline) == 33
    assert len(workers - {current_thread().ident}) == 4
    assert all(handle.closed for handle in handles)
    workers.clear()
    assert list(store.discover_sources(None, capture)) == baseline
    assert workers == {current_thread().ident}
    handles.clear()

    def interrupt(path: Path, session: Session, token: list[int] | None, source: BinaryIO) -> None:
        with lock:
            handles.append(source)
        raise SessionPersistError("stopped")

    before = set(live_threads())
    with pytest.raises(SessionPersistError, match="stopped"):
        list(store.discover_sources(None, interrupt, cold_inventory=True))
    assert 1 <= len(handles) <= 8
    assert all(handle.closed for handle in handles)
    assert not any(t.name.startswith("directory-read") for t in set(live_threads()) - before)


def test_subscribed_directory_shares_inventory_and_releases_it_on_close(tmp_path: Path) -> None:
    for sid in ("one", "two"):
        _seed(tmp_path, sid)
    store = JsonlSessionStore(tmp_path)
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    metadata.compare_and_set_approval_mode("two", expected_version=0, mode="session_auto")
    subscribed = Signal()
    with closing(SessionManager(store, metadata_store=metadata)) as manager:
        directory = manager.directory
        assert directory is not None
        with (
            patch.object(store, "discover_sources", wraps=store.discover_sources) as discover,
            patch("agent.sessions.metadata._owner", side_effect=AssertionError("grant read")),
        ):
            directory.start(share_recovery=True)
            sources = list(store.recovery_sources(None))
            assert {item.session_id for item in sources} == {"one", "two"}
            assert directory._sources is None
            initial = directory.page()
            assert len(initial.items) == 2
            assert not list((tmp_path / ".activity").glob("*.json"))
            directory.set_publisher(lambda _: subscribed.set())
            event = Event("user_message", "new", NOW + timedelta(seconds=5), {"content": "ok"})
            with (tmp_path / "one.jsonl").open("a", encoding="utf-8") as external:
                external.write(event.to_jsonl() + "\n")
            assert subscribed.wait(8)
            for _ in range(4):
                change = directory.changes(initial.watermark)
                assert [(r.session_id, r.updated_at) for r in change.items] == [("one", event.ts)]
                assert directory.page().watermark == change.watermark
            assert discover.call_count == 1
        assert metadata.get("two").approval_mode == "session_auto"
    assert not directory.started and not directory._watcher.healthy
    assert store.directory is None


def test_failed_projection_does_not_consume_tool_recovery_sources(tmp_path: Path) -> None:
    _seed(tmp_path, "recover")
    store = JsonlSessionStore(tmp_path)
    with closing(SessionManager(store)) as manager:
        directory = manager.directory
        assert directory is not None
        with (
            patch.object(directory._watcher, "start", side_effect=directory._subscribed.set),
            patch.object(directory.index, "set_ready", side_effect=OSError("disk unavailable")),
        ):
            directory.start(share_recovery=True)
            assert [r.session_id for r in store.recovery_sources(None)] == ["recover"]
            with pytest.raises(SessionPersistError):
                directory.page()
        assert [r.session_id for r in directory.page().items] == ["recover"]


def test_healthy_reopen_can_return_a_page_while_startup_verifies_sources(tmp_path: Path) -> None:
    _seed(tmp_path, "recent")
    with closing(SessionManager(JsonlSessionStore(tmp_path))) as first:
        assert first.directory is not None
        initial = first.directory.page()
    store = JsonlSessionStore(tmp_path)
    with closing(SessionManager(store)) as manager:
        directory = manager.directory
        assert directory is not None
        with (
            patch.object(directory._watcher, "start", side_effect=directory._subscribed.set),
            patch.object(store, "discover_sources", wraps=store.discover_sources) as discover,
        ):
            directory.start(share_recovery=True)
            assert directory.page() == initial
            assert directory.changes(initial.watermark).items == []
            assert not discover.called
            assert [r.session_id for r in store.recovery_sources(None)] == ["recent"]
            assert directory.page() == initial
            discover.assert_called_once()
