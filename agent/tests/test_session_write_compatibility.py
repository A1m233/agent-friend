"""Replay frozen historical bytes through the public journal and execution readers.

The synthetic v2 file was written by 50e1c117's unmodified SessionRolloutRecorder.
The v1 file is the inline legacy example from that revision's test_session_rollout_v2.
Neither fixture depends on the current writer, a Git checkout or a user's sessions.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import create_autospec, patch

import pytest
from agent.messages import Message
from agent.sessions import (
    Event,
    JsonlSessionStore,
    RolloutRestoreResult,
    SessionCatalog,
    SessionCorruptError,
    SessionManager,
    SessionMetadataStore,
    SessionModelHistory,
    SessionRolloutRecorder,
    SessionSearchService,
    restore_rollout,
)
from agent.system_prompt import DESKTOP_CHAT_SURFACE

from agent import MarkdownPromptBuilder, NaiveContextManager, PersonaCatalog
from llm_providers import LanguageModel, LLMTextDelta, LLMTurnDone, ProviderAssistantTurn

_SAMPLES = Path(__file__).parent / "fixtures" / "sessions"
_OLD = {1: "rollout-v1-inline.jsonl", 2: "rollout-v2-50e1c117.jsonl"}
_MODEL_ONLY = "model only"


@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "log"))


def _seed(tmp_path: Path, version: int = 2) -> Path:
    data = (_SAMPLES / _OLD[version]).read_bytes()
    sid = json.loads(data.splitlines()[0])["uuid"]
    path = tmp_path / "sessions" / f"{sid}.jsonl"
    path.parent.mkdir()
    path.write_bytes(data)
    return path


def _open(path: Path) -> tuple[SessionRolloutRecorder, RolloutRestoreResult]:
    store = JsonlSessionStore(path.parent)
    session = store.load_execution(path.stem)
    state = session.restored_rollout
    assert state is not None and state.exact_continuation_candidate
    return SessionRolloutRecorder(store, session, restored=state.commit), state


def _commit(
    writer: SessionRolloutRecorder,
    state: RolloutRestoreResult,
    *,
    terminal: bool = True,
) -> None:
    writer.commit(
        history=state.history,
        model_context=state.model_context,
        cache_epoch=state.cache_epoch,
        boundary="assistant_completed" if terminal else "provider_input_accepted",
        turn_terminal=terminal,
    )


def _stage(writer: SessionRolloutRecorder, state: RolloutRestoreResult) -> None:
    writer.stage_request(
        history=tuple(state.history.items),
        model_context=state.model_context.snapshot,
        cache_epoch=state.cache_epoch.prepare(
            persona_id=None, system_prompt="", tools=None, settings={}, model_route="{}"
        ),
        history_generation=state.history.generation,
        run_id="attempt",
    )


def _reopen(path: Path) -> RolloutRestoreResult:
    """Full replay and a fresh execution reader (possibly using a snapshot) must agree."""
    full = restore_rollout(JsonlSessionStore(path.parent).load(path.stem))
    execution = JsonlSessionStore(path.parent).load_execution(path.stem).restored_rollout
    assert execution is not None
    assert execution.disposition == full.disposition
    assert execution.runtime_blocked == full.runtime_blocked
    assert execution.exact_continuation_candidate == full.exact_continuation_candidate
    assert execution.commit == full.commit
    assert execution.history.items == full.history.items
    return full


@pytest.mark.parametrize("version", [1, 2])
def test_upgrade_preserves_bytes_sources_and_model_only_items(tmp_path: Path, version: int) -> None:
    path = _seed(tmp_path, version)
    prefix = path.read_bytes()
    writer, previous = _open(path)
    assert path.read_bytes() == prefix
    assert previous.commit is not None and previous.commit.schema_version == version
    assert [m.content for m in previous.history.items] == (
        ["accepted prefix"] if version == 1 else ["legacy question", "legacy answer", _MODEL_ONLY]
    )
    if version == 2:
        assert previous.commit.active_event_uuids == (path.stem, "legacy-input", "legacy-answer")

    for text in ("first continuation", "next continuation"):
        parent = writer.commit_id
        previous.history.append([Message(role="assistant", content=text)])
        _commit(writer, previous)
        current = path.read_bytes()
        assert current.startswith(prefix)
        delta = [json.loads(line) for line in current[len(prefix) :].splitlines()]
        items = [e["payload"]["message"] for e in delta if e["type"] == "model_transcript_item"]
        assert [item["content"] for item in items] == [text]
        assert delta[-1]["type"] == "rollout_commit"
        assert delta[-1]["payload"]["base_commit_id"] == parent
        assert delta[-1]["payload"]["schema_version"] == 3
        restored = _reopen(path)
        assert restored.exact_continuation_candidate
        assert restored.history.items == previous.history.items
        assert restored.history.active_event_uuids == previous.history.active_event_uuids
        assert restored.cache_epoch == previous.cache_epoch
        assert restored.model_context == previous.model_context
        prefix = current
        writer, previous = _open(path)
        assert path.read_bytes() == prefix


@pytest.mark.parametrize("version", [1, 2])
def test_restart_and_retry_never_adopt_an_uncommitted_candidate(
    tmp_path: Path, version: int
) -> None:
    path = _seed(tmp_path, version)
    writer, old = _open(path)
    assert old.commit is not None
    rejected = Message(role="assistant", content="same text", uuid="rejected")
    old.history.append([rejected])
    _stage(writer, old)
    prepared = path.read_bytes()
    assert json.loads(prepared.splitlines()[-1])["type"] == "rollout_request_prepared"
    for _ in range(2):
        state = _reopen(path)
        assert state.commit == old.commit
        assert tuple(state.history.items) == old.commit.messages
        assert path.read_bytes() == prepared

    # A fresh owner retries with the same text and a distinct message identity.
    writer, retry = _open(path)
    accepted = Message(role="assistant", content=rejected.content, uuid="accepted")
    retry.history.append([accepted])
    _stage(writer, retry)
    staged = path.read_bytes()
    _commit(writer, retry, terminal=False)
    committed = path.read_bytes()
    assert committed.startswith(staged)
    assert b"same text" not in committed[len(staged) :]
    for _ in range(2):
        interrupted = _reopen(path)
        assert interrupted.reason == "interrupted_turn"
        assert not interrupted.exact_continuation_candidate
        assert interrupted.history.items == [*old.commit.messages, accepted]


def test_only_complete_commit_publishes_new_history_after_a_torn_write(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    original = path.read_bytes()
    writer, state = _open(path)
    assert state.commit is not None
    state.history.append([Message(role="assistant", content="unacknowledged")])
    _commit(writer, state)
    tail = path.read_bytes()[len(original) :].splitlines(keepends=True)
    assert json.loads(tail[-1])["type"] == "rollout_commit"
    # Stop after each physical row, and inside the commit JSON itself.
    for count in range(1, len(tail)):
        path.write_bytes(original + b"".join(tail[:count]))
        restored = _reopen(path)
        assert restored.commit == state.commit
        assert tuple(restored.history.items) == state.commit.messages
    torn = original + b"".join(tail[:-1]) + tail[-1][: len(tail[-1]) // 2]
    path.write_bytes(torn)
    for _ in range(2):
        restored = _reopen(path)
        assert restored.commit == state.commit
        assert restored.disposition == "truncated_tail"
        assert not restored.exact_continuation_candidate
        assert path.read_bytes() == torn


@pytest.mark.parametrize("stage", [True, False])
def test_notification_failure_after_durable_write_does_not_duplicate_batch(
    tmp_path: Path, stage: bool
) -> None:
    path = _seed(tmp_path)
    writer, state = _open(path)
    message = Message(role="assistant", content="only once")
    state.history.append([message])
    store = writer.store
    assert isinstance(store, JsonlSessionStore)
    append = store.append_events

    def lost_ack(sid: str, events: list[Event]) -> None:
        append(sid, events)
        raise OSError("lost notification after fsync")

    with patch.object(store, "append_events", side_effect=lost_ack) as calls:
        if stage:
            _stage(writer, state)
        else:
            _commit(writer, state)
        assert calls.call_count == 1
    if stage:
        assert _reopen(path).commit == state.commit
        _commit(writer, state)
    assert _reopen(path).history.items == state.history.items
    assert path.read_bytes().count(b"only once") == 1


@pytest.mark.parametrize("damage", ["legacy_source", "message", "digest", "future", "rollback"])
def test_corruption_blocks_writes_even_after_a_cached_success(tmp_path: Path, damage: str) -> None:
    path = _seed(tmp_path)
    writer, state = _open(path)
    state.history.append([Message(role="assistant", content="new item")])
    _commit(writer, state)
    assert _reopen(path).exact_continuation_candidate
    lines = path.read_bytes().splitlines(keepends=True)
    rows = [json.loads(line) for line in lines]
    items = [i for i, event in enumerate(rows) if event["type"] == "model_transcript_item"]
    index = -1
    if damage == "legacy_source":
        index = items[0]
        rows[index]["payload"]["source_event_uuids"] = ["legacy-answer"]
    elif damage == "message":
        index = items[-1]
        rows[index]["payload"]["message"]["content"] = "bad item"
    elif damage == "digest":
        rows[index]["payload"]["commit_sha256"] = "0" * 64
    else:
        rows[index]["payload"]["schema_version"] = 99 if damage == "future" else 2
    lines[index] = json.dumps(rows[index]).encode() + b"\n"
    damaged = b"".join(lines)
    path.write_bytes(damaged)
    for _ in range(2):
        restored = _reopen(path)
        assert restored.runtime_blocked and not restored.exact_continuation_candidate
        assert restored.commit == (None if damage == "legacy_source" else state.commit)
        assert restored.disposition == (
            "incompatible_rollout_schema" if damage == "future" else "corrupt_committed_history"
        )
        with pytest.raises(SessionCorruptError):
            SessionModelHistory.from_session(
                JsonlSessionStore(path.parent).load_execution(path.stem)
            )
        assert path.read_bytes() == damaged


def _turn(path: Path, text: str, reply: str, *, edit: str | None = None) -> list[str]:
    """Drive a real cold execution owner with an offline, recording model."""
    model = create_autospec(LanguageModel, instance=True)
    model.context_window = 128000
    model.stream.return_value = iter(
        [
            LLMTextDelta(text=reply),
            LLMTurnDone(
                stop_reason="end_turn", assistant_turn=ProviderAssistantTurn(content=reply)
            ),
        ]
    )
    catalog = PersonaCatalog(external_dir=path.parent.parent / "personas")
    manager = SessionManager(
        JsonlSessionStore(path.parent),
        llm_client_factory=lambda config: model,
        prompt_builder_factory=lambda pid: MarkdownPromptBuilder(persona_id=pid, catalog=catalog),
        context_manager_factory=NaiveContextManager,
    )
    try:
        conversation = manager.start_conversation(manager.open_for_execution(path.stem))
        if edit is None:
            list(conversation.stream(text, surface=DESKTOP_CHAT_SURFACE))
        else:
            list(
                conversation.edit_resend_latest(
                    text, expected_user_content=edit, surface=DESKTOP_CHAT_SURFACE
                )
            )
        model.stream.assert_called_once()
        return [m["content"] for m in model.stream.call_args.args[0].messages]
    finally:
        manager.close()


def test_mixed_session_edit_reopen_business_views_archive_and_delete(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    original = path.read_bytes()
    first = _turn(path, "abandoned goal", "old response")
    edit = _turn(path, "corrected goal", "new response", edit="abandoned goal")
    follow_up = _turn(path, "follow up", "last response")
    assert "abandoned goal" in first
    for request in (first, edit, follow_up):
        assert request.count(_MODEL_ONLY) == 1
        assert (
            request.index("legacy question")
            < request.index("legacy answer")
            < request.index(_MODEL_ONLY)
        )
    for request in (edit, follow_up):
        assert "corrected goal" in request
        assert "abandoned goal" not in request and "old response" not in request
    assert "new response" in follow_up
    expected = path.read_bytes()
    assert expected.startswith(original)
    # The first independent v3 window must carry the model-only item. A
    # subsequent edit and another ordinary turn must not duplicate it.
    added = [json.loads(line) for line in expected[len(original) :].splitlines()]
    roots = {
        event["uuid"]
        for event in added
        if event["type"] == "rollout_segment" and event.get("meta", {}).get("independent_window")
    }
    (model_only,) = [event for event in added if _MODEL_ONLY in json.dumps(event)]
    assert model_only["type"] == "model_transcript_item"
    assert model_only["payload"]["segment_id"] in roots
    state = _reopen(path)
    assert state.exact_continuation_candidate
    store = JsonlSessionStore(path.parent)
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    manager = SessionManager(store, metadata_store=metadata)
    search = SessionSearchService(store, SessionCatalog(store, metadata))
    sid = path.stem
    try:
        visible = [
            "legacy question",
            "legacy answer",
            "corrected goal",
            "new response",
            "follow up",
            "last response",
        ]
        assert [e.payload["content"] for e in manager.reader.recall_text(sid).events] == visible
        page, before = manager.query(sid).page_events(turn_limit=3)
        assert before is None
        assert [
            e.payload["content"] for e in page if e.type in {"user_message", "assistant_message"}
        ] == visible
        assert search.search("legacy answer").message_total == 1
        assert search.search("new response").message_total == 1
        assert search.search("old response").message_total == 0
        assert search.search(_MODEL_ONLY).message_total == 0
        audit = manager.diagnostic_export(sid, turn_limit=None)
        assert _MODEL_ONLY not in json.dumps(audit)
        assert {"legacy-input", "legacy-answer"} <= {e["uuid"] for e in audit["events"]}
        assert {"old response", "new response"} <= {
            e["payload"]["content"] for e in audit["events"] if e["type"] == "assistant_message"
        }
        manager.archive(sid)
        assert manager.is_archived(sid)
        manager.unarchive(sid)
        assert not manager.is_archived(sid)
        assert path.read_bytes() == expected
        assert _reopen(path).history.items == state.history.items
        manager.delete(sid)
        assert not path.exists()
        assert search.search("legacy answer").message_total == 0
    finally:
        manager.close()


@pytest.mark.parametrize("boundary", ["rollout_request_prepared", "rollout_commit"])
def test_writer_process_exits_after_sync_before_ack(tmp_path: Path, boundary: str) -> None:
    path = _seed(tmp_path)
    original = path.read_bytes()
    before = _reopen(path)
    # Exit inside append_events without releasing the lease or publishing in-memory
    # state. The next process can rely only on the old journal and the fsynced tail.
    child = """
