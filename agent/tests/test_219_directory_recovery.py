"""Rebuild the display directory without changing history or approval authority."""

from __future__ import annotations

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event as Signal

import pytest
from agent.sessions import (
    NotifyingSessionStore,
    SessionChangeBroker,
    SessionMetadata,
    SessionPersistError,
    SessionRevisionStore,
    SessionSummary,
)
from agent.sessions import store as store_module
from agent.sessions.navigation.index import DirectoryCursorError

from agent import Event, JsonlSessionStore, Session, SessionManager, SessionMetadataStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _time(second: int) -> datetime:
    return NOW + timedelta(seconds=second)


def _write(path: Path, sid: str, second: int, *, created: int = 0) -> bytes:
    session = Session.new(sid, "default", "test/model", session_id=sid, created_at=_time(created))
    records = [
        session.events[0],
        Event("user_message", f"{sid}-u", _time(second), {"content": "private chat body"}),
        Event("run_terminal", f"{sid}-end", _time(55), {"run_id": "old"}),
    ]
    data = b"".join((event.to_jsonl() + "\n").encode() for event in records)
    path.write_bytes(data)
    return data


def _manager(root: Path) -> SessionManager:
    return SessionManager(
        JsonlSessionStore(root), metadata_store=SessionMetadataStore(root / "metadata.json")
    )


def _unexpected_scan(*args: object, **kwargs: object) -> None:
    pytest.fail("a repaired directory must return to keyed queries")


@pytest.mark.parametrize("damage", ["missing", "truncated", "forged"])
def test_rebuild_changes_epoch_preserving_history_and_authoritative_settings(
    tmp_path: Path, damage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = {sid: _write(tmp_path / f"{sid}.jsonl", sid, i) for i, sid in enumerate("ab", 1)}
    path = tmp_path / "metadata.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": {
                    "a": {
                        "display_title": "旧标题",
                        "archived_at": NOW.isoformat(),
                        "approval_mode": "session_auto",
                        "approval_mode_version": 7,
                    },
                    "b": {"approval_mode": "per_request", "approval_mode_version": 8},
                },
            }
        ),
        encoding="utf-8",
    )
    with closing(_manager(tmp_path)) as manager:
        directory = manager.directory
        assert directory is not None
        initial = directory.page(scope="all", limit=1)
        assert initial.next_cursor
        index_path = directory.index.path
        assert b"private chat body" not in index_path.read_bytes()
        assert b"session_auto" not in index_path.read_bytes()

    if damage == "missing":
        index_path.unlink()
    elif damage == "truncated":
        index_path.write_bytes(b"broken directory")
    else:
        with closing(sqlite3.connect(index_path)) as db:
            body = json.loads(db.execute("SELECT body FROM entries WHERE sid='b'").fetchone()[0])
            body.update(approval_mode="session_auto", approval_mode_version=99)
            db.execute("UPDATE entries SET body=? WHERE sid='b'", (json.dumps(body),))
            db.commit()

    with closing(_manager(tmp_path)) as reopened:
        directory = reopened.directory
        assert directory is not None
        page = directory.page(scope="all")
        assert [(r.session_id, r.title) for r in page.items] == [("b", "b"), ("a", "旧标题")]
        assert directory.changes(initial.watermark).reset
        with pytest.raises(DirectoryCursorError):
            directory.page(scope="all", limit=1, cursor=initial.next_cursor)
        assert SessionMetadataStore(path).load_all() == {
            "a": SessionMetadata("旧标题", NOW, "session_auto", 7),
            "b": SessionMetadata(approval_mode_version=8),
        }
        for sid, original in history.items():
            assert (tmp_path / f"{sid}.jsonl").read_bytes() == original

        monkeypatch.setattr(JsonlSessionStore, "discover_sources", _unexpected_scan)
        assert directory.page(scope="archived").items == [page.items[1]]
        assert directory.page().items == [page.items[0]]
        assert directory.changes(page.watermark).watermark == page.watermark


