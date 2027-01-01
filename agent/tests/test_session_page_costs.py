"""History page costs and visibility must follow the requested rows and current run."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agent.file_fingerprint import file_fingerprint
from agent.sessions import store as store_module
from agent.sessions.business_index import message_visibility
from agent.sessions.business_index.pages import EXECUTION_START, page, recovery_body
from agent.sessions.events import EventType
from agent.sessions.manager import delivered_message_events
from agent.sessions.message_access import read_message_page
from agent.sessions.query import SessionHistoryPage
from agent.sessions.reading.snapshot import SessionRead
from agent.sessions.steering import starts_execution

from agent import Event, JsonlSessionStore, Session

NOW = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path) -> JsonlSessionStore:
    result = JsonlSessionStore(tmp_path)
    result.create(Session.new("Pages", "default", "test/model", session_id="one"))
    return result


def item(kind: EventType, uid: str, run: str = "r", **payload: Any) -> Event:
    return Event(kind, uid, NOW, payload, {"run_id": run})


def steps[T](read: SessionRead, operation: Callable[[], T]) -> tuple[T, int]:
    n = 0

    def count() -> int:
        nonlocal n
        n += 1
        return 0

    read._db.set_progress_handler(count, 1)
    try:
        return operation(), n
    finally:
        read._db.set_progress_handler(None, 0)


def test_text_queries_visit_text_rows_in_order_without_scanning_runs(
    store: JsonlSessionStore,
) -> None:
    store.append_events(
        "one",
        [
            item("user_message", "z", content="question"),
            item("assistant_message", "old", content="obsolete"),
            item("turn_rewrite", "edit", inactive_event_uuids=["old"]),
            item("assistant_message", "a", content="answer"),
            item("system_trigger", "marker", "other"),
        ],
    )

    def sample(start: int, end: int) -> tuple[int, int]:
        noise = []
        for i in range(start, end):
            run = f"run-{i}"
            noise.append(item("run_started", f"s{i}", run, run_id=run))
            noise.append(item("run_terminal", f"t{i}", run, run_id=run, status="completed"))
        store.append_events("one", noise)
        with store.reader.snapshot("one") as read:
            rows, search_cost = steps(read, lambda: list(read.search_events()))
            ids, recall_cost = steps(read, read.conversation_ids)
            assert [event.uuid for event in rows] == ["z", "a", "marker"]
            assert ids == ("z", "a")
            return search_cost, recall_cost

    small, large = sample(0, 25), sample(25, 250)
    assert all(b <= a + 100 for a, b in zip(small, large, strict=True)), (small, large)


def test_visible_pages_skip_hidden_runs_partial_and_tools(store: JsonlSessionStore) -> None:
    store.append_events(
        "one", [item("user_message", "u", content="hello"), item("system_trigger", "h", "hidden")]
    )

    def sample(start: int, end: int) -> tuple[int, ...]:
        noise = []
        for i in range(start, end):
            noise.extend(
                [
                    item("assistant_message", f"h{i}", "hidden", content="hidden"),
                    item("assistant_message", f"p{i}", partial=True),
                    item("user_message", f"s{i}", request_source={"kind": "scheduled_task"}),
                    item("tool_call_result", f"t{i}"),
                ]
            )
        store.append_events("one", noise)
        with store.reader.snapshot("one") as read:

            def measure_page(
                expected: list[str],
                *,
                include_counts: bool = True,
                lower: int = -1,
                anchor_message_id: str | None = None,
                forward: bool = False,
            ) -> int:
                out, cost = steps(
                    read,
                    lambda: read_message_page(
                        read._db,
                        read.source_version,
                        limit=2,
                        lower=lower,
                        anchor_message_id=anchor_message_id,
                        forward=forward,
                        include_counts=include_counts,
                    ),
                )
                assert [event.uuid for _, event in out.messages] == expected
                assert out.anchor_position is None
                if include_counts:
                    assert out.counts == {"user": len(expected), "assistant": 0, "proactive": 0}
                return cost

            return (
                measure_page(["u"], include_counts=False),
                measure_page(["u"]),
                measure_page([], lower=1, anchor_message_id="missing"),
                measure_page(["u"], forward=True, anchor_message_id="h0"),
            )

    small, large = sample(0, 10), sample(10, 1000)
    assert all(b <= a + 100 for a, b in zip(small, large, strict=True)), (small, large)


def test_late_and_rewritten_triggers_update_only_surviving_visible_rows(
    store: JsonlSessionStore,
) -> None:
    def messages() -> list[str]:
        return [e.uuid for _, e in store.query_messages("one", limit=8).messages]

    store.append_events("one", [item("assistant_message", "a"), item("user_message", "u", "other")])
    assert messages() == ["a", "u"]
    store.append_events("one", [item("system_trigger", "t1"), item("system_trigger", "t2")])
    store.append_event("one", item("assistant_message", "b"))
    assert messages() == ["u"]
    store.append_event("one", item("turn_rewrite", "rew1", inactive_event_uuids=["t1", "a"]))
    assert messages() == ["u"]
    store.append_event("one", item("turn_rewrite", "rew2", inactive_event_uuids=["t2"]))
    assert messages() == ["u", "b"]
    store.discard_business_index("one")
    assert messages() == ["u", "b"]


@pytest.mark.parametrize("cache", [False, True])
def test_delayed_delivery_does_not_hide_continuation_in_cached_pages(
    store: JsonlSessionStore, cache: bool
) -> None:
    delivery = delivered_message_events("news", "text", "source", "other", [])
    store.append_events(
        "one",
        [
            item("user_message", "u", content="hello"),
            item("run_started", "start", root_run_id="root"),
            item("run_terminal", "term", status="interrupted"),
            *(replace(e, meta={**e.meta, "deferred_delivery": True}) for e in delivery),
        ],
    )
    if cache:
        store.discard_business_index("one")
    for _ in range(2):
        result = store.history_window("one", turn_limit=5).recovery
        assert result is not None and (result.root_run_id, result.source_run_id) == ("root", "r")


@pytest.mark.parametrize("legacy", [False, True])
def test_older_page_cost_skips_unrelated_tail_and_validates_missing_cursor(
    store: JsonlSessionStore,
    legacy: bool,
) -> None:
    store.append_events("one", [item("user_message", "u0"), item("user_message", "u1")])

    if legacy:
        with closing(sqlite3.connect(store._business_index.path("one"))) as db, db:
            for (name,) in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='index' AND name LIKE 'page_%'"
            ).fetchall():
                db.execute(f"DROP INDEX {name}")
            db.execute("PRAGMA user_version=7")

    def sample(start: int, end: int) -> tuple[int, int]:
        store.append_events(
            "one",
            [
                event
                for i in range(start, end)
                for event in (
                    item("assistant_message", f"partial{i}", partial=True),
                    item("tool_call_result", f"tool{i}"),
                )
            ],
        )
        with store.reader.snapshot("one") as read:

            def fetch(before: str) -> SessionHistoryPage:
                return page(
                    read._db,
                    read.source_version,
                    turn_limit=2,
                    before=before,
                    display=True,
                    legacy_indexes=legacy,
                )

            old, cost = steps(read, lambda: fetch("u1"))
            empty, empty_cost = steps(read, lambda: fetch("one"))
            assert [e.uuid for e in old.active_events] == ["one", "u0"]
            assert empty.active_events == ()
            with pytest.raises(ValueError, match="cursor"):
                fetch("missing")
            return cost, empty_cost

    small, large = sample(0, 10), sample(10, 1000)
    assert all(b <= a + 80 for a, b in zip(small, large, strict=True)), (small, large)


def test_interrupted_task_reuses_recovery_until_new_source_version(
    store: JsonlSessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.append_events(
        "one",
        [
            item("user_message", "old"),
            item("user_message", "u"),
            item("run_started", "start"),
            item("tool_call_request", "call", event_tool_call_id="key"),
            item("run_terminal", "term", status="interrupted"),
        ],
    )
    decoded: list[str] = []
    original = Event.from_jsonl

    def decode(raw: str) -> Event:
        event = original(raw)
        if event.uuid == "call":
            decoded.append(event.uuid)
        return event

    monkeypatch.setattr(Event, "from_jsonl", decode)
    for _ in range(3):
        assert store.query_page("one", turn_limit=1, before="u").recovery is None
    assert decoded == ["call"]
    store.append_event("one", item("tool_call_result", "result", event_tool_call_id="key"))
    for _ in range(3):
        result = store.query_page("one", turn_limit=1, before="u").recovery
        assert result is not None and result.source_run_id == "r"
    assert decoded == ["call", "call"]


def test_page_execution_boundary_matches_journal_semantics() -> None:
    values: list[object] = [None, False, True, 0, 1, "", "true", [], [1], {}, {"n": 1}]
    kinds: tuple[EventType, ...] = ("user_message", "user_input_received", "system_trigger")
    with closing(sqlite3.connect(":memory:")) as db:
        for kind in kinds:
            for meta in (
                {},
                *({"input_starts_run": v} for v in values),
                *({"deferred_delivery": v} for v in values),
            ):
                event = Event(kind, "id", NOW, {}, meta)
                sql = f"SELECT ({EXECUTION_START}) FROM (SELECT ? AS kind,? AS recovery)"
                assert bool(
                    db.execute(sql, (event.type, recovery_body(event))).fetchone()[0]
                ) == starts_execution(event), (kind, meta)


def test_legacy_visibility_backfill_is_atomic_and_retryable(
    store: JsonlSessionStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store.append_events(
        "one",
        [
            item("assistant_message", "hidden"),
            item("system_trigger", "marker"),
            item("user_message", "visible", "other"),
        ],
    )
    path = store._business_index.path("one")
    original = message_visibility.upgrade
    with closing(sqlite3.connect(path)) as db, db:
        for name in ("visible_message_order", "hidden_message_runs", "message_visibility_by_run"):
            db.execute(f"DROP INDEX {name}")
        db.execute("ALTER TABLE text_views DROP COLUMN active_position")
        db.execute("ALTER TABLE text_views DROP COLUMN visible")
        db.execute("PRAGMA user_version=7")

    class Interrupted(Exception):
        pass

    def interrupt(db: sqlite3.Connection) -> None:
        original(db)
        raise Interrupted()

    with monkeypatch.context() as patch:
        patch.setattr(message_visibility, "upgrade", interrupt)
        with pytest.raises(Interrupted):
            JsonlSessionStore(tmp_path).query_messages("one", limit=2)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (7,)
        assert "visible" not in {r[1] for r in db.execute("PRAGMA table_info(text_views)")}
    fresh = JsonlSessionStore(tmp_path)
    assert [e.uuid for _, e in fresh.query_messages("one", limit=2).messages] == ["visible"]


def test_cold_page_keeps_latest_execution_fact_outside_its_displayed_suffix(
    store: JsonlSessionStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.append_events(
        "one",
        [
            item("user_message", "owner"),
            item("run_started", "start", root_run_id="root"),
            *(
                Event(
                    "user_input_received",
                    f"extra{i}",
                    NOW,
                    {"content": "more"},
                    {"input_starts_run": False, "run_id": "r"},
                )
                for i in range(12)
            ),
            item("run_terminal", "stop", status="interrupted"),
        ],
    )
    store.discard_business_index("one")
    first = store.history_window("one", turn_limit=2)
    assert first.recovery is not None
    assert not any(e.uuid == "owner" for e in first.active_events)
    after_restart = JsonlSessionStore(tmp_path)

    def no_reread(*args: object, **kwargs: object) -> None:
        pytest.fail("The cold reader already verified this version's recovery range")

    with monkeypatch.context() as patch:
        with (tmp_path / "one.jsonl").open("rb") as source:
            if file_fingerprint(source) is not None:
                patch.setattr(store_module, "read_window", no_reread)
        result = after_restart.history_window("one", turn_limit=2)
    assert result.recovery is not None and result.recovery.user_event.uuid == "owner"
    store.append_event("one", item("run_terminal", "done", status="completed"))
    assert after_restart.history_window("one", turn_limit=2).recovery is None


def test_old_point_reads_appends_and_contended_preview_do_not_build_pages(
    store: JsonlSessionStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.append_events(
        "one", [item("user_message", "old"), item("assistant_message", "hidden", "hide")]
    )
    path = store._business_index.path("one")
    with closing(sqlite3.connect(path)) as db, db:
        for name in ("visible_message_order", "hidden_message_runs", "message_visibility_by_run"):
            db.execute(f"DROP INDEX {name}")
        db.execute("ALTER TABLE text_views DROP COLUMN active_position")
        db.execute("ALTER TABLE text_views DROP COLUMN visible")
        db.execute("PRAGMA user_version=7")
    fresh = JsonlSessionStore(tmp_path)

    def forbid(*args: object, **kwargs: object) -> None:
        pytest.fail("This operation should not rebuild a historical projection")

    with monkeypatch.context() as patch:
        patch.setattr(fresh, "iter_events", forbid)
        patch.setattr(message_visibility, "upgrade", forbid)
        assert fresh.reader.event("one", "old") is not None
        fresh.append_events(
            "one", [item("system_trigger", "marker", "hide"), item("user_message", "new")]
        )
        fresh.append_event("one", item("turn_rewrite", "edit", inactive_event_uuids=["old"]))
        with fresh.reader.snapshot("one") as read:
            assert [e.uuid for e in read.search_events()] == ["hidden", "marker", "new"]
        assert fresh.history_window("one", turn_limit=2).active_events
        with fresh._business_index._locked(path.with_suffix(".lock"), None):
            result = fresh.query_messages("one", limit=5)
            assert [e.uuid for _, e in result.messages] == ["new"]
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (7,)
    assert [e.uuid for _, e in fresh.query_messages("one", limit=5).messages] == ["new"]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (8,)
