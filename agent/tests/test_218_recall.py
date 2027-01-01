"""Selective repair of recall offsets lost across process/maintenance boundaries."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from agent.sessions import Event, JsonlSessionStore
from agent.sessions.recall import query_session_recall

from .test_session_recall import event, no_scan, store_with_history


def test_message_after_buffered_positions_reuses_the_written_bytes(tmp_path: Path) -> None:
    store = store_with_history(tmp_path)
    before = store.query_recall("one")
    index = store._recall_index
    store.discard_business_index("one")
    with patch.object(index, "_resolve_source", side_effect=no_scan) as resolved:
        for i in range(20):
            store.append_event("one", event("todo_reminder", f"batch-{i}"))
        assert len(index._pending["one"].ids) == 20
        store.append_event("one", event("assistant_message", "reply", content="done"))
        resolved.assert_not_called()
    with patch("agent.sessions.recall.repair.catch_up", side_effect=no_scan):
        snap = store.query_recall("one")
    assert snap.events[-1].uuid == "reply"
    assert snap.raw_event_count == before.raw_event_count + 21
    store.append_event("one", event("todo_reminder", "later"))
    cold = JsonlSessionStore(tmp_path)
    with patch.object(cold, "iter_events", side_effect=no_scan):
        assert cold.query_recall("one").raw_event_indices["later"] == snap.raw_event_count


def test_old_projection_without_edges_remains_usable_and_upgrades_on_append(tmp_path: Path) -> None:
    store = store_with_history(tmp_path)
    before = store.query_recall("one")
    with closing(sqlite3.connect(store._recall_index.path("one"))) as db, db:
        db.execute("DROP TABLE source_edge")
    store.discard_business_index("one")
    cold = JsonlSessionStore(tmp_path)
    with patch.object(cold, "iter_events", side_effect=no_scan):
        assert cold.query_recall("one") == before
    cold.append_event("one", event("user_message", "later", content="next"))
    cold.append_event("one", event("todo_reminder", "end"))
    fresh = JsonlSessionStore(tmp_path)
    with patch.object(fresh, "iter_events", side_effect=no_scan):
        snapshot = fresh.query_recall("one")
    assert snapshot.events[-1].uuid == "later"
    assert snapshot.raw_event_count == before.raw_event_count + 2


@pytest.mark.parametrize("table", ["events", "journal_positions"])
def test_a_missing_rewrite_in_business_cannot_restore_inactive_text(
    tmp_path: Path, table: str
) -> None:
    store = store_with_history(tmp_path)
    store.append_event("one", event("turn_rewrite", "edit", inactive_event_uuids=["u2"]))
    with closing(sqlite3.connect(store._business_index.path("one"))) as db, db:
        db.execute(f"DELETE FROM {table} WHERE uuid='edit'")
    assert store._recall_index.read_business("one", store.reader.version("one")) is None
    assert [e.uuid for e in store.query_recall("one").events] == ["u1", "a1"]


def test_one_shot_cancel_during_catch_up_preserves_the_old_index(tmp_path: Path) -> None:
    store = store_with_history(tmp_path)
    before = store.query_recall("one")
    store.append_events("one", [event("todo_reminder", str(i)) for i in range(4)])
    cold = JsonlSessionStore(tmp_path)
    index = cold._recall_index
    raised = False
    with patch.object(index, "_apply", wraps=index._apply) as applied:

        def cancel() -> None:
            nonlocal raised
            if not raised and applied.call_count >= 1:
                raised = True
                raise OSError("test cancellation")

        with pytest.raises(OSError, match="test cancellation"):
            cold.query_recall("one", cancel_check=cancel)
    assert before.source_version
    assert index.read("one", before.source_version) == before
    assert cold.query_recall("one").raw_event_count == before.raw_event_count + 4


@pytest.mark.parametrize("business", [False, True])
def test_independent_reminder_after_restart_repairs_only_the_gap(
    tmp_path: Path, business: bool
) -> None:
    store = store_with_history(tmp_path)
    before = store.query_recall("one")
    if not business:
        store.discard_business_index("one")
    store.append_event("one", event("todo_reminder", "late"))
    assert "one" in store._recall_index._pending
    fresh = JsonlSessionStore(tmp_path)
    index = fresh._recall_index
    with (
        patch.object(fresh, "iter_events", side_effect=no_scan),
        patch.object(index, "read_business", side_effect=AssertionError("full business replay")),
        patch.object(index, "_apply", wraps=index._apply) as applied,
    ):
        assert fresh.reader.recall_ids("one") == ("u1", "a1", "u2")
        snapshot = fresh.query_recall("one")
        assert snapshot.events == before.events
        assert snapshot.raw_event_indices["late"] == before.raw_event_count
        assert snapshot.raw_event_count == before.raw_event_count + 1
        assert [call.args[2].uuid for call in applied.call_args_list] == ["late"]
    # A third reader sees the committed tail without another repair.
    cold = JsonlSessionStore(tmp_path)
    with patch.object(cold._recall_index, "_apply", side_effect=no_scan):
        assert cold._recall_index.read("one", fresh.reader.version("one")) == snapshot
    # The original writer must retire the offsets another process published.
    with patch("agent.sessions.recall.repair.catch_up", side_effect=no_scan):
        assert store.query_recall("one") == snapshot
        assert "one" not in store._recall_index._pending
        store.append_event("one", event("todo_reminder", "next"))
        assert store.query_recall("one").raw_event_count == snapshot.raw_event_count + 1


@pytest.mark.parametrize("business", [False, True])
def test_busy_recall_update_recovers_edits_without_replaying_private_bodies(
    tmp_path: Path, business: bool
) -> None:
    store = store_with_history(tmp_path)
    before = store.query_recall("one")
    if not business:
        store.discard_business_index("one")
    lost = [
        event("turn_rewrite", "edit", inactive_event_uuids=["u2", "later"]),
        event("user_input_received", "new", content="heard"),
        event("assistant_message", "later", content="inactive"),
        event("assistant_message", "partial", content="draft", partial=True),
    ]
    if business:
        lost.insert(0, event("model_transcript_item", "backend", message={"body": "PRIVATE"}))
        lost.insert(1, event("tool_call_result", "private", content="PRIVATE_TOOL" * 5000))
    with store._recall_index._locked(store._recall_index.path("one"), None):
        store.append_events("one", lost)
    fresh = JsonlSessionStore(tmp_path)
    decode = Event.from_jsonl

    def selective(raw: str) -> Event:
        assert "PRIVATE" not in raw
        return decode(raw)

    with (
        patch.object(Event, "from_jsonl", side_effect=selective),
        patch.object(fresh, "iter_events", side_effect=no_scan),
        patch.object(fresh._recall_index, "read_business", side_effect=no_scan),
    ):
        snap = fresh.query_recall("one")
        assert [e.uuid for e in snap.events] == ["u1", "a1", "new"]
        assert snap.raw_event_count == before.raw_event_count + len(lost)
        assert snap.raw_event_indices["new"] == snap.raw_event_count - 3
        assert "backend" not in snap.raw_event_indices
        assert fresh.reader.recall_ids("one") == ("u1", "a1", "new")
        assert b"PRIVATE" not in fresh._recall_index.path("one").read_bytes()


def test_business_projection_supplies_text_without_loading_rollout_or_tool_payloads(
    tmp_path: Path,
) -> None:
    store = store_with_history(tmp_path)
    store.append_event("one", event("turn_rewrite", "edit", inactive_event_uuids=["u2"]))
    decode = Event.from_jsonl

    def selective(raw: str) -> Event:
        assert "PRIVATE" not in raw
        return decode(raw)

    with (
        patch.object(Event, "from_jsonl", side_effect=selective),
        patch.object(store, "iter_events", side_effect=no_scan),
    ):
        projected = query_session_recall(store, "one")
        assert [e.uuid for e in projected.events] == ["u1", "a1"]
        assert "rollout" not in projected.raw_event_indices
        assert projected.raw_event_indices["tool"] == 3
    store._recall_index.delete("one")
    store.discard_business_index("one")
    assert query_session_recall(store, "one") == projected


def test_repair_rejects_changed_prefix_even_with_contiguous_small_tail(tmp_path: Path) -> None:
    store = store_with_history(tmp_path)
    before = store.query_recall("one")
    store.discard_business_index("one")
    source = tmp_path / "one.jsonl"
    changed = source.read_bytes().replace(b"Stra", b"NEWE")
    source.write_bytes(changed + event("todo_reminder", "later").to_jsonl().encode() + b"\n")
    cold = JsonlSessionStore(tmp_path)
    assert cold._recall_index.read("one", cold.reader.version("one")) is None
    snapshot = cold.query_recall("one")
    assert snapshot.events != before.events
    assert "NEWE" in snapshot.events[0].payload["content"]


def test_unverified_context_tail_cannot_publish_prior_plain_rows(tmp_path: Path) -> None:
    store = store_with_history(tmp_path)
    before = store.query_recall("one")
    store.discard_business_index("one")
    candidate = Event(
        "compaction",
        "pending",
        before.created_at,
        {"summary": "hidden"},
        {"rollout_commit_id": "X"},
    )
    store.append_events("one", [event("todo_reminder", "late"), candidate])
    fresh = JsonlSessionStore(tmp_path)
    index = fresh._recall_index
    assert index.read("one", fresh.reader.version("one")) is None
    assert before.source_version
    assert index.read("one", before.source_version) == before
    rebuilt = fresh.query_recall("one")
    assert "pending" not in rebuilt.raw_event_indices
    assert rebuilt.raw_event_indices["late"] == before.raw_event_count


def test_changed_source_during_repair_cannot_promote_incomplete_positions(tmp_path: Path) -> None:
    store = store_with_history(tmp_path)
    before = store.query_recall("one")
    store.append_event("one", event("todo_reminder", "late"))
    fresh = JsonlSessionStore(tmp_path)
    index = fresh._recall_index
    previous = index._apply

    def raced(*args: object) -> None:
        previous(*args)  # type: ignore[arg-type]
        with (tmp_path / "one.jsonl").open("ab") as stream:
            stream.write(event("user_message", "next", content="new").to_jsonl().encode() + b"\n")

    with patch.object(index, "_apply", side_effect=raced):
        assert index.read("one", fresh.reader.version("one")) is None
    assert before.source_version
    assert index.read("one", before.source_version) == before
    assert fresh.reader.recall_ids("one") == ("u1", "a1", "u2", "next")
