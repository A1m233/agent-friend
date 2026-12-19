"""Partial journal writes and late provider replies must leave no active checkpoint."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent.context.errors import ContextCompactionUnavailableError
from agent.sessions import (
    Event,
    Session,
    SessionCacheEpoch,
    SessionModelContext,
    SessionModelHistory,
    SessionRolloutRecorder,
    rollout_encoding,
)
from agent.sessions.maintenance import compact_session
from agent.sessions.store import JsonlSessionStore

from .test_conversation_steering import Model, setup_turn

NOW = datetime(2026, 12, 18, tzinfo=UTC)


def test_request_checks_do_not_reencode_already_compacted_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Session.new("test", "default", "fake")
    session.use_committed_history()
    for index in range(1000):
        session.append(Event("assistant_message", f"old-{index}", NOW, {"content": "old"}))
    initial, _ = session.compaction_anchor()
    encoded: list[object] = []
    original = rollout_encoding._canonical_bytes

    def observe(value: object) -> bytes:
        encoded.append(value)
        return original(value)

    monkeypatch.setattr(rollout_encoding, "_canonical_bytes", observe)
    session.append(Event("user_input_received", "new", NOW, {"content": "continue"}))
    assert session.compaction_anchor()[0] == initial
    session.append(Event("input_applied", "apply", NOW, {"message_ids": ["new"]}, {"run_id": "r"}))
    current = session.compaction_anchor()
    assert current[0] != initial
    assert session.compaction_anchor() == current
    assert encoded == [("new",)]


def test_warm_append_and_import_hide_a_candidate_without_its_commit(tmp_path: Path) -> None:
    session = Session.new("test", "default", "fake")
    sid = session.session_id
    first = JsonlSessionStore(tmp_path / "first")
    first.create(session)
    with first.reader.snapshot(sid) as read:
        assert read.latest("compaction") is None
    candidate = Event(
        "compaction", "unpublished", NOW, {"summary": "private"}, {"rollout_commit_id": "missing"}
    )
    first.append_event(sid, candidate)
    session.append(candidate)
    imported = JsonlSessionStore(tmp_path / "imported")
    imported.create(session)
    for store in (first, imported):
        assert store.load_business(sid).latest_compaction() is None
        with store.reader.snapshot(sid) as read:
            assert read.latest("compaction") is None
        assert b"unpublished" in store._path(sid).read_bytes()


def _write_context(root: Path) -> tuple[Path, str]:
    store = JsonlSessionStore(root)
    session = Session.new("test", "default", "fake", session_id="context")
    store.create(session)
    recorder = SessionRolloutRecorder(store, session)
    history = SessionModelHistory.from_session(session)
    epoch = SessionCacheEpoch()
    for index in range(2):
        history.note_active_events(session)
        recorder.commit(
            history=history,
            model_context=SessionModelContext(),
            cache_epoch=epoch,
            boundary="provider_input_accepted",
            turn_terminal=False,
            context_events=[
                Event("compaction", f"summary-{index}", NOW, {"summary": f"round {index}"}),
                Event("tool_context_edit", f"edit-{index}", NOW, {"cleared_result_uuids": []}),
            ],
        )
    return store._path(session.session_id), session.session_id


@pytest.mark.parametrize("cut", ["summary-1", "edit-1", None])
def test_partial_context_batch_never_advances_business_or_execution_views(
    tmp_path: Path, cut: str | None
) -> None:
    path, sid = _write_context(tmp_path)
    if cut:
        rows = path.read_bytes().splitlines(keepends=True)
        end = next(i for i, row in enumerate(rows) if Event.from_jsonl(row.decode()).uuid == cut)
        path.write_bytes(b"".join(rows[: end + 1]))
    store = JsonlSessionStore(tmp_path)
    # Business facts written independently after the process restarted still count.
    store.append_event(sid, Event("run_started", "later", NOW, {}))
    expected = "0" if cut else "1"
    for session in [store.load(sid), store.load_business(sid), store.load_execution(sid)]:
        checkpoint = session.latest_compaction()
        edit = session.latest_tool_context_edit()
        assert checkpoint and checkpoint.uuid == f"summary-{expected}"
        assert edit and edit.uuid == f"edit-{expected}"
        assert checkpoint.meta["rollout_commit_id"] == edit.meta["rollout_commit_id"]
        assert session.raw_event_by_id("later")
    with store.reader.snapshot(sid) as read:
        latest = read.latest("compaction")
        assert latest and latest.uuid == f"summary-{expected}"
    if cut:
        assert compact_session(store, sid, apply=True)["equivalent"]
        assert any(
            Event.from_jsonl(row).uuid == cut for row in path.read_text("utf-8").splitlines()
        )
        assert store.load(sid).raw_event_by_id(cut) is None


@pytest.mark.parametrize("corruption", ["unbound", "broken_commit", "wrong_parent"])
def test_incomplete_binding_does_not_advance_summary_on_business_read(
    tmp_path: Path, corruption: str
) -> None:
    path, sid = _write_context(tmp_path)
    rows = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    if corruption == "unbound":
        next(row for row in rows if row["uuid"] == "summary-1")["meta"] = {}
    elif corruption == "broken_commit":
        rows[-1]["payload"]["commit_sha256"] = "damaged"
    else:
        next(row for row in rows if row["uuid"] == "edit-1")["meta"]["rollout_parent_commit_id"] = (
            "wrong"
        )
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    store = JsonlSessionStore(tmp_path)
    business = store.load_business(sid)
    assert business.raw_event_by_id("summary-0") and business.raw_event_by_id("edit-0")
    assert not business.raw_event_by_id("summary-1") and not business.raw_event_by_id("edit-1")
    restored = store.load_execution(sid).restored_rollout
    assert restored is not None and restored.runtime_blocked


@pytest.mark.parametrize("timing", ["before_send", "after_send"])
def test_adoption_invalidates_a_request_even_without_compaction(
    tmp_path: Path, timing: str
) -> None:
    conversation, _ = setup_turn(tmp_path, Model(False))
    execution = conversation.execution()
    messages = execution.context.assemble()
    pending = execution.pending
    pending.prepare_history(messages, tools=None, settings={})
    history = conversation._session_model_history
    before = history.snapshot()
    session = conversation.session
    session.append(Event("user_input_received", "correction", NOW, {"content": "停下"}))
    pending.validate_pending_compaction_source()
    if timing == "after_send":
        pending.stage()
    session.append(
        Event("input_applied", "adopt", NOW, {"message_ids": ["correction"]}, {"run_id": "r"})
    )
    with pytest.raises(ContextCompactionUnavailableError) as failed:
        if timing == "before_send":
            pending.stage()
        else:
            pending.accept()
    assert failed.value.reason == "source_changed"
    assert history.items == before and pending.model_history is None
    history.reconcile(session)
    assert [item.uuid for item in history.items].count("correction") == 1
