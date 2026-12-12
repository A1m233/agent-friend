"""Scoped input reads use journal position, activity and run ownership independently."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agent.sessions import store as store_module
from agent.sessions.events import EventType
from agent.sessions.reading.snapshot import SessionRead
from agent.sessions.steering import applied_input_event, received_input_event

from agent import Event, JsonlSessionStore, Session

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


@pytest.mark.parametrize("version", [5, 6])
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
        db.execute("DROP INDEX human_input_order")
        db.execute("DROP INDEX run_kind_order")
        db.execute("DROP TABLE chat_bodies")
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