def test_reconcile_external_rewrite_and_replacement_uses_header_identity(tmp_path: Path) -> None:
    path = tmp_path / "import.jsonl"
    history = _write(path, "old", 3)
    _write(tmp_path / "other.jsonl", "other", 5)
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    metadata.set_display_title("old", "custom")
    with closing(_manager(tmp_path)) as manager:
        directory = manager.directory
        assert directory is not None
        initial = directory.page()
        assert [r.session_id for r in initial.items] == ["other", "old"]
        before = path.stat()
        rewritten = history.replace(b"00:00:03", b"00:00:09")
        assert rewritten != history and len(rewritten) == before.st_size
        with path.open("r+b") as stream:
            stream.write(rewritten)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert path.stat().st_mtime_ns == before.st_mtime_ns
        directory.reconcile()
        changed = directory.changes(initial.watermark)
        assert not changed.reset and not changed.removed
        assert [(r.session_id, r.updated_at, r.title) for r in changed.items] == [
            ("old", _time(9), "custom")
        ]
        assert directory.page().items == [changed.items[0], initial.items[0]]

        replacement = tmp_path / "replacement"
        data = _write(replacement, "new", 2)
        replacement.replace(path)
        directory.reconcile()
        replaced = directory.changes(changed.watermark)
        assert not replaced.reset and replaced.removed == ["old"]
        assert [(r.session_id, r.title) for r in replaced.items] == [("new", "new")]
        assert path.read_bytes() == data
        assert metadata.get("old").display_title == "custom"


@pytest.mark.parametrize("size", [2, 101])
def test_swapping_imported_filenames_keeps_all_sessions(tmp_path: Path, size: int) -> None:
    # A cycle spanning multiple publication batches must also converge in one pass.
    paths = [tmp_path / f"import-{i}.jsonl" for i in range(size)]
    history = [_write(path, str(i), i) for i, path in enumerate(paths)]
    with closing(_manager(tmp_path)) as manager:
        directory = manager.directory
        assert directory is not None
        initial = directory.page()
        assert initial.total == size
        for i, path in enumerate(paths):
            path.write_bytes(history[i - 1])
        directory.reconcile()
        current = directory.page()
        assert current.total == size and current.items == initial.items
        assert not directory.changes(initial.watermark).removed
        assert {row.summary.session_id: row.path for row in directory.index.entries()} == {
            str(i): paths[(i + 1) % size] for i in range(size)
        }


@pytest.mark.parametrize("callback", [False, True])
@pytest.mark.parametrize("reuse", [False, True])
def test_moving_a_file_never_publishes_deletion_of_the_live_session(
    tmp_path: Path, reuse: bool, callback: bool
) -> None:
    paths = {tmp_path / "source.jsonl", tmp_path / "moved.jsonl"}
    # Present the old path first in the watcher's unordered notification batch.
    original, destination = paths
    data = _write(original, "a", 1)
    SessionMetadataStore(tmp_path / "metadata.json").set_display_title("a", "kept")
    with closing(_manager(tmp_path)) as manager:
        directory = manager.directory
        assert directory is not None
        initial = directory.page()
        observed: list[list[str]] = []
        index = directory.index
        directory.set_publisher(lambda _: observed.append(index.changes(initial.watermark).removed))
        original.rename(destination)
        if reuse:
            _write(original, "b", 2)
        if callback:
            directory._paths(paths)
        else:
            directory.reconcile()
        expected = [("b", "b"), ("a", "kept")] if reuse else [("a", "kept")]
        current = directory.page()
        assert [(r.session_id, r.title) for r in current.items] == expected
        moved = index.lookup("a")
        assert moved is not None and moved.path == destination
        assert destination.read_bytes() == data
        assert all("a" not in removed for removed in observed)
        if reuse:
            assert observed
        else:
            assert current.watermark == initial.watermark


@pytest.mark.parametrize("metadata", [False, True])
def test_observer_notifies_local_subscribers_when_peer_already_updated_the_index(
    tmp_path: Path, metadata: bool
) -> None:
    path = tmp_path / "target.jsonl"
    _write(path, "target", 1)
    notices: list[str] = []
    with closing(_manager(tmp_path)) as reader, closing(_manager(tmp_path)) as writer:
        directory, peer = reader.directory, writer.directory
        assert directory is not None and peer is not None
        initial = directory.page()
        assert peer.page() == initial
        directory.set_publisher(notices.append)
        if metadata:
            writer.rename("target", "new")
        else:
            peer.store.append_event("target", Event("user_message", "u", _time(4), {}))
        committed = peer.page()
        assert committed.watermark != initial.watermark
        assert directory.index.page() == committed
        for _ in range(2):
            if metadata:
                directory._changed(("target",))
            else:
                directory._paths({path})
        assert notices == [committed.watermark]
        assert directory.changes(initial.watermark).items == committed.items


