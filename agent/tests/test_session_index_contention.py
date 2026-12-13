"""Read the business index under real SQLite contention and increasing run history."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent.sessions import query
from agent.sessions.business_index import reads
from agent.sessions.errors import SessionIndexBusyError

from agent import Event, JsonlSessionStore, Session


def indexed(root: Path) -> JsonlSessionStore:
    store = JsonlSessionStore(root)
    store.create(Session.new("Indexed", "default", "test/model", session_id="one"))
    store.append_event("one", Event("user_message", "u", datetime.now(UTC), {"content": "one"}))
    assert store.reader.event("one", "u") is not None
    return store


def unexpected_scan(*args: object, **kwargs: object) -> None:
    pytest.fail("a healthy index must survive temporary contention")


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
    from concurrent.futures import ThreadPoolExecutor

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
