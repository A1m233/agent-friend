"""Read the business index under real SQLite contention and increasing run history."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as Signal
from typing import Any
from unittest.mock import Mock

import pytest
from agent.sessions import query
from agent.sessions import store as store_module
from agent.sessions.business_index import reads
from agent.sessions.errors import SessionIndexBusyError, SessionPersistError
from agent.sessions.query import CancelCheck

from agent import Event, JsonlSessionStore, Session


def indexed(root: Path) -> JsonlSessionStore:
    store = JsonlSessionStore(root)
    store.create(Session.new("Indexed", "default", "test/model", session_id="one"))
    store.append_event("one", Event("user_message", "u", datetime.now(UTC), {"content": "one"}))
    assert store.reader.event("one", "u") is not None
    return store


def unexpected_scan(*args: object, **kwargs: object) -> None:
    pytest.fail("a healthy index must survive temporary contention")


@pytest.mark.parametrize("skip_publication", [False, True])
def test_receipt_waits_for_local_publication_without_holding_build_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, skip_publication: bool
) -> None:
    store = indexed(tmp_path)
    index, builds = store._business_index, store._business_builds
    publish, wait = index.advance, builds.wait_for_publication
    writing, waiting, release = Signal(), Signal(), Signal()
    recall_started, finish_recall = Signal(), Signal()
    row = Event("run_started", "start", datetime.now(UTC), {"run_id": "next"})

    def pause_publication(*args: Any, **kwargs: Any) -> None:
        if not writing.is_set():
            writing.set()
            assert release.wait(5)
            if skip_publication:
                return
        publish(*args, **kwargs)

    def wait_for_write(ready: Signal, deadline: float, check: CancelCheck) -> None:
        waiting.set()
        wait(ready, deadline, check)

    def slow_recall(*args: Any, **kwargs: Any) -> None:
        recall_started.set()
        assert finish_recall.wait(5)

    def receipt() -> str | None:
        with store.reader.input_snapshot("one") as read:
            return read.last_journal_id()

    monkeypatch.setattr(store_module, "_RECEIPT_PUBLICATION_WAIT", 5)
    monkeypatch.setattr(query, "_RECEIPT_BUILD_WAIT", 0)
    monkeypatch.setattr(index, "advance", pause_publication)
    monkeypatch.setattr(store._recall_index, "advance", slow_recall)
    monkeypatch.setattr(builds, "wait_for_publication", wait_for_write)
    monkeypatch.setattr(index, "rebuild_receipts", unexpected_scan)
    with ThreadPoolExecutor(2) as pool:
        writer = pool.submit(store.append_event, "one", row)
        try:
            assert writing.wait(5)
            lookup = pool.submit(receipt)
            assert waiting.wait(5)
            with (
                store._query_cache.building("one", None, inputs_only=True),
                index.building("one", timeout=0),
            ):
                assert not lookup.done()
            release.set()
            assert recall_started.wait(5)
            assert lookup.result(3) == row.uuid
            assert builds.pending_publication("one") is None
            assert not writer.done()
        finally:
            release.set()
            finish_recall.set()
        writer.result(5)
        assert lookup.result(5) == row.uuid
    assert builds.pending_publication("one") is None


def test_receipt_checks_latest_version_even_when_an_overlapping_append_is_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = indexed(tmp_path)
    builds = store._business_builds
    wait = builds.wait_for_publication
    published: list[str] = []

    def advance_before_timeout(ready: Signal, deadline: float, check: CancelCheck) -> None:
        store.append_event("one", Event("user_message", "u3", datetime.now(UTC), {}))
        assert store._business_index.catch_up(
            "one", store.reader.version("one"), store._path("one")
        )
        assert not ready.is_set()
        published.append("u3")
        wait(ready, deadline, check)

    monkeypatch.setattr(store_module, "_RECEIPT_PUBLICATION_WAIT", 0)
    monkeypatch.setattr(builds, "wait_for_publication", advance_before_timeout)
    monkeypatch.setattr(store._business_index, "rebuild_receipts", unexpected_scan)
    with builds.publishing("one"):
        with monkeypatch.context() as miss:
            miss.setattr(store._business_index, "advance", Mock())
            store.append_event("one", Event("user_message", "u2", datetime.now(UTC), {}))
        with store.reader.input_snapshot("one") as read:
            assert read.last_journal_id() == "u3"
    assert published == ["u3"]


def test_publication_never_blocks_a_hit_another_session_or_a_second_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = indexed(tmp_path)
    store.create(Session.new("Other", "default", "test/model", session_id="other"))
    store.discard_business_index("other")
    builds = store._business_builds
    monkeypatch.setattr(builds, "wait_for_publication", unexpected_scan)
    with ThreadPoolExecutor(1) as pool, builds.publishing("one"):
        pending = builds.pending_publication("one")
        assert pending is not None
        with store.reader.input_snapshot("one") as hit:
            assert hit.last_journal_id() == "u"
        with store.reader.input_snapshot("other") as cold:
            assert cold.last_journal_id() == "other"
        event = Event("user_message", "u2", datetime.now(UTC), {"content": "two"})
        pool.submit(store.append_event, "one", event).result(5)
        assert not pending.is_set()
    assert pending.is_set() and builds.pending_publication("one") is None


def test_publication_timeout_cancellation_and_failed_append_leave_no_stale_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = indexed(tmp_path)
    store.discard_business_index("one")
    builds = store._business_builds
    with builds.publishing("one"), monkeypatch.context() as busy:
        busy.setattr(store_module, "_RECEIPT_PUBLICATION_WAIT", 0)
        busy.setattr(store._business_index, "rebuild_receipts", unexpected_scan)
        with pytest.raises(SessionIndexBusyError), store.reader.input_snapshot("one"):
            pytest.fail("an unconfirmed write was exposed")

        def cancel() -> None:
            raise RuntimeError("cancel")

        pending = builds.pending_publication("one")
        assert pending is not None
        with pytest.raises(RuntimeError, match="cancel"):
            builds.wait_for_publication(pending, 0, cancel)
    invalid = Event("turn_rewrite", "bad", datetime.now(UTC), {"replacement_user_uuid": "missing"})
    with pytest.raises(SessionPersistError):
        store.append_event("one", invalid)
    assert builds.pending_publication("one") is None
    with store.reader.input_snapshot("one") as fresh:
        assert fresh.last_journal_id() == "u"


def test_receipt_builder_timeout_does_not_cancel_the_validator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    store.create(Session.new("Indexed", "default", "test/model", session_id="one"))
    store.discard_business_index("one")
    monkeypatch.setattr(query, "_RECEIPT_BUILD_WAIT", 0)
    with store._query_cache.building("one", None, inputs_only=True):
        for _ in range(2):
            with pytest.raises(SessionIndexBusyError):
                store.reader.input_run_exists("one", "new")
        with store._query_cache.building("one", None):
            pass
    assert not store.reader.input_run_exists("one", "new")


@pytest.mark.parametrize("stage", ["version", "snapshot", "page", "messages"])
@pytest.mark.parametrize("release", [False, True], ids=["persistent-lock", "short-lock"])
def test_reader_keeps_healthy_index_during_sqlite_contention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str, release: bool
) -> None:
    store = indexed(tmp_path)
    index = store._business_index
    path = index.path("one")
    monkeypatch.setattr(store, "discard_business_index", unexpected_scan)
    monkeypatch.setattr(store, "iter_events", unexpected_scan)
    # EXCLUSIVE in rollback-journal mode makes other connections return real SQLITE_BUSY.
    with closing(sqlite3.connect(path, timeout=0)) as blocker:
        assert blocker.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        if stage == "version":
            blocker.execute("BEGIN EXCLUSIVE")
        else:
            original = index.matches
            acquired = False

            def after_probe(*args: object, **kwargs: object) -> bool:
                nonlocal acquired
                matched = original(*args, **kwargs)  # type: ignore[arg-type]
                if not acquired:
                    assert matched
                    blocker.execute("BEGIN EXCLUSIVE")
                    acquired = True
                return matched

            monkeypatch.setattr(index, "matches", after_probe)

        waits: list[float] = []

        def on_contention(seconds: float) -> None:
            waits.append(seconds)
            if release:
                blocker.rollback()

        monkeypatch.setattr(reads, "sleep", on_contention)
        operations: dict[str, Callable[[], object]] = {
            "version": lambda: store.reader.event("one", "u"),
            "snapshot": lambda: store.reader.event("one", "u"),
            "page": lambda: store.query_page("one", turn_limit=1),
            "messages": lambda: store.query_messages("one", limit=1),
        }
        if release:
            assert operations[stage]() is not None
            assert len(waits) == 1
        else:
            with pytest.raises(SessionIndexBusyError) as error:
                operations[stage]()
            assert isinstance(error.value.__cause__, sqlite3.OperationalError)
            assert 0 < sum(waits) < 1
            blocker.rollback()
            assert operations[stage]() is not None


@pytest.mark.parametrize("stage", ["read_execution", "database"])
def test_busy_first_pragma_retries_before_consuming_any_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    store = indexed(tmp_path)
    index = store._business_index
    version = store.reader.version("one")
    attempts: list[float] = []
    with closing(sqlite3.connect(index.path("one"), timeout=0)) as blocker:
        assert blocker.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        blocker.execute("BEGIN EXCLUSIVE")

        def release(seconds: float) -> None:
            attempts.append(seconds)
            blocker.rollback()

        monkeypatch.setattr(reads, "sleep", release)
        if stage == "read_execution":
            restored = index.read_execution("one", version)
            assert restored is not None and restored.events[-1].uuid == "u"
        else:
            with index.database("one") as db:
                assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert len(attempts) == 1


@pytest.mark.parametrize("cancel", [False, True])
def test_wal_recovery_wait_respects_cancellation_and_bounds(
    monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    busy = sqlite3.OperationalError("WAL recovery")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY_RECOVERY
    db = Mock(spec=sqlite3.Connection)
    db.execute.side_effect = busy
    waits: list[float] = []
    monkeypatch.setattr(reads, "sleep", waits.append)

    def check() -> None:
        if cancel and waits:
            raise RuntimeError("cancel")

    with pytest.raises(RuntimeError if cancel else sqlite3.OperationalError):
        reads.opening_pragma(db, "PRAGMA user_version", check)
    assert 0 < sum(waits) < 0.1
    if cancel:
        assert db.execute.call_count == 1


def test_opening_pragma_does_not_retry_snapshot_conflicts() -> None:
    error = sqlite3.OperationalError("snapshot conflict")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY_SNAPSHOT
    db = Mock(spec=sqlite3.Connection)
    db.execute.side_effect = error
    with pytest.raises(sqlite3.OperationalError):
        reads.opening_pragma(db, "PRAGMA user_version", None)
    assert db.execute.call_count == 1


def test_snapshot_never_replays_a_caller_after_yield(tmp_path: Path) -> None:
    store = indexed(tmp_path)
    calls = 0
    with pytest.raises(ValueError, match="history_changed"), store.reader.snapshot("one") as read:
        calls += 1
        store.append_event("one", Event("user_message", "later", datetime.now(UTC), {}))
        assert read.event("later") is None
    assert calls == 1


@pytest.mark.parametrize("owner", ["builder", "maintenance"])
def test_stale_index_does_not_wait_for_an_unrelated_long_maintenance_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str
) -> None:
    store = indexed(tmp_path)
    index = store._business_index
    with closing(sqlite3.connect(index.path("one"))) as db, db:
        db.execute("UPDATE state SET version='[]' WHERE id=1")
    lock = index.building("one") if owner == "builder" else index.database("one")
    with ThreadPoolExecutor(1) as pool, lock, monkeypatch.context() as m:
        m.setattr(store, "iter_events", unexpected_scan)
        m.setattr(store, "discard_business_index", unexpected_scan)
        pending = pool.submit(store.reader.event, "one", "u")
        with pytest.raises(SessionIndexBusyError):
            pending.result(timeout=5)
    assert store.reader.event("one", "u") is not None


def test_shared_cache_locked_read_is_retried_without_replaying_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # SQLite reports SQLITE_LOCKED_SHAREDCACHE rather than SQLITE_BUSY for a table lock.
    url = (tmp_path / "shared.sqlite").as_uri() + "?cache=shared"
    with closing(sqlite3.connect(url, uri=True)) as writer:
        writer.execute("CREATE TABLE evidence (value INTEGER)")
        writer.execute("INSERT INTO evidence VALUES (1)")
        errors: list[int] = []

        def read_count() -> int:
            try:
                with closing(sqlite3.connect(url, uri=True)) as reader:
                    return int(reader.execute("SELECT COUNT(*) FROM evidence").fetchone()[0])
            except sqlite3.Error as exc:
                errors.append(exc.sqlite_errorcode)
                raise

        monkeypatch.setattr(reads, "sleep", lambda seconds: writer.commit())
        assert reads.retry_index_read(read_count, None) == 1
        assert len(errors) == 1 and (errors[0] & 0xFF) == sqlite3.SQLITE_LOCKED


def test_run_lookup_cost_is_bounded_including_rewritten_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = indexed(tmp_path)
    now = datetime.now(UTC)
    terminal = Event("run_terminal", "old", now, {}, {"run_id": "old-run"})
    store.append_events(
        "one",
        [
            terminal,
            Event("turn_rewrite", "edit", now, {"inactive_event_uuids": ["old"]}),
        ],
    )

    def add_runs(start: int, stop: int) -> None:
        store.append_events(
            "one",
            [
                Event("run_terminal", f"t{i}", now, {}, {"run_id": f"r{i}"})
                for i in range(start, stop)
            ],
        )

    def measure() -> int:
        steps = 0

        def progress() -> int:
            nonlocal steps
            steps += 1
            return 0

        with store.reader.snapshot("one") as read:
            read._db.set_progress_handler(progress, 1)
            query = ("user_input_received", "run_terminal")
            assert read.latest(*query, active=False, run_id="new-run") is None
            assert read.latest(*query, active=False, run_id="old-run") == terminal
            assert read.latest(*query, run_id="old-run") is None
        return steps

    add_runs(0, 10)
    before = measure()
    add_runs(10, 1000)
    # A v5 installation has current event rows but lacks the cross-history run lookup.
    with closing(sqlite3.connect(store._business_index.path("one"))) as db, db:
        db.execute("DROP INDEX run_all_order")
        db.execute("PRAGMA user_version=5")
    store = JsonlSessionStore(tmp_path)
    monkeypatch.setattr(store, "iter_events", unexpected_scan)
    after = measure()
    assert after <= before + 20, (before, after)
    with closing(sqlite3.connect(store._business_index.path("one"))) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (7,)