def test_a_writer_without_a_local_reader_maintains_existing_shared_directory(
    tmp_path: Path,
) -> None:
    _write(tmp_path / "target.jsonl", "target", 1)
    with closing(_manager(tmp_path)) as reader, closing(_manager(tmp_path)) as writer:
        directory = reader.directory
        assert directory is not None and writer.directory is not None
        initial = directory.page()
        # A CLI writer need not have started a watcher or requested its own page.
        writer.directory.store.append_event("target", Event("user_message", "u", _time(4), {}))
        appended = directory.changes(initial.watermark)
        assert [(r.title, r.updated_at) for r in appended.items] == [("target", _time(4))]
        writer.rename("target", "new")
        delta = directory.changes(appended.watermark)
        assert not delta.reset and not delta.removed
        assert [(r.title, r.updated_at) for r in delta.items] == [("new", _time(4))]
        assert directory.page().items == delta.items


def test_interrupted_initial_inventory_cannot_serve_an_unverified_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "a.jsonl"
    _write(path, "a", 1)
    with closing(_manager(tmp_path)) as manager:
        directory = manager.directory
        assert directory is not None

        def interrupt() -> None:
            raise sqlite3.OperationalError("interrupted before inventory completion")

        monkeypatch.setattr(directory.index, "set_ready", interrupt)
        with pytest.raises(SessionPersistError):
            directory.page()
        assert not directory.index.ready()
        path.unlink()
        _write(tmp_path / "b.jsonl", "b", 2)
        with closing(_manager(tmp_path)) as other:
            assert other.directory is not None
            assert [r.session_id for r in other.directory.page().items] == ["b"]
            assert other.directory.index.ready()


def test_torn_tail_and_unreadable_header_do_not_erase_a_known_row(tmp_path: Path) -> None:
    path = tmp_path / "old.jsonl"
    data = _write(path, "old", 7)
    with closing(_manager(tmp_path)) as manager:
        directory = manager.directory
        assert directory is not None
        initial = directory.page()
        assert initial.items[0].updated_at == _time(7)
        for broken in [
            data + b'{"type":"assistant_message",',
            data + b'{"content":"\xe4\xbd\n',
            b'{"type":"session_meta"',
        ]:
            path.write_bytes(broken)
            directory.reconcile()
            assert directory.page() == initial
            assert path.read_bytes() == broken
        path.unlink()
        directory.reconcile()
        delta = directory.changes(initial.watermark)
        assert not delta.reset and delta.removed == ["old"] and not delta.items
        assert directory.page().items == []


@pytest.mark.parametrize("callback", [False, True])
def test_transient_activity_read_failure_cannot_become_a_verified_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, callback: bool
) -> None:
    path = tmp_path / "target.jsonl"
    _write(path, "target", 1)
    with closing(_manager(tmp_path)) as manager:
        directory = manager.directory
        assert directory is not None
        initial = directory.page()
        data = _write(path, "target", 5)
        failed = False

        def fail(*args: object, **kwargs: object) -> None:
            nonlocal failed
            failed = True
            raise OSError("transient activity read failure")

        with monkeypatch.context() as fault:
            fault.setattr(store_module, "latest_timestamp", fail)
            if callback:
                directory._paths({path})
            else:
                with suppress(OSError, SessionPersistError):
                    directory.reconcile()
            assert failed
        # Watch updates have a known path and must retry without a full scan.
        if callback:
            monkeypatch.setattr(JsonlSessionStore, "discover_sources", _unexpected_scan)
        else:
            directory.reconcile()
        assert directory.page().items[0].updated_at == _time(5)
        assert directory.changes(initial.watermark).items == directory.page().items
        assert path.read_bytes() == data


def test_reused_id_cannot_recover_a_grant_from_the_old_directory(tmp_path: Path) -> None:
    path = tmp_path / "same.jsonl"
    _write(path, "same", 1)
    settings = SessionMetadataStore(tmp_path / "metadata.json")
    state, changed = settings.compare_and_set_approval_mode(
        "same", expected_version=0, mode="session_auto"
    )
    assert changed
    with closing(_manager(tmp_path)) as manager:
        directory = manager.directory
        assert directory is not None
        initial = directory.page()
        assert initial.items[0].created_at == NOW
        replacement = _write(path, "same", 4, created=3)
        directory.reconcile()
        delta = directory.changes(initial.watermark)
        assert not delta.reset and not delta.removed
        assert [(r.session_id, r.created_at) for r in delta.items] == [("same", _time(3))]
        directory.index.path.unlink()
        assert directory.page().items == delta.items
        assert path.read_bytes() == replacement
    current = SessionMetadataStore(settings.path).get("same")
    assert current.approval_mode == "per_request"
    assert current.approval_mode_version > state.version


