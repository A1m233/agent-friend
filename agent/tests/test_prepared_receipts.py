"""A requested cold preload can certify input without replaying the source on send."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as Signal
from time import monotonic, sleep
from unittest.mock import patch

import pytest
from agent.memory_search import SessionStoreSourceOrderProvider
from agent.sessions import Event, JsonlSessionStore, SessionCorruptError, SessionManager
from agent.sessions.business_index import admission
from agent.sessions.errors import SessionPersistError
from agent.sessions.preparation import PreparationCancelled
from agent.sessions.steering import applied_input_event, received_input_event
from agent.sessions.store_types import SessionReadState

from .test_session_write_compatibility import _seed

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _receipt(uid: str) -> Event:
    return received_input_event(
        uid,
        "next",
        {"content": "hello"},
        request_fingerprint=uid,
        source={"platform_message_keys": ["qq:" + uid]},
        ts=NOW,
    )


def _prepare(manager: SessionManager, sid: str) -> None:
    manager.prepare_execution(sid)
    deadline = monotonic() + 10
    while manager.preparation_status(sid) == "preparing" and monotonic() < deadline:
        sleep(0.01)
    assert manager.preparation_status(sid) == "ready"


@pytest.mark.parametrize("version, preview", [(1, False), (2, False), (2, True)])
def test_one_cold_preparation_covers_recall_receipt_confirmation_and_application(
    tmp_path: Path, version: int, preview: bool
) -> None:
    path = _seed(tmp_path, version)
    sid = path.stem
    original = path.read_bytes()
    previous = json.loads(original.splitlines()[-1])["uuid"]
    store = JsonlSessionStore(path.parent)
    source = SessionStoreSourceOrderProvider(store)
    if preview:
        store.history_window(sid, turn_limit=10)
    with (
        closing(SessionManager(store)) as manager,
        patch.object(store, "_iter_journal", wraps=store._iter_journal) as reads,
        patch.object(
            store._business_index, "rebuild_receipts", side_effect=AssertionError("second scan")
        ),
        patch.object(
            store._business_index, "rebuild_stream", side_effect=AssertionError("display build")
        ),
    ):
        _prepare(manager, sid)
        assert original == path.read_bytes()
        assert source.active_conversation_event_uuids(sid) == tuple(
            e.uuid for e in store.reader.recall_text(sid).events
        )
        with manager.foreground_execution(sid):
            event = manager.append_received_input(sid, _receipt("queued"))
            assert event.meta["previous_event_id"] == previous
            assert manager.append_received_input(sid, _receipt("queued")) == event
            checkpoint = applied_input_event("next", 1, ["queued"], ts=NOW)
            manager.append_applied_inputs(sid, checkpoint)
        assert reads.call_count == 1
    fresh = JsonlSessionStore(path.parent)
    with (
        patch.object(fresh, "iter_events", side_effect=AssertionError("lost receipt index")),
        fresh.reader.input_snapshot(sid) as read,
    ):
        assert read.last_journal_id() == checkpoint.uuid
        assert read.received_input_by_source("qq:queued") == event
        assert read.applied_checkpoint_id("queued") == checkpoint.uuid
        assert not fresh._business_index.matches(sid, read.source_version)


def test_prepared_receipts_include_abandoned_physical_rows_and_raw_byte_positions(
    tmp_path: Path,
) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    receipt = _receipt("旧记录")
    records = [
        receipt,
        Event("turn_rewrite", "undo", NOW, {"inactive_event_uuids": [receipt.uuid]}),
        Event("compaction", "abandoned", NOW, {}, {"rollout_commit_id": "uncommitted"}),
    ]
    lines = path.read_bytes().splitlines() + [e.to_jsonl().encode() for e in records]
    path.write_bytes(b"\r\n\r\n".join(lines) + b"\r\n")
    store = JsonlSessionStore(path.parent)
    with admission.preparing(sid):
        loaded = store.load_execution(sid)
    assert "abandoned" not in {event.uuid for event in loaded.events}
    with (
        patch.object(store, "iter_events", side_effect=AssertionError("second scan")),
        store.reader.input_snapshot(sid) as read,
    ):
        assert read.last_journal_id() == "abandoned"
        assert read.event(receipt.uuid) is None
        assert read.event(receipt.uuid, active=False) == receipt
        assert read.received_input_by_source("qq:" + receipt.uuid) == receipt
        assert read.event("abandoned", active=False) == records[-1]


def test_cold_execution_covers_receipts_without_another_receipt_index(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    store = JsonlSessionStore(path.parent)
    with patch.object(admission, "ReceiptStage", side_effect=AssertionError("extra receipt build")):
        session = store.load_execution(sid)
        assert store._business_index.matches(sid, store.reader.version(sid))
        with (
            patch.object(store, "iter_events", side_effect=AssertionError("extra receipt replay")),
            store.reader.input_snapshot(sid) as read,
        ):
            assert read.source_version == session.loaded_source_version
            assert read.last_journal_id() == json.loads(path.read_bytes().splitlines()[-1])["uuid"]
        with closing(SessionManager(store)) as manager:
            _prepare(manager, sid)


@pytest.mark.parametrize("full", [False, True])
def test_preparation_does_not_replace_existing_receipt_or_display_certificate(
    tmp_path: Path, full: bool
) -> None:
    path = _seed(tmp_path)
    store = JsonlSessionStore(path.parent)
    sid = path.stem
    with store.reader.snapshot(sid) if full else store.reader.input_snapshot(sid):
        pass
    with (
        closing(SessionManager(store)) as manager,
        patch.object(
            admission, "ReceiptStage", side_effect=AssertionError("rebuilt current receipts")
        ),
    ):
        _prepare(manager, sid)
    assert store._business_index.matches(sid, store.reader.version(sid)) == full


def test_inflight_preparation_never_holds_back_foreground_admission(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    store = JsonlSessionStore(path.parent)
    sid = path.stem
    entered, release = Signal(), Signal()
    add = admission.ReceiptStage.add

    def pause(builder: admission.ReceiptStage, event: Event, state: SessionReadState) -> None:
        add(builder, event, state)
        if not entered.is_set():
            entered.set()
            assert release.wait(10)

    with (
        patch.object(admission.ReceiptStage, "add", pause),
        closing(SessionManager(store)) as manager,
    ):
        manager.prepare_execution(sid)
        try:
            assert entered.wait(5)
            with manager.foreground_execution(sid):
                accepted = manager.append_received_input(sid, _receipt("foreground"))
        finally:
            release.set()
    with (
        patch.object(store, "iter_events", side_effect=AssertionError("stale publication")),
        store.reader.input_snapshot(sid) as read,
    ):
        assert read.event("foreground") == accepted
        assert read.last_journal_id() == "foreground"


@pytest.mark.parametrize("fault", ["locked", "staging", "publish", "replaced"])
def test_failed_or_stale_prewarm_cannot_certify_an_incomplete_source(
    tmp_path: Path, fault: str
) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    store = JsonlSessionStore(path.parent)
    index = store._business_index
    publish = admission.publish

    def interrupt(db: sqlite3.Connection, staged: sqlite3.Connection) -> None:
        publish(db, staged)
        if fault == "publish":
            raise sqlite3.OperationalError("disk full")
        with path.open("ab") as out:
            out.write(_receipt("external").to_jsonl().encode() + b"\n")

    with admission.preparing(sid):
        if fault == "locked":
            with index.building(sid):
                store.load_execution(sid)
        elif fault == "staging":
            with patch.object(
                admission.ReceiptStage, "add", side_effect=sqlite3.OperationalError("full")
            ):
                store.load_execution(sid)
        else:
            with patch.object(admission, "publish", interrupt):
                store.load_execution(sid)
    assert not index.matches(sid, store.reader.version(sid), inputs_only=True)
    with store.reader.input_snapshot(sid) as read:
        assert (read.event("external") is not None) == (fault == "replaced")


def test_broken_physical_journal_still_fails_and_abandoned_reader_is_closed(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    store = JsonlSessionStore(path.parent)
    with admission.preparing(sid):
        source = store._iter_with_recall(sid, SessionReadState())
        assert next(source).uuid == sid
        source.close()
        assert not store._business_index.path(sid).exists()
        path.write_bytes(b"bad\n" + path.read_bytes())
        with pytest.raises(SessionCorruptError):
            store.load_execution(sid)
    assert not store._business_index.path(sid).exists()


def test_duplicate_external_identity_never_certifies_an_ambiguous_input(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    one = _receipt("one")
    two = _receipt("two")
    two.meta["input_source"] = one.meta["input_source"]
    store = JsonlSessionStore(path.parent)
    store.append_events(sid, [one, two])
    with admission.preparing(sid):
        store.load_execution(sid)
    assert not store._business_index.matches(sid, store.reader.version(sid), inputs_only=True)
    with pytest.raises(SessionPersistError), store.reader.input_snapshot(sid):
        pytest.fail("duplicate platform key was certified")


def test_cancellation_during_publication_rolls_back_and_releases_both_locks(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    store = JsonlSessionStore(path.parent)
    publish = admission.publish
    cancelled = Signal()

    def check() -> None:
        if cancelled.is_set():
            raise PreparationCancelled()

    def interrupt(db: sqlite3.Connection, staged: sqlite3.Connection) -> None:
        publish(db, staged)
        cancelled.set()

    with (
        patch.object(admission, "publish", interrupt),
        admission.preparing(sid),
        pytest.raises(PreparationCancelled),
    ):
        store.load_execution(sid, cancel_check=check)
    assert not store._business_index.matches(sid, store.reader.version(sid), inputs_only=True)
    assert not admission.requested(sid)
    with store.reader.input_snapshot(sid) as read:
        assert read.event(sid) is not None
