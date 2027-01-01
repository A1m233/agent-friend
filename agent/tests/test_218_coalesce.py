"""One necessary execution scan can serve independent readers safely."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from agent.sessions import Event, JsonlSessionStore, SessionCorruptError
from agent.sessions.business_index import execution
from agent.sessions.business_index.builds import BuildTail
from agent.sessions.steering import received_input_event
from agent.sessions.store_types import SessionReadState

from .test_218_continuation import _journal
from .test_execution_recall_projection import NOW, _fixture
from .test_session_rollout import _manager, _RecordingLLM
from .test_session_write_compatibility import _seed


@pytest.mark.parametrize("version", [1, 2, 3])
def test_bare_journal_first_submission_and_execution_share_the_verified_stream(
    tmp_path: Path, version: int
) -> None:
    (tmp_path / "source").mkdir()
    original = _journal(tmp_path / "source", version)
    root = tmp_path / "bare"
    store = JsonlSessionStore(root / "sessions")
    path = store.base_dir / original.name
    path.write_bytes(original.read_bytes())
    sid = path.stem
    owner = _manager(root, _RecordingLLM(), store=store)
    try:
        with (
            patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans,
            owner.foreground_execution(sid),
        ):
            with store.reader.input_snapshot(sid) as admission:
                assert admission.last_journal_id()
            assert not store._business_index.matches(sid, store.reader.version(sid))
            for i in range(2):
                event = received_input_event(
                    f"new-{i}",
                    "run",
                    {"content": f"next-{i}"},
                    request_fingerprint=str(i),
                    source={},
                )
                owner.append_received_input(sid, event)
            loaded = owner.open_for_execution(sid)
            assert scans.call_count == 1
            assert loaded.restored_rollout and loaded.restored_rollout.commit
            assert [event.uuid for event in loaded.events[-2:]] == ["new-0", "new-1"]
            assert loaded.loaded_source_version == store.reader.version(sid)
            assert store._business_index.matches(sid, loaded.loaded_source_version)
            with store.reader.snapshot(sid) as history:
                assert history.conversation_ids() == store.reader.recall_ids(sid)
            owner.start_conversation(loaded)
            assert scans.call_count == 1
        assert path.read_bytes().startswith(original.read_bytes())
    finally:
        owner.close()
    fresh = JsonlSessionStore(path.parent)
    with patch.object(fresh, "_iter_journal", side_effect=AssertionError("another scan")):
        again = fresh.load_execution(sid)
        assert [row.uuid for row in again.events].count("new-1") == 1


def test_standalone_admission_does_not_prepare_execution(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    store = JsonlSessionStore(path.parent)
    with (
        patch.object(store._receipt_execution, "begin", side_effect=AssertionError),
        store.reader.input_snapshot(path.stem) as admission,
    ):
        assert admission.last_journal_id()


def test_local_terminal_already_in_scanned_prefix_is_not_processed_twice(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    store = JsonlSessionStore(path.parent)
    original = store._business_builds.receipt_chunks
    terminal = Event("run_terminal", "late", NOW, {"run_id": "run", "status": "completed"})
    before = store.reader.version(sid)
    store.append_event(sid, terminal)
    version = store.reader.version(sid)
    store.discard_business_index(sid)
    data = path.read_bytes()[before[2] :]

    def move_once(tail: BuildTail, state: SessionReadState) -> Iterator[bytes]:
        # The writer has flushed before the reader takes its version, but
        # publishes the notification after receipt capture has started.
        store._business_builds.appended(sid, before, version, [terminal], [data], True)
        yield from original(tail, state)

    with (
        patch.object(store._business_builds, "receipt_chunks", side_effect=move_once) as captured,
        store.reader.input_snapshot(sid) as read,
    ):
        assert captured.call_count == 1
        assert read.last_journal_id() == terminal.uuid
        assert read.event(terminal.uuid) == terminal


@pytest.mark.parametrize("version", [1, 2])
def test_first_restore_and_fresh_business_and_recall_readers_share_one_scan(
    tmp_path: Path, version: int
) -> None:
    path = _seed(tmp_path, version)
    data = path.read_bytes()
    sid = path.stem
    store = JsonlSessionStore(path.parent)
    with patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans:
        loaded = store.load_execution(sid)
        assert scans.call_count == 1
        assert loaded.restored_rollout and loaded.restored_rollout.exact_continuation_candidate
    reopened = JsonlSessionStore(path.parent)
    with patch.object(reopened, "_iter_journal", side_effect=AssertionError("second scan")):
        with reopened.reader.snapshot(sid) as history:
            assert history.conversation_ids() == reopened.reader.recall_ids(sid)
            assert history.source_version == loaded.loaded_source_version
        with reopened.reader.input_snapshot(sid) as admission:
            expected = Event.from_jsonl(data.splitlines()[-1].decode("utf-8"))
            assert admission.last_journal_id() == expected.uuid
    assert path.read_bytes() == data


def test_partial_and_stale_staging_cannot_publish(tmp_path: Path) -> None:
    store = _fixture(tmp_path, automatic=False)
    store.discard_business_index("s")
    stream = store._iter_with_recall("s", SessionReadState())
    assert next(stream).uuid == "s"
    stream.close()
    assert not store._business_index.path("s").exists()

    state = SessionReadState()
    stream = store._iter_with_recall("s", state)
    assert next(stream).uuid == "s"
    writer = JsonlSessionStore(tmp_path)
    writer.append_event("s", Event("user_message", "later", NOW, {"content": "new"}))
    assert list(stream)[-1].uuid == "blank"
    assert state.source_version and not store._business_index.matches("s", state.source_version)
    with store.reader.snapshot("s") as latest:
        assert latest.conversation_ids()[-1] == "later"


def test_legacy_index_needs_locations_only(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    store = JsonlSessionStore(path.parent)
    index = store._business_index
    with store.reader.snapshot(sid) as history:
        version = history.source_version
        ids = history.conversation_ids()
    with index.database(sid) as db:
        db.execute("DROP TABLE journal_bounds")
        db.execute("DROP TABLE cold_fields")
    assert index.matches(sid, version)
    assert not index.has_execution(sid, version)
    with (
        patch.object(index, "_insert", side_effect=AssertionError("replaced display history")),
        patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans,
    ):
        session = store.load_execution(sid)
        assert session.restored_rollout and session.restored_rollout.exact_continuation_candidate
        assert index.has_execution(sid, version)
        assert store.reader.recall_ids(sid) == ids
        assert scans.call_count == 1


@pytest.mark.parametrize("damage", [False, True])
def test_checkpoint_uses_existing_admission_positions_or_rechecks_damage(
    tmp_path: Path, damage: bool
) -> None:
    path = _journal(tmp_path, 3)
    store = JsonlSessionStore(path.parent)
    sid = path.stem
    store.discard_business_index(sid)
    index = store._business_index
    with patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans:
        with store.reader.input_snapshot(sid) as received:
            assert received.last_journal_id()
        assert scans.call_count == 1
        store.append_event(
            sid,
            received_input_event(
                "new", "next", {"content": "continued"}, request_fingerprint="n", source={}
            ),
        )
        version = store.reader.version(sid)
        assert index.matches(sid, version, inputs_only=True)
        assert not index.matches(sid, version)
        if damage:
            with index.database(sid) as db:
                db.execute("DELETE FROM receipt_positions WHERE uuid='new'")
        restored = store.load_execution(sid)
        assert restored.events[-1].uuid == "new"
        assert index.has_execution(sid, version)
        assert scans.call_count == (2 if damage else 1)
        assert store.reader.recall_ids(sid)[-1] == "new"


def test_abandoned_candidate_does_not_shadow_physical_receipts(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    abandoned = Event("compaction", "draft", NOW, {}, {"rollout_commit_id": "uncommitted"})
    with path.open("ab") as f:
        f.write((abandoned.to_jsonl() + "\n").encode("utf-8"))
    store = JsonlSessionStore(path.parent)
    with store.reader.input_snapshot(sid) as originals:
        assert originals.last_journal_id() == "draft"
    loaded = store.load_execution(sid)
    assert "draft" not in {e.uuid for e in loaded.events}
    with (
        patch.object(store, "_iter_journal", side_effect=AssertionError("receipt replay")),
        store.reader.input_snapshot(sid) as after,
    ):
        assert after.last_journal_id() == "draft"
        assert after.event("draft", active=False) == abandoned


@pytest.mark.parametrize("failure", ["stage", "publish", "busy"])
def test_optional_business_failure_keeps_recovery_and_recall(tmp_path: Path, failure: str) -> None:
    store = _fixture(tmp_path)
    store.discard_business_index("s")
    index = store._business_index
    full = sqlite3.OperationalError("disk full")
    if failure == "stage":
        guard = patch.object(execution, "business_event", side_effect=full)
    elif failure == "publish":
        guard = patch.object(index, "_insert", side_effect=full)
    else:
        guard = index.building("s")
    with guard:
        session = store.load_execution("s")
        assert session.events[-1].uuid == "blank"
    assert not index.matches("s", store.reader.version("s"))
    with patch.object(store, "_iter_journal", side_effect=AssertionError("lost recall")):
        assert store.reader.recall_ids("s") == ("u", "a", "new")


def test_staging_does_not_hide_cancellation_or_source_failure(tmp_path: Path) -> None:
    store = _fixture(tmp_path, automatic=False)
    store.discard_business_index("s")
    cancelled = False
    original = execution.business_event

    def interrupt(event: Event) -> Event:
        nonlocal cancelled
        cancelled = True
        return original(event)

    def check() -> None:
        if cancelled:
            raise OSError("cancelled")

    with (
        patch.object(execution, "business_event", side_effect=interrupt),
        pytest.raises(OSError, match="cancelled"),
    ):
        store.load_execution("s", cancel_check=check)
    assert not store._business_index.path("s").exists()
    source = tmp_path / "s.jsonl"
    lines = source.read_bytes().splitlines(keepends=True)
    source.write_bytes(b"".join([*lines[:4], b"broken\n", *lines[4:]]))
    with pytest.raises(SessionCorruptError):
        store.load_execution("s")
    assert not store._business_index.path("s").exists()
