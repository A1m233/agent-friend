"""Scoped input reads use journal position, activity and run ownership independently."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event as Signal
from typing import Any

import pytest
from agent.sessions import store as store_module
from agent.sessions.errors import SessionHistoryChanged
from agent.sessions.events import EventType
from agent.sessions.reading.snapshot import SessionRead
from agent.sessions.steering import applied_input_event, received_input_event

from agent import Event, JsonlSessionStore, Session, SessionCorruptError, SessionPersistError

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path) -> JsonlSessionStore:
    history = JsonlSessionStore(tmp_path)
    history.create(Session.new("Inputs", "default", "test/model", session_id="one"))
    return history


def receipt(uid: str, run: str, ts: datetime = NOW) -> Event:
    return received_input_event(
        uid, run, {"content": uid}, request_fingerprint=uid, source={}, ts=ts
    )


@pytest.mark.parametrize("case", ["clean", "external", "missing-newline", "bad-rollout"])
def test_cold_receipt_build_follows_concurrent_appends_once(
    store: JsonlSessionStore, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    store.append_event("one", receipt("first", "start"))
    store.discard_business_index("one")
    if case == "missing-newline":
        path = store.base_dir / "one.jsonl"
        path.write_bytes(path.read_bytes().removesuffix(b"\n"))
    entered, release = Signal(), Signal()
    scans: list[str] = []
    original = store.iter_events

    def pause(sid: str, *args: Any, **kwargs: Any) -> Iterator[Event]:
        scans.append(sid)
        for event in original(sid, *args, **kwargs):
            if event.uuid == "one":
                entered.set()
                assert release.wait(10)
            yield event

    monkeypatch.setattr(store, "iter_events", pause)
    second = receipt("第二条", "next")
    checkpoint = applied_input_event("next", 1, [second.uuid], ts=NOW)
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(store.reader.input_run_exists, "one", "next")
        try:
            assert entered.wait(5)
            if case == "external":
                JsonlSessionStore(store.base_dir).append_event("one", receipt("unseen", "other"))
            elif case == "bad-rollout":
                store.append_event("one", Event("rollout_value", "invalid", NOW, {}))
            store.append_events(
                "one",
                [Event("rollout_segment", "segment", NOW, {"details": "长" * 500}), second],
            )
            store.append_event("one", checkpoint)
        finally:
            release.set()
        if case != "clean":
            with pytest.raises(
                SessionCorruptError if case == "bad-rollout" else SessionHistoryChanged
            ):
                pending.result(timeout=10)
            assert not store._business_index.matches(
                "one", store.reader.version("one"), inputs_only=True
            )
            return
        assert pending.result(timeout=10)
    with store.reader.input_snapshot("one") as read:
        assert read.source_version == store.reader.version("one")
        assert read.event(second.uuid) == second
        assert read.event(checkpoint.uuid) == checkpoint
        assert read.applied_checkpoint_id(second.uuid) == checkpoint.uuid
        assert read.last_journal_id() == checkpoint.uuid
    assert scans == ["one"]


def test_receipt_run_lookup_matches_full_index_for_non_string_ids(store: JsonlSessionStore) -> None:
    store.append_event("one", Event("run_terminal", "number", NOW, {}, {"run_id": 123}))
    store.discard_business_index("one")
    assert not store.reader.input_run_exists("one", "123")
    store.append_event("one", Event("run_terminal", "boolean", NOW, {}, {"run_id": True}))
    assert not store.reader.input_run_exists("one", "1")
    with store.reader.snapshot("one") as read:
        for run_id in ("123", "1"):
            assert read.latest("run_terminal", run_id=run_id, active=False) is None


def test_cold_receipt_index_preserves_original_and_active_facts(
    store: JsonlSessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = received_input_event(
        "original",
        "old",
        {"content": "早上好"},
        request_fingerprint="stamp",
        source={"platform_message_keys": ["qq:1"]},
        ts=NOW,
    )
    applied = applied_input_event("old", 1, ["original"])
    rewrite = Event(
        "turn_rewrite", "edit", NOW, {"inactive_event_uuids": ["original", applied.uuid]}
    )
    store.append_events("one", [original, applied, rewrite, receipt("next", "run")])
    store.discard_business_index("one")
    path = store.base_dir / "one.jsonl"
    path.write_bytes(b"\r\n\r\n".join(path.read_bytes().splitlines()) + b"\r\n")
    with store.reader.input_snapshot("one") as read:
        assert read.event("original") is None
        assert read.event("original", active=False) == original
        assert read.received_input_by_source("qq:1") == original
        assert read.applied_checkpoint_id("original") is None
        assert read.latest("user_input_received", run_id="old") is None
        assert read.last_journal_id() == "next"
    assert store.reader.input_run_exists("one", "old")
    assert not store.reader.input_run_exists("one", "missing")
    assert not store._business_index.matches("one", store.reader.version("one"))
    latest = applied_input_event("run", 1, ["next"])
    internal = Event("rollout_segment", "internal", NOW, {})
    store.append_events("one", [latest, internal])
    fresh = JsonlSessionStore(store.base_dir)
    with monkeypatch.context() as patch:

        def forbidden(*args: object, **kwargs: object) -> None:
            pytest.fail("receipt-only reads rebuilt an unchanged prefix")

        patch.setattr(fresh, "iter_events", forbidden)
        with fresh.reader.input_snapshot("one") as read:
            assert read.last_journal_id() == "internal"
            assert read.event("internal", active=False) is None
            assert read.applied_checkpoint_id("next") == latest.uuid
            assert read.event("next") == receipt("next", "run")
    # An ordinary read still builds its own complete, independently valid projection.
    assert fresh.reader.event("one", "next") == receipt("next", "run")
    assert store._business_index.matches("one", store.reader.version("one"))


@pytest.mark.parametrize("duplicate", ["uuid", "source"])
def test_cold_receipts_reject_ambiguous_journal(store: JsonlSessionStore, duplicate: str) -> None:
    store.discard_business_index("one")
    with (store.base_dir / "one.jsonl").open("ab") as out:
        for i in range(2):
            event = received_input_event(
                "same" if duplicate == "uuid" else str(i),
                "run",
                {"content": str(i)},
                request_fingerprint=str(i),
                source={"platform_message_keys": ["same" if duplicate == "source" else str(i)]},
            )
            out.write(event.to_jsonl().encode() + b"\n")
    with pytest.raises(SessionPersistError), store.reader.input_snapshot("one"):
        pytest.fail("ambiguous input history was certified")


def test_receipt_prefix_is_not_reused_after_damage_or_replacement(store: JsonlSessionStore) -> None:
    store.discard_business_index("one")
    path = store.base_dir / "one.jsonl"
    store.append_event("one", receipt("before", "run"))
    assert store.reader.input_run_exists("one", "run")
    with path.open("ab") as out:
        out.write(b"broken\n" + receipt("later", "run").to_jsonl().encode() + b"\nbroken")
    with pytest.raises(SessionCorruptError):
        store.reader.input_run_exists("one", "run")
    path.write_bytes(
        Session.new("new", "default", "test/model", session_id="one").events[0].to_jsonl().encode()
        + b"\n"
    )
    assert not store.reader.input_run_exists("one", "run")


def test_input_queries_track_edits_and_journal_order(store: JsonlSessionStore) -> None:
    legacy = Event("user_message", "legacy", NOW + timedelta(days=1), {"content": "old"})
    first = receipt("first", "target")
    second = receipt("second", "target", NOW - timedelta(days=1))
    cp1 = applied_input_event("target", 1, ["first"], ts=NOW)
    cp2 = applied_input_event("target", 2, ["second"], ts=NOW)
    store.append_events("one", [legacy, first, cp1, receipt("foreign", "other"), second, cp2])
    with store.reader.snapshot("one") as read:
        assert read.latest_editable_input() == second
        assert read.latest_human_input_at() == second.ts
        assert list(read.run_events("target", "input_applied")) == [cp1, cp2]
        assert list(read.run_events("target", "user_input_received", reverse=True)) == [
            second,
            first,
        ]
        before = read.cost.rows
        assert next(read.run_events("target", "input_applied", reverse=True)) == cp2
        assert read.cost.rows == before + 1
    store.append_event(
        "one",
        Event(
            "turn_rewrite", "edit", NOW, {"inactive_event_uuids": ["second", cp2.uuid, "foreign"]}
        ),
    )
    with store.reader.snapshot("one") as read:
        assert read.latest_editable_input() == first
        assert read.latest_human_input_at() == NOW
        assert list(read.run_events("target", "user_input_received")) == [first]
        assert list(read.run_events("target", "input_applied")) == [cp1]
        assert list(read.run_events("other", "user_input_received")) == []


@pytest.mark.parametrize(
    ("request_source", "human"),
    [
        (None, True),
        ({}, True),
        ({"kind": None}, True),
        ("legacy", True),
        ({"kind": ""}, False),
        ({"kind": False}, False),
        ({"kind": "scheduled_task"}, False),
    ],
)
def test_latest_human_preserves_legacy_source_classification(
    store: JsonlSessionStore, request_source: object, human: bool
) -> None:
    store.append_event(
        "one", Event("user_message", "legacy", NOW, {"request_source": request_source})
    )
    with store.reader.snapshot("one") as read:
        assert read.latest_human_input_at() == (NOW if human else None)


@pytest.mark.parametrize("kind", ["user_message", "user_input_received", "assistant_message"])
def test_dialog_existence_includes_inactive_messages_without_materializing_them(
    store: JsonlSessionStore, kind: EventType
) -> None:
    store.append_event("one", Event("system_trigger", "system", NOW, {}))
    with store.reader.snapshot("one") as read:
        assert not read.has_dialog_history()
    row = receipt("msg", "run") if kind == "user_input_received" else Event(kind, "msg", NOW, {})
    store.append_events(
        "one", [row, Event("turn_rewrite", "edit", NOW, {"inactive_event_uuids": ["msg"]})]
    )
    with store.reader.snapshot("one") as read:
        assert read.has_dialog_history()
        assert read.latest_human_input_at() is None
        assert read.cost.body_chars == 0


def measured_steps(read: SessionRead, operation: Callable[[], object]) -> tuple[object, int]:
    steps = 0

    def progress() -> int:
        nonlocal steps
        steps += 1
        return 0

    read._db.set_progress_handler(progress, 1)
    try:
        return operation(), steps
    finally:
        read._db.set_progress_handler(None, 0)


@pytest.mark.parametrize("kind", ["user_message", "user_input_received"])
def test_input_queries_skip_same_kind_and_same_run_interference(
    store: JsonlSessionStore, kind: EventType
) -> None:
    def message_event(uid: str, run_id: str, *, scheduled: bool = False) -> Event:
        payload: dict[str, object] = {"content": uid}
        ts = NOW
        if scheduled:
            ts += timedelta(days=1)
            payload["request_source"] = {"kind": "scheduled_task"}
        if kind == "user_input_received":
            return received_input_event(
                uid, run_id, payload, request_fingerprint=uid, source={}, ts=ts
            )
        return Event(kind, uid, ts, payload, {"run_id": run_id})

    message = message_event("task", "target")
    store.append_event("one", message)

    def costs(start: int, stop: int) -> tuple[int, ...]:
        noise: list[Event] = []
        for i in range(start, stop):
            noise.append(Event("run_terminal", f"t{i}", NOW, {}, {"run_id": "target"}))
            noise.append(message_event(f"s{i}", "other", scheduled=True))
        store.append_events("one", noise)
        with store.reader.snapshot("one") as read:
            latest, human_cost = measured_steps(read, read.latest_human_input_at)
            events, run_cost = measured_steps(read, lambda: list(read.run_events("target", kind)))
            absent, miss_cost = measured_steps(
                read, lambda: list(read.run_events("other", "run_terminal"))
            )
            first, first_cost = measured_steps(
                read, lambda: next(read.run_events("target", "run_terminal")).uuid
            )
            last, last_cost = measured_steps(
                read, lambda: next(read.run_events("target", "run_terminal", reverse=True)).uuid
            )
            assert (latest, events, absent) == (NOW, [message], [])
            assert (first, last) == ("t0", f"t{stop - 1}")
            return human_cost, run_cost, miss_cost, first_cost, last_cost

    small, large = costs(0, 10), costs(10, 1000)
    assert all(last <= first + 20 for first, last in zip(small, large, strict=True)), (small, large)


@pytest.mark.parametrize("dialog", [None, "user_message", "user_input_received"])
def test_dialog_existence_and_edit_target_skip_internal_history(
    store: JsonlSessionStore, dialog: EventType | None
) -> None:
    target = None
    if dialog is not None:
        target = (
            receipt("msg", "target")
            if dialog == "user_input_received"
            else Event(dialog, "msg", NOW, {})
        )
        store.append_event("one", target)

    def costs(start: int, stop: int) -> tuple[int, int]:
        store.append_events(
            "one", [Event("run_terminal", f"t{i}", NOW, {}) for i in range(start, stop)]
        )
        with store.reader.snapshot("one") as read:
            exists, dialog_steps = measured_steps(read, read.has_dialog_history)
            latest, edit_steps = measured_steps(read, read.latest_editable_input)
            assert exists is (target is not None)
            assert latest == target
            return dialog_steps, edit_steps

    small, large = costs(0, 10), costs(10, 1000)
    assert all(last <= first + 20 for first, last in zip(small, large, strict=True)), (small, large)


@pytest.mark.parametrize("version", [5, 6, 7])
def test_healthy_older_indexes_upgrade_using_projected_rows(
    store: JsonlSessionStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    first = receipt("first", "target")
    legacy = Event("user_message", "legacy", NOW, {"content": "old"})
    answer = Event("assistant_message", "answer", NOW, {"content": "answer"})
    store.append_events("one", [legacy, answer, first])
    assert store.reader.event("one", first.uuid) == first
    cursor = store.history_window("one", turn_limit=1)
    assert cursor.history_cursor is not None
    path = store._business_index.path("one")
    with closing(sqlite3.connect(path)) as db, db:
        if version < 7:
            db.execute("DROP INDEX human_input_order")
            db.execute("DROP INDEX run_kind_order")
        db.execute("DROP TABLE chat_bodies")
        for name in ("visible_message_order", "hidden_message_runs", "message_visibility_by_run"):
            db.execute(f"DROP INDEX {name}")
        db.execute("ALTER TABLE text_views DROP COLUMN active_position")
        db.execute("ALTER TABLE text_views DROP COLUMN visible")
        if version == 5:
            db.execute("DROP INDEX run_all_order")
        db.execute(f"PRAGMA user_version={version}")

    def no_rebuild(*args: object, **kwargs: object) -> None:
        pytest.fail("a current v5/v6 index already has all required facts")

    fresh = JsonlSessionStore(tmp_path)
    monkeypatch.setattr(fresh, "iter_events", no_rebuild)
    monkeypatch.setattr(fresh, "_read_records", no_rebuild)
    monkeypatch.setattr(fresh._business_index, "rebuild_stream", no_rebuild)
    monkeypatch.setattr(store_module, "_legacy_assistant_versions", no_rebuild)
    monkeypatch.setattr(store_module, "read_window", no_rebuild)
    older = fresh.history_window(
        "one", turn_limit=1, before=cursor.history_cursor, history_epoch=cursor.history_epoch
    )
    assert legacy in older.active_events and answer in older.active_events
    assert fresh.load_business("one").session_id == "one"
    assert "answer" in fresh.assistant_message_versions("one", {"answer"})
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == version

    with fresh.reader.snapshot("one") as read:
        assert read.has_dialog_history()
        assert read.latest_human_input_at() == NOW
        assert list(read.run_events("target", "user_input_received")) == [first]
        assert read._db.execute("PRAGMA user_version").fetchone()[0] == 7
        names = {row[1] for row in read._db.execute("PRAGMA index_list(events)")}
        assert {"human_input_order", "run_kind_order", "run_all_order"} <= names
    assert len(fresh.query_messages("one", limit=2, include_counts=False).messages) == 2
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 8


def test_malformed_projected_body_during_upgrade_rebuilds_from_journal(
    store: JsonlSessionStore, tmp_path: Path
) -> None:
    original = receipt("msg", "target")
    store.append_event("one", original)
    assert store.reader.event("one", "msg") == original
    source = (tmp_path / "one.jsonl").read_bytes()
    with closing(sqlite3.connect(store._business_index.path("one"))) as db, db:
        # Simulate corruption in a v6 cache without damaging the authoritative source.
        expressions = db.execute(
            "SELECT name FROM sqlite_schema WHERE type='index' AND tbl_name='events' AND sql LIKE '%json_%'"
        ).fetchall()
        for (name,) in expressions:
            db.execute(f"DROP INDEX {name}")
        db.execute("UPDATE events SET body='broken' WHERE uuid='msg'")
        db.execute("PRAGMA user_version=6")
    fresh = JsonlSessionStore(tmp_path)
    assert fresh.reader.event("one", "msg") == original
    assert (tmp_path / "one.jsonl").read_bytes() == source