import os, sys
from pathlib import Path
from agent.messages import Message
from agent.sessions import JsonlSessionStore, SessionRolloutRecorder
path = Path(sys.argv[1])
store = JsonlSessionStore(path.parent)
session = store.load_execution(path.stem)
lease = store.acquire_writer_lease(path.stem)
state = session.restored_rollout
assert state.exact_continuation_candidate
writer = SessionRolloutRecorder(store, session, state.commit)
append = store.append_events
def interrupt(sid, events):
    append(sid, events)
    if events[-1].type == sys.argv[2]:
        os._exit(27)
store.append_events = interrupt
state.history.items.insert(1, Message(role="assistant", content="interrupted splice"))
writer.stage_request(
    history=tuple(state.history.items), model_context=state.model_context.snapshot,
    cache_epoch=state.cache_epoch.prepare(
        persona_id=None, system_prompt="", tools=None, settings={}, model_route="{}"
    ),
    history_generation=state.history.generation, run_id="attempt",
)
writer.commit(history=state.history, model_context=state.model_context,
              cache_epoch=state.cache_epoch, boundary="provider_input_accepted", turn_terminal=False)
"""
    result = subprocess.run(
        [sys.executable, "-c", child, str(path), boundary],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 27, result.stderr
    current = path.read_bytes()
    assert current.startswith(original) and current.count(b"interrupted splice") == 1
    assert json.loads(current.splitlines()[-1])["type"] == boundary
    for _ in range(2):
        store = JsonlSessionStore(path.parent)
        lease = store.acquire_writer_lease(path.stem)
        lease.release()
        after = _reopen(path)
        if boundary == "rollout_request_prepared":
            assert after.commit == before.commit
            assert after.history.items == before.history.items
        else:
            assert after.reason == "interrupted_turn"
            assert after.history.items[1].content == "interrupted splice"
            assert after.history.items[:1] + after.history.items[2:] == before.history.items
        assert path.read_bytes() == current