@pytest.mark.parametrize("restart", [False, True])
def test_durable_append_survives_directory_publication_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: bool
) -> None:
    path = tmp_path / "target.jsonl"
    _write(path, "target", 1)
    message = Event("user_message", "once", _time(4), {"content": "committed"})
    interrupted: list[bytes] = []
    with ExitStack() as managers:
        directory = managers.enter_context(closing(_manager(tmp_path))).directory
        assert directory is not None
        initial = directory.page()
        upsert = directory.index.upsert

        def fail_after_upsert(row: SessionSummary, source: Path, token: list[int] | None) -> None:
            upsert(row, source, token)
            interrupted.append(path.read_bytes())
            raise sqlite3.OperationalError("interrupted before directory commit")

        with monkeypatch.context() as fault:
            fault.setattr(directory.index, "upsert", fail_after_upsert)
            directory.store.append_event("target", message)
            assert interrupted and directory.index.pending() == ["target"]
            assert directory.index.watermark() == initial.watermark
        if restart:
            managers.close()
            directory = managers.enter_context(closing(_manager(tmp_path))).directory
            assert directory is not None
        delta = directory.changes(initial.watermark)
        assert not delta.reset and not delta.removed
        assert [(r.session_id, r.updated_at) for r in delta.items] == [("target", _time(4))]
        assert directory.page().items == delta.items
        assert not directory.index.pending()
        assert directory.changes(delta.watermark).items == []
        assert path.read_bytes() == interrupted[0]
        assert sum(event.uuid == "once" for event in directory.store.load("target").events) == 1


def test_reconcile_cannot_overwrite_a_more_recent_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "target.jsonl", "target", 1)
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    read, resume = Signal(), Signal()
    load = metadata.display_items

    def stale_settings() -> dict[str, SessionMetadata]:
        snapshot = load()
        read.set()
        assert resume.wait(10)
        return snapshot

    with (
        closing(SessionManager(JsonlSessionStore(tmp_path), metadata_store=metadata)) as reader,
        closing(_manager(tmp_path)) as writer,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        directory = reader.directory
        assert directory is not None and writer.directory is not None
        initial = directory.page()
        assert writer.directory.page() == initial
        metadata.set_display_title("target", "intermediate")
        monkeypatch.setattr(metadata, "display_items", stale_settings)
        old_scan = pool.submit(directory.reconcile)
        try:
            assert read.wait(10)
            writer.rename("target", "current")
            committed = writer.directory.page()
            assert committed.items[0].title == "current"
        finally:
            resume.set()
        old_scan.result(timeout=10)
        assert directory.page() == committed
        assert directory.changes(initial.watermark).items == committed.items


def test_missed_directory_notification_does_not_repeat_content_or_management_mutations(
    tmp_path: Path,
) -> None:
    path = tmp_path / "target.jsonl"
    _write(path, "target", 1)
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    revisions = SessionRevisionStore(tmp_path / "session-revisions.json")
    broker = SessionChangeBroker(revisions)
    store = NotifyingSessionStore(JsonlSessionStore(tmp_path), broker)
    notices: list[str] = []

    def disconnected(mark: str) -> None:
        notices.append(mark)
        raise ConnectionError("subscriber disconnected")

    with (
        closing(_manager(tmp_path)) as reader,
        closing(
            SessionManager(store, metadata_store=metadata, session_change_broker=broker)
        ) as writer,
    ):
        directory = reader.directory
        assert directory is not None and writer.directory is not None
        initial = directory.page()
        assert writer.directory.page() == initial
        writer.directory.set_publisher(disconnected)
        store.append_event("target", Event("run_terminal", "maintenance", _time(59), {}))
        assert directory.page() == initial
        assert not notices
        store.append_event("target", Event("assistant_message", "answer", _time(4), {}))
        committed = path.read_bytes()
        writer.rename("target", "new")
        archived = writer.archive("target")
        delta = directory.changes(initial.watermark)
        assert not delta.reset and not delta.removed
        assert notices and notices[-1] == delta.watermark
        assert directory.page().items == []
        assert directory.page(scope="archived").items == delta.items
        (row,) = delta.items
        assert (row.title, row.updated_at, row.archived_at) == (
            "new",
            _time(4),
            archived.archived_at,
        )
        assert directory.changes(initial.watermark) == delta
        assert revisions.current_revision("target") == 4
        assert path.read_bytes() == committed
