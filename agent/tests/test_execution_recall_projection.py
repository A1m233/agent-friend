"""Cold execution and automatic recall must share the same durable text projection."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as Signal
from unittest.mock import patch

import pytest
from agent.memory_search import SessionHistorySource, SessionStoreSourceOrderProvider
from agent.runtime.cancellation import CancellationToken, CancelReason, RunCancelled
from agent.sessions import Event, JsonlSessionStore, Session, SessionCorruptError
from agent.sessions.errors import SessionHistoryChanged
from agent.sessions.store_types import SessionReadState
from memory.search import CurrentSessionRecallScope, MemorySearchService, SearchRequest

from .test_session_write_compatibility import _seed

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _fixture(root: Path, *, automatic: bool = True) -> JsonlSessionStore:
    store = JsonlSessionStore(root, query_cache_bytes=0)
    if automatic:
        SessionStoreSourceOrderProvider(store)
    session = Session.new("topic", "p", "fake", session_id="s", created_at=NOW)
    store.create(session)
    store.append_events(
        "s",
        [
            Event("user_message", "u", NOW, {"content": "notes on apples"}),
            Event(
                "assistant_message", "a", NOW, {"content": "apples replied"}, {"persona_id": "p"}
            ),
            Event("assistant_message", "partial", NOW, {"content": "draft", "partial": True}),
            Event("user_message", "old", NOW, {"content": "discarded"}),
            Event("turn_rewrite", "edit", NOW, {"inactive_event_uuids": ["old", "future"]}),
            Event("user_message", "future", NOW, {"content": "never visible"}),
            Event("run_started", "start", NOW, {"run_id": "pending"}),
            Event("user_input_received", "new", NOW, {"content": "apples now"}),
            Event("assistant_message", "blank", NOW, {"content": "  "}),
        ],
    )
    return store


def test_cold_resume_then_automatic_recall_use_one_journal_pass(tmp_path: Path) -> None:
    store = _fixture(tmp_path, automatic=False)
    source = SessionStoreSourceOrderProvider(store)
    assert not store._recall_index.path("s").exists()
    service = MemorySearchService([SessionHistorySource(store)], source_order_provider=source)
    with (
        patch.object(store, "iter_events", wraps=store.iter_events) as reads,
        patch.object(
            store, "_history_version", side_effect=AssertionError("unexpected full business index")
        ),
    ):
        store.load_execution("s")
        assert store._recall_index.path("s").exists()
        with patch.object(
            store._recall_index, "read", side_effect=AssertionError("unexpected text read")
        ):
            assert source.active_conversation_event_uuids("s") == ("u", "a", "new")
        snapshot = store.reader.recall_text("s", boundary_id="start")
        assert snapshot.raw_event_indices == {"u": 1, "a": 2, "start": 7, "new": 8}
        assert snapshot.raw_event_count == 10
        assert snapshot.events[1].meta == {"persona_id": "p"}
        result = service.search(
            SearchRequest(
                text="apples",
                owner_user_id="local",
                persona_id="p",
                mode="automatic",
                session_id="s",
                automatic_recall_scope=CurrentSessionRecallScope("s", "a"),
            )
        )
        assert result.scope_order_status == "ready"
        assert result.failures == ()
        assert [item.provenance for item in result.evidence] == [("s#u", "s#a")]
        assert reads.call_count == 1
    # Compare both old and new views independently, including raw receipt positions.
    with store.reader.snapshot("s") as business:
        assert business.conversation_ids() == store.reader.recall_ids("s")


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_resume_publishes_only_public_conversation_and_correct_raw_positions(
    tmp_path: Path, version: int
) -> None:
    path = _seed(tmp_path, version)
    store = JsonlSessionStore(path.parent)
    SessionStoreSourceOrderProvider(store)
    old = path.read_bytes()
    loaded = store.load_execution(path.stem)
    assert loaded.restored_rollout and loaded.restored_rollout.exact_continuation_candidate
    assert old == path.read_bytes()
    expected = store.reader.recall_text(path.stem)
    assert b"model only" not in store._recall_index.path(path.stem).read_bytes()
    fresh = JsonlSessionStore(path.parent)
    with patch.object(fresh, "iter_events", side_effect=AssertionError("replayed after restart")):
        fresh.append_event(path.stem, Event("assistant_message", "next", NOW, {"content": "new"}))
        current = fresh.reader.recall_text(path.stem)
        assert current.raw_event_indices["next"] == len(old.splitlines())
        assert current.events[:-1] == expected.events
        assert fresh.reader.recall_ids(path.stem) == tuple(e.uuid for e in current.events)


def test_missing_projection_does_not_bootstrap_the_business_index(tmp_path: Path) -> None:
    store = _fixture(tmp_path)
    with (
        patch.object(store, "iter_events", wraps=store.iter_events) as reads,
        patch.object(store, "_history_version", side_effect=AssertionError("built business index")),
    ):
        assert store.reader.recall_ids("s") == ("u", "a", "new")
        assert store.reader.recall_text("s").events[-1].uuid == "new"
        # The already current business index supplies the committed order.
        assert reads.call_count == 0
        with patch.object(store._recall_index, "_apply", side_effect=AssertionError("restaged")):
            store.load_execution("s")


def test_first_history_page_also_prepares_same_version_recall(tmp_path: Path) -> None:
    store = _fixture(tmp_path)
    store.discard_business_index("s")
    with patch.object(store, "iter_events", wraps=store.iter_events) as reads:
        store.reader.messages("s", limit=2)
        assert store._recall_index.path("s").exists()
        ids = store.reader.recall_ids("s")
        assert ids == ("u", "a", "new")
        assert tuple(item.uuid for item in store.reader.recall_text("s").events) == ids
        assert reads.call_count == 1


@pytest.mark.parametrize("explicit_only", [False, True])
def test_no_automatic_recall_means_no_index_or_extra_sqlite_updates(
    tmp_path: Path, explicit_only: bool
) -> None:
    store = _fixture(tmp_path, automatic=False)
    if explicit_only:
        SessionStoreSourceOrderProvider(store, prepare_during_recovery=False)
    store.discard_business_index("s")
    with patch.object(
        store._recall_index, "_database", side_effect=AssertionError("opened an unused index")
    ):
        store.load_execution("s")
        store.reader.messages("s", limit=2)
        store.append_event("s", Event("assistant_message", "next", NOW, {"content": "news"}))
    assert not store._recall_index.path("s").exists()
    assert store.reader.recall_text("s").events[-1].uuid == "next"


def test_unreadable_projection_is_repaired_while_resuming(tmp_path: Path) -> None:
    store = _fixture(tmp_path)
    db = store._recall_index.path("s")
    db.parent.mkdir(exist_ok=True)
    db.write_bytes(b"corrupt")
    with patch.object(store, "iter_events", wraps=store.iter_events) as reads:
        store.load_execution("s")
        assert store.reader.recall_ids("s") == ("u", "a", "new")
        assert reads.call_count == 1


def test_renamed_source_cannot_publish_under_another_sessions_identity(tmp_path: Path) -> None:
    store = _fixture(tmp_path)
    (tmp_path / "s.jsonl").rename(tmp_path / "wrong.jsonl")
    with pytest.raises(SessionCorruptError):
        store.reader.recall_ids("wrong")
    with pytest.raises(SessionCorruptError):
        store.load_execution("wrong")
    assert not store._recall_index.path("wrong").exists()
    assert not store._recall_index.path("s").exists()


def test_staging_failure_cannot_break_recovery_or_publish_an_incomplete_index(
    tmp_path: Path,
) -> None:
    store = _fixture(tmp_path)
    with patch.object(
        store._recall_index, "_insert_event", side_effect=sqlite3.OperationalError("full")
    ):
        session = store.load_execution("s")
        assert session.events[-1].uuid == "blank"
    assert not store._recall_index.path("s").exists()
    assert store.reader.recall_ids("s") == ("u", "a", "new")


def test_cancellation_and_interrupted_iterator_never_publish(tmp_path: Path) -> None:
    store = _fixture(tmp_path)
    index = store._recall_index
    source = store._iter_with_recall("s", SessionReadState())
    assert next(source).uuid == "s"
    assert next(source).uuid == "u"
    source.close()
    assert not index.path("s").exists()
    token = CancellationToken()
    original = index._apply

    def cancel(db: sqlite3.Connection, position: int, event: Event) -> None:
        original(db, position, event)
        if position == 2:
            token.cancel(CancelReason.EXPLICIT_REQUEST)

    with patch.object(index, "_apply", side_effect=cancel), pytest.raises(RunCancelled):
        store.load_execution("s", cancel_check=token.raise_if_cancelled)
    assert not index.path("s").exists()


def test_real_source_error_during_staging_is_not_a_recall_failure(tmp_path: Path) -> None:
    store = _fixture(tmp_path)
    raw = (tmp_path / "s.jsonl").read_bytes().splitlines(keepends=True)
    (tmp_path / "s.jsonl").write_bytes(b"".join([*raw[:4], b"cut\n", *raw[4:]]))
    with pytest.raises(SessionCorruptError):
        store.load_execution("s")
    assert not store._recall_index.path("s").exists()


def test_concurrent_append_wins_over_old_projection(tmp_path: Path) -> None:
    store = _fixture(tmp_path)
    source = store._iter_with_recall("s", SessionReadState())
    assert next(source).uuid == "s"
    assert next(source).uuid == "u"
    writer = JsonlSessionStore(tmp_path)
    writer.append_event("s", Event("user_message", "late", NOW, {"content": "late"}))
    assert writer.reader.recall_ids("s")[-1] == "late"
    assert list(source)[-1].uuid == "blank"
    with patch.object(store, "iter_events", side_effect=AssertionError("stale publication")):
        assert store.reader.recall_ids("s")[-1] == "late"


def test_history_bootstrap_includes_concurrent_receipt_in_both_indexes(tmp_path: Path) -> None:
    store = _fixture(tmp_path)
    store.discard_business_index("s")
    entered, release = Signal(), Signal()
    index = store._recall_index
    original = index._apply

    def pause(db: sqlite3.Connection, position: int, event: Event) -> None:
        original(db, position, event)
        if position == 2:
            entered.set()
            assert release.wait(5)

    with (
        patch.object(index, "_apply", side_effect=pause),
        patch.object(store, "iter_events", wraps=store.iter_events) as reads,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        background = pool.submit(store.reader.messages, "s")
        assert entered.wait(5)
        try:
            store.append_event("s", Event("user_input_received", "late", NOW, {"content": "late"}))
        finally:
            release.set()
        background.result(5)
        ids = ("u", "a", "new", "late")
        assert store.reader.recall_ids("s") == ids
        assert store.reader.recall_text("s").raw_event_indices["late"] == 10
        with store.reader.snapshot("s") as business:
            assert business.conversation_ids() == ids
        assert reads.call_count == 1


def test_deletion_between_staging_and_publish_cannot_recreate_text(tmp_path: Path) -> None:
    store = _fixture(tmp_path)
    index = store._recall_index
    original = index._publish_stage

    def delete(*args: object, **kwargs: object) -> None:
        store.delete("s")
        original(*args, **kwargs)  # type: ignore[arg-type]

    with patch.object(index, "_publish_stage", side_effect=delete):
        list(store._iter_with_recall("s", SessionReadState()))
    assert not store.exists("s")
    assert not index.path("s").exists()


def test_optional_projection_contention_never_blocks_execution(tmp_path: Path) -> None:
    store = _fixture(tmp_path)
    index = store._recall_index
    expected = store.reader.recall_ids("s")
    with index._locked(index.path("s"), None), ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(store.load_execution, "s")
        assert result.result(3).events[-1].uuid == "blank"
    assert store.reader.recall_ids("s") == expected


@pytest.mark.parametrize("flush", ["read", "terminal", "rewrite", "message"])
def test_position_only_updates_are_coalesced_without_losing_boundaries(
    tmp_path: Path, flush: str
) -> None:
    store = _fixture(tmp_path)
    index = store._recall_index
    store.load_execution("s")
    with patch.object(index, "_database", wraps=index._database) as opens:
        store.append_event("s", Event("run_started", "second", NOW, {}))
        for i in range(4):
            store.append_event("s", Event("model_transcript_item", f"item{i}", NOW, {}))
            store.append_event(
                "s", Event("tool_call_result", f"tool{i}", NOW, {"content": "private tool" * 100})
            )
        assert not opens.called
        assert index._pending["s"].ids == (
            "second",
            None,
            "tool0",
            None,
            "tool1",
            None,
            "tool2",
            None,
            "tool3",
        )
        if flush == "read":
            assert store.reader.recall_ids("s") == ("u", "a", "new")
        elif flush == "terminal":
            store.append_event("s", Event("run_terminal", "done", NOW, {}))
        elif flush == "rewrite":
            store.append_event(
                "s", Event("turn_rewrite", "undo", NOW, {"inactive_event_uuids": ["a"]})
            )
        else:
            store.append_event("s", Event("assistant_message", "end", NOW, {"content": "saved"}))
        assert opens.call_count == 1
    fresh = JsonlSessionStore(tmp_path)
    with patch.object(fresh, "iter_events", side_effect=AssertionError("unpublished batch")):
        snapshot = fresh.reader.recall_text("s", boundary_id="tool3")
        assert snapshot.raw_event_indices["tool3"] == 18
        assert snapshot.raw_event_count == (19 if flush == "read" else 20)
        assert ("a" in snapshot.raw_event_indices) == (flush != "rewrite")
        assert ("end" in snapshot.raw_event_indices) == (flush == "message")


def test_unpublished_positions_are_bounded_and_recoverable_after_process_loss(
    tmp_path: Path,
) -> None:
    store = _fixture(tmp_path)
    store.load_execution("s")
    store.append_events("s", [Event("tool_call_result", str(i), NOW, {}) for i in range(128)])
    store.append_event("s", Event("tool_call_result", "overflow", NOW, {}))
    assert not store._recall_index._pending
    store.append_event("s", Event("run_started", "pending", NOW, {}))
    fresh = JsonlSessionStore(tmp_path)
    snapshot = fresh.reader.recall_text("s", boundary_id="pending")
    assert snapshot.raw_event_indices["pending"] == 139
    assert snapshot.raw_event_count == 140
    fresh.append_event("s", Event("turn_rewrite", "undo", NOW, {"inactive_event_uuids": ["u"]}))
    assert store.reader.recall_ids("s") == ("a", "new")
    store.delete("s")
    assert not store._recall_index._pending
    assert not store._recall_index.path("s").exists()


@pytest.mark.parametrize("method", ["read_ids", "read"])
def test_changed_version_during_projection_read_is_rejected(tmp_path: Path, method: str) -> None:
    store = _fixture(tmp_path)
    store.load_execution("s")
    original = getattr(store._recall_index, method)

    def changed(*args: object, **kwargs: object) -> object:
        value = original(*args, **kwargs)
        store.append_event("s", Event("assistant_message", "late", NOW, {"content": "one"}))
        return value

    with (
        patch.object(store._recall_index, method, side_effect=changed),
        pytest.raises(SessionHistoryChanged),
    ):
        if method == "read_ids":
            store.reader.recall_ids("s")
        else:
            store.reader.recall_text("s")
    assert store.reader.recall_ids("s") == ("u", "a", "new", "late")
