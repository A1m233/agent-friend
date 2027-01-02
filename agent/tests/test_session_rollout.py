from __future__ import annotations

import copy
import json
import multiprocessing
import os
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, ClassVar, cast
from unittest.mock import create_autospec

import pytest
from agent.computer_use.outcomes import BatchProgress
from agent.conversation_events import ToolCallResult
from agent.messages import Message
from agent.sessions import (
    CacheEnvelopeState,
    Event,
    Session,
    SessionCacheEpoch,
    SessionModelContext,
    SessionModelHistory,
    SessionRolloutRecorder,
    SessionWriterConflictError,
    restore_rollout,
)
from agent.sessions.query import CancelCheck
from agent.sessions.recovery import ToolTransactionReconciler
from agent.system_prompt import DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE
from llm_providers.request_witness import witness_from_body

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    AgentError,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    SessionCorruptError,
    SessionManager,
    SessionPersistError,
    ToolRegistry,
    ToolResult,
)
from llm_providers import (
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
    ModelResponse,
    ProviderAssistantTurn,
    ProviderToolCall,
)
from memory import Memory, MemoryContext

from .legacy_execution import create_legacy_snapshot, try_legacy_snapshot


@dataclass
class _RecordingLLM:
    replies: list[str] = field(default_factory=lambda: ["ok"])
    received: list[list[dict[str, Any]]] = field(default_factory=list)
    context_window: int = 128000

    def generate(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("stream expected")

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.received.append(copy.deepcopy(request.messages))
        reply = self.replies[min(len(self.received) - 1, len(self.replies) - 1)]
        yield LLMTextDelta(text=reply)
        yield LLMTurnDone(
            stop_reason="end_turn",
            assistant_turn=ProviderAssistantTurn(content=reply),
        )


@dataclass
class _ToolLoopLLM:
    received: list[list[dict[str, Any]]] = field(default_factory=list)
    context_window: int = 128000

    def generate(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("stream expected")

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.received.append(copy.deepcopy(request.messages))
        if len(self.received) == 1:
            yield LLMToolCallDelta(
                index=0,
                tool_call_id="call-1",
                tool_name="counting_echo",
                args_json_delta='{"message":"hello"}',
            )
            yield LLMTurnDone(
                stop_reason="tool_use",
                assistant_turn=ProviderAssistantTurn(
                    content=None,
                    tool_calls=(
                        ProviderToolCall(
                            index=0,
                            tool_call_id="call-1",
                            tool_name="counting_echo",
                            arguments_json='{"message":"hello"}',
                        ),
                    ),
                ),
            )
            return
        yield LLMTextDelta(text="tool complete")
        yield LLMTurnDone(
            stop_reason="end_turn",
            assistant_turn=ProviderAssistantTurn(content="tool complete"),
        )


class _CountingEcho:
    tool_access = "query"
    name: ClassVar[str] = "counting_echo"
    description: ClassVar[str] = "Echo once."
    parameters_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"message": {"type": "string"}},
        "required": ["message"],
        "additionalProperties": False,
    }

    def __init__(self) -> None:
        self.invocations = 0

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        self.invocations += 1
        return ToolResult(text=str(args["message"]))


class _BlockingCountingEcho(_CountingEcho):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()
        self.completed = threading.Event()

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        self.invocations += 1
        self.started.set()
        self.release.wait(timeout=2)
        self.completed.set()
        return ToolResult(text=str(args["message"]))


@dataclass
class _SequencedMemory:
    values: list[MemoryContext]

    def retrieve(self, *_args: Any, **_kwargs: Any) -> MemoryContext:
        if not self.values:
            return MemoryContext.empty()
        return self.values.pop(0)

    def observe(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def _manager(
    root: Path,
    llm: _RecordingLLM | _ToolLoopLLM,
    *,
    memory: _SequencedMemory | None = None,
    registry: ToolRegistry | None = None,
    store: JsonlSessionStore | None = None,
    message_renderer: Any = None,
    **manager_kwargs: Any,
) -> SessionManager:
    catalog = PersonaCatalog(external_dir=root / "personas")
    return SessionManager(
        store=store or JsonlSessionStore(root / "sessions"),
        llm_client_factory=lambda _config: llm,
        prompt_builder_factory=lambda persona_id: MarkdownPromptBuilder(
            persona_id=persona_id,
            catalog=catalog,
        ),
        context_manager_factory=NaiveContextManager,
        memory=cast(Any, memory),
        tool_registry=registry,
        message_renderer=message_renderer,
        **manager_kwargs,
    )


def _create(manager: SessionManager, *, title: str = "rollout") -> str:
    return manager.create(
        persona="default",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        model="deepseek/deepseek-chat",
        title=title,
    ).session_id


def _run(manager: SessionManager, session_id: str, text: str) -> None:
    conversation = manager.start_conversation(manager.open(session_id))
    list(conversation.stream(text, surface=DESKTOP_CHAT_SURFACE))


def test_background_prepare_reuses_verified_input_without_second_load_or_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    first = _manager(tmp_path, _RecordingLLM())
    sid = _create(first)
    _run(first, sid, "first")
    first.close()
    model = _RecordingLLM()
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, model, store=store)
    try:
        before = (tmp_path / "sessions" / f"{sid}.jsonl").read_bytes()
        manager.prepare_execution(sid)
        deadline = time.monotonic() + 3
        while manager.preparation_status(sid) == "preparing" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert manager.preparation_status(sid) == "ready"
        assert not model.received
        assert (tmp_path / "sessions" / f"{sid}.jsonl").read_bytes() == before

        def forbidden(*args: object, **kwargs: object) -> None:
            raise AssertionError("prepared history must not be loaded/hashed again")

        monkeypatch.setattr(store, "load_execution", forbidden)
        monkeypatch.setattr(store, "_hash_source", forbidden)
        conversation = manager.start_conversation(manager.open_for_execution(sid))
        list(conversation.stream("second", surface=DESKTOP_CHAT_SURFACE))
        assert len(model.received) == 1
        assert any(item.get("content") == "first" for item in model.received[0])
        assert any(item.get("content") == "second" for item in model.received[0])
    finally:
        manager.close()


def _open_cached(manager: SessionManager, session_id: str) -> Session:
    loaded = manager.open_for_execution(session_id)
    assert loaded.execution_snapshot_digest is not None
    return loaded


def test_scheduled_turn_preempts_preload_started_during_cold_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    model = _RecordingLLM()
    manager = _manager(tmp_path, model, store=store)
    sid = _create(manager)
    foreground = threading.current_thread()
    preload_holds_lease = threading.Event()
    finish_preload = threading.Event()
    preload_resumed = threading.Event()
    load = store.load_execution

    def overlap(session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        if threading.current_thread() is foreground:
            assert manager.prepare_execution(sid) == "preparing"
            assert preload_holds_lease.wait(5)
        else:
            # The worker enters the loader only after acquiring the real file lock.
            preload_holds_lease.set()
            finish_preload.wait(10)
            preload_resumed.set()
        return load(session_id, cancel_check=cancel_check)

    monkeypatch.setattr(store, "load_execution", overlap)
    try:
        conv = manager.start_conversation(manager.open_for_execution(sid))
        assert not preload_resumed.is_set()
        finish_preload.set()
        list(
            conv.stream(
                "daily",
                user_event_id="scheduled:daily",
                request_source={
                    "kind": "scheduled_task",
                    "task_id": "daily",
                    "occurrence_id": "daily",
                },
            )
        )
        assert len(model.received) == 1
        assert [
            event.uuid for event in manager.query(sid).events if event.type == "user_message"
        ] == ["scheduled:daily"]
    finally:
        finish_preload.set()
        manager.close()


def _hold_foreign_writer(root: Path, sid: str, pipe: Connection) -> None:
    lease = JsonlSessionStore(root).acquire_writer_lease(sid)
    try:
        pipe.send("locked")
        pipe.recv()
    finally:
        lease.release()
        pipe.close()


def test_execution_respects_writer_lease_held_by_another_process(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _RecordingLLM())
    sid = _create(manager)
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    owner = ctx.Process(target=_hold_foreign_writer, args=(tmp_path / "sessions", sid, child))
    owner.start()
    child.close()
    try:
        assert parent.poll(30) and parent.recv() == "locked"
        with pytest.raises(SessionWriterConflictError):
            manager.start_conversation(manager.open_for_execution(sid))
        parent.send("release")
        owner.join(10)
        assert owner.exitcode == 0
        assert manager.start_conversation(manager.open_for_execution(sid)).session.session_id == sid
    finally:
        parent.close()
        if owner.is_alive():
            owner.terminate()
            owner.join()
        manager.close()


def test_scheduled_source_reaches_provider_and_survives_followup_and_restart(
    tmp_path: Path,
) -> None:
    llm = _RecordingLLM()
    manager = _manager(tmp_path, llm)
    sid = _create(manager)
    conv = manager.start_conversation(manager.open(sid))
    list(conv.stream("接下来的自动检查先忽略"))
    source = {
        "kind": "scheduled_task",
        "task_id": "task-a",
        "task_name": "每日检查",
        "occurrence_id": "occ-a",
        "trigger_kind": "scheduled",
        "scheduled_at_utc": "2026-10-18T06:00:00Z",
    }
    list(conv.stream("执行检查", user_event_id="scheduled:occ-a", request_source=source))
    list(conv.stream("现在可以手动执行检查"))
    for request in llm.received[1:]:
        sourced = [m for m in request if "<agent_friend_request_source" in str(m.get("content"))]
        assert len(sourced) == 1
        assert sourced[0]["role"] == "user"
        assert sourced[0]["content"].endswith("执行检查")
        assert '"task_id": "task-a"' in sourced[0]["content"]
        assert any(m.get("content") == "接下来的自动检查先忽略" for m in request)
    assert llm.received[-1][-1]["content"] == "现在可以手动执行检查"
    assert [e.payload["content"] for e in conv.session.events if e.type == "user_message"] == [
        "接下来的自动检查先忽略",
        "执行检查",
        "现在可以手动执行检查",
    ]
    list(
        conv.stream(
            "执行检查",
            user_event_id="scheduled:occ-b",
            request_source={**source, "task_id": "task-b", "occurrence_id": "occ-b"},
        )
    )
    manager.close()
    cold_llm = _RecordingLLM()
    cold_manager = _manager(tmp_path, cold_llm)
    _run(cold_manager, sid, "回顾来源")
    assert (
        sum("<agent_friend_request_source" in str(m.get("content")) for m in cold_llm.received[0])
        == 2
    )
    sourced = [
        m["content"]
        for m in cold_llm.received[0]
        if "<agent_friend_request_source" in str(m.get("content"))
    ]
    assert '"task_id": "task-a"' in sourced[0]
    assert '"task_id": "task-b"' in sourced[1]
    cold_manager.close()


def test_scheduled_source_is_not_duplicated_during_tool_continuation(tmp_path: Path) -> None:
    llm = _ToolLoopLLM()
    manager = _manager(tmp_path, llm, registry=ToolRegistry([_CountingEcho()]))
    sid = _create(manager)
    conv = manager.start_conversation(manager.open(sid))
    list(conv.stream("执行检查", request_source={"kind": "scheduled_task", "task_name": "检查"}))
    assert len(llm.received) == 2
    assert all(
        sum("<agent_friend_request_source" in str(m.get("content")) for m in req) == 1
        for req in llm.received
    )
    manager.close()


def test_execution_load_keeps_business_events_and_verified_current_context(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    _run(manager, sid, "first")
    _run(manager, sid, "second")
    manager.close()
    full = store.load(sid)
    expected = restore_rollout(full)

    compact = store.load_execution(sid)
    actual = compact.restored_rollout
    assert actual is not None
    assert actual.disposition == expected.disposition
    assert actual.commit == expected.commit
    assert compact.active_events == full.active_events
    assert all(not e.type.startswith("rollout_") for e in compact.events)
    assert not any(e.type == "model_transcript_item" for e in compact.events)

    reader = compact.journal_reader
    assert reader is not None
    assert list(reader()) == full.events
    next_manager = _manager(tmp_path, _RecordingLLM(), store=store)
    conversation = next_manager.start_conversation(compact)
    list(conversation.stream("third", surface=DESKTOP_CHAT_SURFACE))
    assert compact.restored_rollout is None
    assert not any(e.type == "rollout_commit" for e in conversation.session.events)
    next_manager.close()
    final = store.load_execution(sid)
    assert final.restored_rollout is not None
    assert final.restored_rollout.disposition == "exact"
    assert [e.payload["content"] for e in final.active_events if e.type == "user_message"] == [
        "first",
        "second",
        "third",
    ]


def test_preempted_legacy_snapshot_read_stops_before_reencoding_or_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.sessions import execution_cache

    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    _run(manager, sid, "first")
    manager.close()
    session = store.load(sid)
    assert create_legacy_snapshot(store, session, restore_rollout(session).commit)
    cold = JsonlSessionStore(store.base_dir)
    path = cold._execution_cache.path(sid)
    read_bytes = Path.read_bytes
    cancelled = False

    def read_then_cancel(source: Path) -> bytes:
        nonlocal cancelled
        data = read_bytes(source)
        if source == path:
            cancelled = True
        return data

    def check() -> None:
        nonlocal cancelled
        if cancelled:
            cancelled = False
            raise OSError("preempted")

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("cancelled preload continued snapshot work or replayed the journal")

    monkeypatch.setattr(Path, "read_bytes", read_then_cancel)
    monkeypatch.setattr(execution_cache, "_encode", forbidden)
    monkeypatch.setattr(cold, "iter_events", forbidden)
    with pytest.raises(OSError, match="preempted"):
        try_legacy_snapshot(cold, sid, cancel_check=check)


def test_persistent_execution_hit_skips_full_replay_and_keeps_exact_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    _run(manager, sid, "first")
    manager.close()
    expected = restore_rollout(store.load(sid))
    cold = JsonlSessionStore(store.base_dir)

    def no_replay(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("verified checkpoint should skip full replay and full hashing")

    monkeypatch.setattr(cold, "iter_events", no_replay)
    monkeypatch.setattr(cold, "_hash_source", no_replay)
    loaded = cold.load_execution(sid)
    actual = loaded.restored_rollout
    assert actual is not None and actual.disposition == "exact"
    assert actual.commit == expected.commit
    assert actual.history.items == expected.history.items
    observation = cold.execution_cache_observation(sid)
    assert observation is not None and observation.status == "hit"
    assert observation.snapshot_bytes == 0 and not (store.base_dir / ".execution").exists()
    path = store._path(sid)
    marker = cold._checkpoints.read(sid, cold._source_version(path))
    assert marker is not None
    start, end = marker.start, marker.end
    with path.open("rb") as source:
        header = len(source.readline())
    anchors = min(8192, end)
    if end != path.stat().st_size:
        anchors += min(8192, path.stat().st_size)
    # The decoder also checks the preceding newline. At most the short
    # pre-checkpoint prefix is needed to verify the physical parent.
    required = anchors + header + 1 + path.stat().st_size - start
    assert required <= observation.source_bytes <= required + start


def test_terminal_is_durable_without_snapshot_even_if_projection_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    conversation = manager.start_conversation(
        manager.open_for_execution(sid), post_turn_external=True
    )
    list(conversation.stream("first"))
    assert not list((store.base_dir / ".execution").glob("*.json"))
    assert conversation.append_run_terminal_event(
        run_id="run-1", status="completed", reason_code="completed", owner_runtime_instance_id="rt"
    )
    assert not (store.base_dir / ".execution").exists()
    assert JsonlSessionStore(store.base_dir).load(sid).events[-1].type == "run_terminal"
    attempts = []

    def failed_publish(*args: Any, **kwargs: Any) -> None:
        attempts.append(True)
        raise OSError("cache disk unavailable")

    monkeypatch.setattr(store._business_index, "advance", failed_publish)
    assert conversation.append_run_terminal_event(
        run_id="run-2", status="completed", reason_code="completed", owner_runtime_instance_id="rt"
    )
    assert conversation.session.events[-1].payload["status"] == "completed"
    manager.close()
    assert attempts and not (store.base_dir / ".execution").exists()
    cold = JsonlSessionStore(store.base_dir).load_execution(sid)
    assert [e.payload["run_id"] for e in cold.events if e.type == "run_terminal"] == [
        "run-1",
        "run-2",
    ]


def test_cold_cache_keeps_current_memory_and_surface_preparation(
    tmp_path: Path,
) -> None:
    first = _manager(
        tmp_path,
        _RecordingLLM(),
        memory=_SequencedMemory([MemoryContext(rendered="old-memory-recall", items=[])]),
    )
    sid = _create(first)
    _run(first, sid, "first")
    first.close()
    cold_store = JsonlSessionStore(tmp_path / "sessions")
    llm = _RecordingLLM()
    second = _manager(
        tmp_path,
        llm,
        store=cold_store,
        memory=_SequencedMemory([MemoryContext(rendered="new-memory-recall", items=[])]),
    )
    conversation = second.start_conversation(second.open_for_execution(sid))
    observation = cold_store.execution_cache_observation(sid)
    assert observation is not None and observation.status == "hit"
    list(conversation.stream("second", surface=IM_QQ_SURFACE))
    wire = str(llm.received[-1])
    assert "old-memory-recall" in wire and "new-memory-recall" in wire
    assert conversation._session_model_context.snapshot.surface == IM_QQ_SURFACE
    second.close()


def test_append_invalidates_execution_snapshot_and_delete_cleans_cache(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    _run(manager, sid, "first")
    manager.close()
    session = store.load(sid)
    assert create_legacy_snapshot(store, session, restore_rollout(session).commit)
    cold = JsonlSessionStore(store.base_dir)
    event = Event(
        type="user_message", uuid="late-input", ts=datetime.now(UTC), payload={"content": "later"}
    )
    cold.append_event(sid, event)
    loaded = cold.load_execution(sid)
    assert loaded.restored_rollout is not None
    assert loaded.restored_rollout.disposition == "interrupted"
    assert loaded.events[-1] == event
    cold.delete(sid)
    assert not list((store.base_dir / ".execution").glob("*.json"))


def test_cache_revalidates_under_writer_lease_and_releases_it_on_source_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=original_store)
    sid = _create(manager)
    _run(manager, sid, "first")
    manager.close()
    cold = JsonlSessionStore(original_store.base_dir)
    restarted = _manager(tmp_path, _RecordingLLM(), store=cold)
    loaded = restarted.open_for_execution(sid)
    version = loaded.loaded_source_version
    assert version is not None and loaded.execution_snapshot_digest is not None
    path = cold.base_dir / f"{sid}.jsonl"
    info = path.stat()
    source = path.read_bytes()
    altered = source.replace(b'"session_meta"', b'"session_fail"', 1)
    assert altered != source and len(altered) == len(source)
    path.write_bytes(altered)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    # Also mask change-time differences on platforms that expose ctime rather
    # than birthtime, so this regression specifically exercises full byte proof.
    monkeypatch.setattr(cold, "_source_version", lambda _path: version)
    monkeypatch.setattr(cold, "_handle_version", lambda _handle, _path: version)
    with pytest.raises(SessionCorruptError):
        restarted.start_conversation(loaded)
    lease = JsonlSessionStore(cold.base_dir).acquire_writer_lease(sid)
    lease.release()
    assert restarted.resident_states() == {}


def test_warm_turn_maintains_source_hash_without_reading_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hashlib import sha256

    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    _run(manager, sid, "first")

    def no_read(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("warm cache maintenance must hash appended bytes only")

    monkeypatch.setattr(store, "iter_events", no_read)
    monkeypatch.setattr(store, "_hash_source", no_read)
    monkeypatch.setattr(store, "_validate_append_tail", no_read)
    conversation = manager.start_conversation(manager.open_for_execution(sid))
    list(conversation.stream("second", surface=DESKTOP_CHAT_SURFACE))
    manager.close()
    path = store._path(sid)
    digest = store._source_digests.digest(sid, store._source_version(path))
    assert digest == sha256(path.read_bytes()).hexdigest()
    assert not (store.base_dir / ".execution").exists()
    fresh = JsonlSessionStore(store.base_dir)
    loaded = fresh.load_execution(sid)
    assert loaded.restored_rollout is not None and loaded.restored_rollout.disposition == "exact"
    observation = fresh.execution_cache_observation(sid)
    assert observation is not None and observation.status == "hit"


@pytest.mark.parametrize("silent", [False, True])
def test_direct_system_turn_recovers_from_journal_after_generator_completion(
    tmp_path: Path, silent: bool
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    conversation = manager.start_conversation(manager.open_for_execution(sid))
    list(
        conversation.dispatch_system_turn(
            source_kind="test",
            system_prompt_addendum="test input",
            output_visibility="memory_only" if silent else "user",
        )
    )
    manager.close()
    cold = JsonlSessionStore(store.base_dir)
    cached = cold.load_execution(sid)
    expected = restore_rollout(cold.load(sid))
    assert cached.restored_rollout is not None
    assert cached.restored_rollout.commit == expected.commit
    assert not (store.base_dir / ".execution").exists()
    observation = cold.execution_cache_observation(sid)
    assert observation is not None and observation.status == "hit"


def test_compact_history_rewrite_recovers_same_verified_prefix(tmp_path: Path) -> None:
    from agent.sessions.turn_origin import history_before_rewrite

    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    _run(manager, sid, "first")
    _run(manager, sid, "second")
    manager.close()
    full, compact = store.load(sid), store.load_execution(sid)
    target = [e for e in full.active_events if e.type == "user_message"][-1]
    prefix = full.active_events[: full.active_events.index(target)]
    expected = history_before_rewrite(full, target.uuid, prefix)
    assert history_before_rewrite(compact, target.uuid, prefix) == expected


@pytest.mark.parametrize("published", [False, True])
def test_edit_batch_recovers_only_the_published_model_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: bool
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    llm = _RecordingLLM()
    manager = _manager(tmp_path, llm, store=store)
    sid = _create(manager)
    _run(manager, sid, "keep this turn")
    _run(manager, sid, "old question")
    conv = manager.start_conversation(manager.open_for_execution(sid))
    session = conv.session
    before = [event.uuid for event in session.events]
    model_calls = len(llm.received)
    memory = create_autospec(Memory, instance=True)
    monkeypatch.setattr(conv, "_memory", memory)
    append = store.append_events
    batches: list[list[Event]] = []

    def fail_edit(session_id: str, records: list[Event]) -> None:
        if records[0].type != "turn_rewrite":
            append(session_id, records)
            return
        batches.append(records)
        assert [event.uuid for event in session.events] == before
        if published:
            append(session_id, records)
        raise OSError("lost edit acknowledgement")

    monkeypatch.setattr(store, "append_events", fail_edit)
    try:
        with pytest.raises(OSError, match="lost edit acknowledgement"):
            list(conv.edit_resend_latest("changed question", expected_user_content="old question"))
        assert len(batches) == 1
        marker, *body, commit = batches[0]
        user = next(event for event in body if event.type == "user_message")
        assert marker.payload["replacement_user_uuid"] == user.uuid
        assert commit.type == "rollout_commit"
        assert commit.payload["boundary"] == "user_input_accepted"
        assert [event.uuid for event in session.events] == before
        assert len(llm.received) == model_calls
        memory.prepare_source_rewrite.assert_called_once_with(
            sid,
            marker.uuid,
            set(marker.payload["inactive_event_uuids"]),
            source_order=before,
            creation_identity=session.created_at.isoformat(),
        )
        if published:
            memory.finish_source_rewrite.assert_called_once_with(sid, marker.uuid)
            memory.abort_source_rewrite.assert_not_called()
        else:
            memory.abort_source_rewrite.assert_called_once_with(sid, marker.uuid)
            memory.finish_source_rewrite.assert_not_called()
    finally:
        manager.close()
    reopened = JsonlSessionStore(tmp_path / "sessions").load_execution(sid)
    assert reopened.restored_rollout is not None
    expected = ["keep this turn", "changed question" if published else "old question"]
    assert [m.content for m in reopened.messages if m.role == "user"] == expected
    historical_inputs = ["keep this turn", "old question", "changed question"]
    assert [
        m.content
        for m in reopened.restored_rollout.history.items
        if m.role == "user" and m.content in historical_inputs
    ] == expected
    next_llm = _RecordingLLM()
    restarted = _manager(tmp_path, next_llm)
    try:
        _run(restarted, sid, "next")
        assert [
            item["content"]
            for item in next_llm.received[-1]
            if item["role"] == "user" and item["content"] in historical_inputs
        ] == expected
    finally:
        restarted.close()


def test_edit_reuses_verified_prefix_from_accepted_resident_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    try:
        _run(manager, sid, "first")
        _run(manager, sid, "second")
        conv = manager.start_conversation(manager.open_for_execution(sid))
        session = conv.session

        def forbid_replay() -> Iterator[Event]:
            raise AssertionError("resident edit unexpectedly replayed the journal")

        monkeypatch.setattr(session, "journal_reader", forbid_replay)
        list(conv.edit_resend_latest("edited second", run_id="edit-1"))
        assert [m.content for m in session.messages if m.role == "user"] == [
            "first",
            "edited second",
        ]
        with pytest.raises(AgentError, match="已有编辑记录"):
            list(conv.edit_resend_latest("repeat", run_id="edit-1"))
        list(conv.edit_resend_latest("edited again", run_id="edit-2"))
        assert len([event for event in session.events if event.type == "turn_rewrite"]) == 2
        assert [m.content for m in session.messages if m.role == "user"] == [
            "first",
            "edited again",
        ]
    finally:
        manager.close()


@pytest.mark.parametrize("before_publish", [True, False])
def test_cancel_edit_at_publication_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before_publish: bool
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    llm = _RecordingLLM()
    manager = _manager(tmp_path, llm, store=store)
    sid = _create(manager)
    try:
        _run(manager, sid, "old")
        conv = manager.start_conversation(manager.open_for_execution(sid))
        memory = create_autospec(Memory, instance=True)
        monkeypatch.setattr(conv, "_memory", memory)
        cancelled = threading.Event()
        if before_publish:
            memory.prepare_source_rewrite.side_effect = lambda *args, **kwargs: cancelled.set()
        else:
            conv.set_input_accepted_callback(cancelled.set)

        def check() -> None:
            if cancelled.is_set():
                raise RuntimeError("cancelled edit")

        with pytest.raises(RuntimeError, match="cancelled edit"):
            list(conv.edit_resend_latest("new", cancel_check=check))
        assert len(llm.received) == 1
        session = JsonlSessionStore(tmp_path / "sessions").load_execution(sid)
        assert [m.content for m in session.messages if m.role == "user"] == [
            "old" if before_publish else "new"
        ]
        if before_publish:
            memory.abort_source_rewrite.assert_called_once()
        else:
            memory.finish_source_rewrite.assert_called_once()
    finally:
        manager.close()


def test_execution_load_validates_corruption_after_rejected_commit(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    _run(manager, sid, "first")
    manager.close()
    path = tmp_path / "sessions" / f"{sid}.jsonl"
    events = store.load(sid).events
    first_commit = next(e for e in events if e.type == "rollout_commit")
    first_commit.payload["base_commit_id"] = "invalid"
    path.write_text(
        "".join(e.to_jsonl() + "\n" for e in events) + "broken\n" + events[-1].to_jsonl() + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SessionCorruptError, match="中间损坏"):
        store.load_execution(sid)


def test_idle_release_preserves_current_session_and_reopens_exact_history(tmp_path: Path) -> None:
    from agent.sessions.residency import SessionResidency

    store = JsonlSessionStore(tmp_path / "sessions")
    llm = _RecordingLLM()
    manager = _manager(tmp_path, llm, store=store)
    current, idle = _create(manager), _create(manager)
    _run(manager, current, "current question")
    _run(manager, idle, "idle question")
    policy = SessionResidency(max_bytes=1, max_entries=0)
    with policy.using(current):
        assert policy.sweep(
            manager.resident_states(),
            protected=lambda _: False,
            size=manager.resident_size,
            release=manager.release_idle_runtime,
        ) == (idle,)
        assert manager.runtime_state_diagnostics(current) is not None
        assert manager.runtime_state_diagnostics(idle) is None
        lease = JsonlSessionStore(store.base_dir).acquire_writer_lease(idle)
        lease.release()
        reopened = manager.open_for_execution(idle)
        assert reopened.restored_rollout is not None
        assert reopened.restored_rollout.disposition == "exact"
        conversation = manager.start_conversation(reopened)
        list(conversation.stream("after idle release", surface=DESKTOP_CHAT_SURFACE))
        assert any(message.get("content") == "idle question" for message in llm.received[-1])
    manager.close()


def test_warm_execution_never_loads_history_and_preserves_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = _RecordingLLM()
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, llm, store=store)
    sid = _create(manager)
    _run(manager, sid, "first")

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("resident execution must not read full history")

    with monkeypatch.context() as patch:
        patch.setattr(store, "load", forbidden)
        for text in ("second", "third", "fourth"):
            session = manager.open_for_execution(sid)
            conv = manager.start_conversation(session)
            list(conv.stream(text, surface=DESKTOP_CHAT_SURFACE))
    manager.close()
    assert len(llm.received) == 4
    persisted = manager.open(sid)
    assert [e.payload["content"] for e in persisted.events if e.type == "user_message"] == [
        "first",
        "second",
        "third",
        "fourth",
    ]


def test_stale_conversation_cannot_write_to_new_generation(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    llm = _RecordingLLM()
    manager = _manager(tmp_path, llm, store=store)
    sid = _create(manager)
    old = manager.open_for_execution(sid)
    conv = manager.start_conversation(old)
    try:
        manager.delete(sid)
        successor = manager.create(
            persona="default",
            persona_id=BUILTIN_DEFAULT_PERSONA_ID,
            model="deepseek/deepseek-chat",
            title="successor",
            session_id=sid,
        )
        with pytest.raises(SessionWriterConflictError):
            manager.start_conversation(old)
        manager.start_conversation(successor)
        with pytest.raises(SessionWriterConflictError):
            manager.start_conversation(old)
        before = store.reader.version(sid)
        with pytest.raises(SessionWriterConflictError):
            list(conv.stream("stale", surface=DESKTOP_CHAT_SURFACE))
        assert store.reader.version(sid) == before
        assert not llm.received
    finally:
        manager.close()


def test_resident_execution_rejects_external_append(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _RecordingLLM())
    sid = _create(manager)
    _run(manager, sid, "first")
    path = tmp_path / "sessions" / f"{sid}.jsonl"
    with path.open("ab") as file:
        file.write(b"\n")
    try:
        with pytest.raises(SessionWriterConflictError, match="外部修改"):
            manager.open_for_execution(sid)
    finally:
        manager.close()


def test_deleted_resident_session_is_not_reported_as_creatable(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _RecordingLLM())
    sid = _create(manager)
    _run(manager, sid, "first")
    (tmp_path / "sessions" / f"{sid}.jsonl").unlink()
    try:
        with pytest.raises(SessionWriterConflictError, match="不能自动重建"):
            manager.open_for_execution(sid)
    finally:
        manager.close()


def test_cold_execution_rechecks_source_after_acquiring_writer(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    stale = manager.open(sid)
    store.append_event(
        sid,
        Event(
            type="user_message",
            uuid="arrived-before-lease",
            ts=stale.created_at,
            payload={"content": "new history"},
        ),
    )
    try:
        manager.start_conversation(stale)
        assert any(e.uuid == "arrived-before-lease" for e in manager.open_for_execution(sid).events)
    finally:
        manager.close()


@pytest.mark.parametrize("corrupt_tail", [False, True])
def test_restore_serialized_result_is_isolated_from_source_and_other_restores(
    tmp_path: Path, corrupt_tail: bool
) -> None:
    manager = _manager(tmp_path, _RecordingLLM())
    sid = _create(manager)
    _run(manager, sid, "one")
    _run(manager, sid, "two")
    session = manager.open(sid)
    manager.close()
    if corrupt_tail:
        last = next(e for e in reversed(session.events) if e.type == "rollout_commit")
        session.events.append(
            Event(
                type="rollout_commit",
                uuid="invalid-tail",
                ts=last.ts,
                payload={**last.payload, "transcript_sha256": "bad"},
            )
        )
    first = restore_rollout(session)
    assert first.commit is not None
    before = copy.deepcopy(first.commit.serialized_messages)
    first.commit.serialized_messages[0]["content"] = "changed only by consumer"
    second = restore_rollout(session)
    assert second.commit is not None
    assert second.commit.serialized_messages == before
    assert first.disposition == second.disposition


def _create_legacy_session(store: JsonlSessionStore) -> Session:
    session = Session.new(
        title="legacy",
        persona="default",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        model="deepseek/deepseek-chat",
    )
    store.create(session)
    now = datetime.now(UTC)
    store.append_events(
        session.session_id,
        [
            Event(
                type="user_message",
                uuid="legacy-user",
                ts=now,
                payload={"content": "legacy question"},
            ),
            Event(
                type="assistant_message",
                uuid="legacy-assistant",
                ts=now,
                payload={"content": "legacy answer", "partial": False},
            ),
        ],
    )
    return store.load(session.session_id)


def test_legacy_session_is_checkpointed_before_runtime_and_never_restored_from_business(
    tmp_path: Path,
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    legacy = _create_legacy_session(store)
    pending = restore_rollout(legacy)
    assert pending.disposition == "legacy_migration_pending"
    assert pending.reason == "legacy_migration"
    assert pending.migration_required is True

    llm = _RecordingLLM()
    first = _manager(tmp_path, llm, store=store)
    conversation = first.start_conversation(first.open(legacy.session_id))
    first_diagnostics = conversation.cache_epoch_diagnostics
    first_epoch_id = first_diagnostics["epoch_id"]

    assert llm.received == []
    assert first_diagnostics["recovery_disposition"] == "legacy_migrated"
    assert first_diagnostics["exact_process_continuation"] is False
    persisted = store.load(legacy.session_id)
    migration_commits = [
        event
        for event in persisted.events
        if event.type == "rollout_commit" and event.payload.get("boundary") == "legacy_migration"
    ]
    assert len(migration_commits) == 1
    assert migration_commits[0].payload["exact_eligible"] is False
    assert migration_commits[0].payload["exact_ineligibility_reason"] == "legacy_migration"
    first.close()

    second = _manager(tmp_path, _RecordingLLM(), store=store)
    restored_conversation = second.start_conversation(second.open(legacy.session_id))
    second_diagnostics = restored_conversation.cache_epoch_diagnostics
    assert second_diagnostics["recovery_disposition"] == "legacy_migrated"
    assert second_diagnostics["epoch_id"] == first_epoch_id
    assert [item.content for item in restored_conversation._session_model_history.items] == [
        "legacy question",
        "legacy answer",
    ]
    second.close()

    store.append_event(
        legacy.session_id,
        Event(
            type="user_message",
            uuid="business-only-suffix",
            ts=datetime.now(UTC),
            payload={"content": "accepted after migration"},
        ),
    )
    store.append_event(
        legacy.session_id,
        Event(
            type="user_input_received",
            uuid="receipt-awaiting-application",
            ts=datetime.now(UTC),
            payload={"content": "not yet adopted"},
        ),
    )
    restored = restore_rollout(store.load(legacy.session_id))
    assert restored.reason == "business_history_changed"
    assert restored.commit is not None
    assert restored.commit.commit_id == migration_commits[0].uuid
    assert [item.content for item in restored.commit.messages] == [
        "legacy question",
        "legacy answer",
    ]
    assert [item.content for item in restored.history.items] == [
        "legacy question",
        "legacy answer",
        "accepted after migration",
    ]


def test_legacy_migration_failure_releases_writer_and_does_not_open_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    legacy = _create_legacy_session(store)
    original_append_events = store.append_events

    def _fail_append(_session_id: str, _events: list[Event]) -> None:
        raise SessionPersistError("forced migration failure")

    monkeypatch.setattr(store, "append_events", _fail_append)
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    with pytest.raises(SessionPersistError, match="forced migration failure"):
        manager.start_conversation(manager.open(legacy.session_id))
    assert manager.runtime_state_diagnostics(legacy.session_id) is None

    monkeypatch.setattr(store, "append_events", original_append_events)
    conversation = manager.start_conversation(manager.open(legacy.session_id))
    assert conversation.cache_epoch_diagnostics["recovery_disposition"] == "legacy_migrated"


def test_restart_restores_terminal_assistant_dynamic_context_and_old_memory_position(
    tmp_path: Path,
) -> None:
    first_llm = _RecordingLLM(["first answer"])
    first_memory = _SequencedMemory([MemoryContext(rendered="old-memory-recall", items=[])])
    first = _manager(tmp_path, first_llm, memory=first_memory)
    session_id = _create(first)
    _run(first, session_id, "first question")
    previous_wire = first_llm.received[-1]
    first.close()

    second_llm = _RecordingLLM(["second answer"])
    second = _manager(
        tmp_path,
        second_llm,
        memory=_SequencedMemory([MemoryContext.empty()]),
    )
    conversation = second.start_conversation(second.open(session_id))

    diagnostics = conversation.cache_epoch_diagnostics
    assert diagnostics["recovery_disposition"] == "exact"
    assert diagnostics["exact_process_continuation"] is True
    list(conversation.stream("second question", surface=DESKTOP_CHAT_SURFACE))

    current_wire = second_llm.received[0]
    assert current_wire[: len(previous_wire)] == previous_wire
    assert sum("old-memory-recall" in str(item.get("content")) for item in current_wire) == 1
    assistant_contents = [
        item.get("content") for item in current_wire if item.get("role") == "assistant"
    ]
    assert assistant_contents.count("first answer") == 1


def test_tool_transaction_restores_in_order_without_reinvoking_tool(tmp_path: Path) -> None:
    tool = _CountingEcho()
    registry = ToolRegistry([tool])
    first_llm = _ToolLoopLLM()
    first = _manager(tmp_path, first_llm, registry=registry)
    session_id = _create(first)
    _run(first, session_id, "use the tool")
    assert tool.invocations == 1
    previous_wire = first_llm.received[-1]
    first.close()

    restarted_llm = _RecordingLLM(["after restart"])
    restarted = _manager(tmp_path, restarted_llm, registry=registry)
    conversation = restarted.start_conversation(_open_cached(restarted, session_id))
    assert tool.invocations == 1
    list(conversation.stream("continue", surface=DESKTOP_CHAT_SURFACE))
    assert tool.invocations == 1
    assert restarted_llm.received[0][: len(previous_wire)] == previous_wire
    roles = [item.get("role") for item in restarted_llm.received[0]]
    assert roles.index("assistant") < roles.index("tool")


@pytest.mark.parametrize(
    ("total", "confirmed", "code", "unknown_index", "unattempted", "executed"),
    [
        (1, 0, "target_occluded", None, 1, False),
        (2, 0, "driver_disconnected", 1, 1, "unknown"),
        (3, 1, "target_occluded", None, 2, "unknown"),
        (3, 1, "driver_disconnected", 2, 1, "unknown"),
    ],
)
def test_computer_failure_survives_cold_restart_without_replaying_batch(
    tmp_path: Path,
    total: int,
    confirmed: int,
    code: str,
    unknown_index: int | None,
    unattempted: int,
    executed: bool | str,
) -> None:
    class ComputerBatch(_CountingEcho):
        def invoke(self, args: dict[str, Any]) -> ToolResult:
            self.invocations += 1
            progress = BatchProgress(total)
            for _ in range(confirmed):
                progress.received("confirmed")
            if code == "driver_disconnected":
                progress.sending()
            return progress.failure(code)

    tool = ComputerBatch()
    registry = ToolRegistry([tool])
    first = _manager(tmp_path, _ToolLoopLLM(), registry=registry)
    try:
        sid = _create(first)
        conversation = first.start_conversation(first.open(sid))
        stream = list(conversation.stream("run the batch", surface=DESKTOP_CHAT_SURFACE))
        (live,) = [event for event in stream if isinstance(event, ToolCallResult)]
        assert live.executed == executed and live.error_code == code
        assert tool.invocations == 1
    finally:
        first.close()

    llm = _RecordingLLM()
    restarted = _manager(tmp_path, llm, registry=registry)
    try:
        conversation = restarted.start_conversation(_open_cached(restarted, sid))
        list(conversation.stream("continue", surface=DESKTOP_CHAT_SURFACE))
    finally:
        restarted.close()

    assert tool.invocations == 1
    events = JsonlSessionStore(tmp_path / "sessions").load(sid).events
    (result,) = [event.payload for event in events if event.type == "tool_call_result"]
    assert result["is_error"] is True
    assert result["executed"] == executed
    assert result["error_code"] == code
    (receipt,) = [item for item in llm.received[0] if item["role"] == "tool"]
    assert receipt["tool_call_id"] == "call-1"
    assert receipt["content"] == result["content"]
    body = json.loads(receipt["content"])
    assert body["code"] == code
    assert body["status"] == ("failed" if executed is False else "interrupted")
    assert body["sent_count"] == confirmed
    assert body["effects"] == ["confirmed"] * confirmed
    assert body["unknown_index"] == unknown_index
    assert body["unattempted_count"] == unattempted


def test_cancelled_tool_result_and_turn_marker_restore_before_followup(tmp_path: Path) -> None:
    from agent.runtime.cancellation import CancellationToken, CancelReason, RunCancelled

    tool = _BlockingCountingEcho()
    registry = ToolRegistry([tool])
    first_llm = _ToolLoopLLM()
    first = _manager(tmp_path, first_llm, registry=registry)
    session_id = _create(first)
    conversation = first.start_conversation(first.open(session_id))
    token = CancellationToken()
    errors: list[BaseException] = []

    def consume() -> None:
        try:
            list(
                conversation.stream(
                    "use the tool",
                    run_id="cancelled-tool-run",
                    surface=DESKTOP_CHAT_SURFACE,
                    cancel_check=token.raise_if_cancelled,
                )
            )
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=consume)
    worker.start()
    assert tool.started.wait(1)
    assert token.cancel(CancelReason.EXPLICIT_REQUEST)
    worker.join(timeout=1)
    tool.release.set()
    assert tool.completed.wait(1)
    assert not worker.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], RunCancelled)
    first.close()

    restarted_llm = _RecordingLLM(["after restart"])
    restarted = _manager(tmp_path, restarted_llm, registry=registry)
    restored = restarted.start_conversation(restarted.open(session_id))
    assert restored.cache_epoch_diagnostics["recovery_disposition"] == "exact"
    list(restored.stream("continue", surface=DESKTOP_CHAT_SURFACE))

    assert tool.invocations == 1
    persisted = JsonlSessionStore(tmp_path / "sessions").load(session_id)
    results = [event for event in persisted.events if event.type == "tool_call_result"]
    assert len(results) == 1
    assert results[0].payload["executed"] == "unknown"
    followup = restarted_llm.received[0]
    assistant_index = next(index for index, item in enumerate(followup) if item.get("tool_calls"))
    assert followup[assistant_index + 1]["role"] == "tool"
    assert followup[assistant_index + 1]["tool_call_id"] == "call-1"
    assert any("<turn_aborted>" in str(item.get("content")) for item in followup)


def test_second_manager_cannot_write_same_resident_session(tmp_path: Path) -> None:
    first = _manager(tmp_path, _RecordingLLM())
    session_id = _create(first)
    first.start_conversation(first.open(session_id))

    second = _manager(tmp_path, _RecordingLLM())
    with pytest.raises(SessionWriterConflictError, match="另一个 Bridge"):
        second.start_conversation(second.open(session_id))

    first.close()
    conversation = second.start_conversation(second.open(session_id))
    assert conversation.current_model == "deepseek/deepseek-chat"


def test_same_manager_windows_share_one_resident_history_and_session(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _RecordingLLM())
    session_id = _create(manager)

    first = manager.start_conversation(manager.open(session_id))
    second = manager.start_conversation(manager.open(session_id))

    assert first.session is second.session
    assert first._session_model_history is second._session_model_history


@pytest.mark.parametrize("ending", [b"", b"\n", b"\r\n \n"])
def test_ordinary_append_leaves_an_unrecovered_tail_intact(tmp_path: Path, ending: bytes) -> None:
    first = _manager(tmp_path, _RecordingLLM(["reply"]))
    sid = _create(first)
    _run(first, sid, "first")
    first.close()
    path = tmp_path / "sessions" / f"{sid}.jsonl"
    with path.open("ab") as journal:
        journal.write(b'{"type":"partial' + ending)
    before = path.read_bytes()
    store = JsonlSessionStore(tmp_path / "sessions")
    with pytest.raises(SessionCorruptError):
        store.append_event(sid, Event("user_message", "later", datetime.now(UTC), {"content": "x"}))
    assert path.read_bytes() == before


def test_append_to_valid_unterminated_record_preserves_both_events(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    manager.close()
    path = store.base_dir / f"{sid}.jsonl"
    path.write_bytes(path.read_bytes().removesuffix(b"\n"))

    store.append_event(sid, Event("user_message", "later", datetime.now(UTC), {"content": "x"}))
    events = store.load(sid).events
    assert events[0].type == "session_meta"
    assert events[-1].uuid == "later"


def test_new_torn_tail_cannot_hide_an_earlier_unrecovered_gap(tmp_path: Path) -> None:
    first = _manager(tmp_path, _RecordingLLM())
    sid = _create(first)
    _run(first, sid, "first")
    first.close()
    path = tmp_path / "sessions" / f"{sid}.jsonl"
    ordinary = Event("user_message", "stranded", datetime.now(UTC), {"content": "x"})
    with path.open("ab") as journal:
        journal.write(b"partial\n" + ordinary.to_jsonl().encode() + b"\npartial")
    before = path.read_bytes()
    restarted = _manager(tmp_path, _RecordingLLM())
    try:
        with pytest.raises(SessionCorruptError, match="中间损坏"):
            restarted.start_conversation(restarted.open_for_execution(sid))
        assert path.read_bytes() == before
    finally:
        restarted.close()


def test_torn_tail_is_recovered_before_orphaned_tool_transaction(tmp_path: Path) -> None:
    first = _manager(tmp_path, _RecordingLLM())
    sid = _create(first)
    _run(first, sid, "first")
    first.close()
    store = JsonlSessionStore(tmp_path / "sessions")
    store.append_event(
        sid,
        Event(
            "tool_call_request",
            "lost-request",
            datetime.now(UTC),
            {"tool_call_id": "lost-call", "tool_name": "example", "args": {}},
            {"run_id": "lost-run", "owner_runtime_instance_id": "old-owner"},
        ),
    )
    path = store.base_dir / f"{sid}.jsonl"
    with path.open("ab") as journal:
        journal.write(b'{"type":"partial')
    before = path.read_bytes()
    reconciler = ToolTransactionReconciler(store, runtime_instance_id="new-owner")
    reconciler.reconcile_known_sessions()
    assert path.read_bytes() == before

    restarted = _manager(tmp_path, _RecordingLLM(), store=store, transaction_reconciler=reconciler)
    try:
        conv = restarted.start_conversation(restarted.open_for_execution(sid))
        assert conv.cache_epoch_diagnostics["recovery_disposition"] == "truncated_tail"
        loaded = store.load(sid)
        types = [event.type for event in loaded.events]
        assert types[types.index("tool_call_request") + 1 :] == [
            "rollout_segment",
            "tool_call_result",
            "run_terminal",
        ]
        assert loaded.events[-2].payload["tool_call_id"] == "lost-call"
        assert [event.uuid for event in restarted.open_for_execution(sid).active_events] == [
            event.uuid for event in loaded.active_events
        ]
    finally:
        restarted.close()


def test_external_observations_share_resident_writer_and_exclude_foreign_owner(
    tmp_path: Path,
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    owner = _manager(tmp_path, _RecordingLLM(), store=store)
    other = _manager(tmp_path, _RecordingLLM())
    try:
        sid = _create(owner)
        conv = owner.start_conversation(owner.open_for_execution(sid))
        event = Event("todo_reminder", "occurrence", datetime.now(UTC), {"title": "reminder"})
        with pytest.raises(SessionWriterConflictError):
            other.append_external_event(sid, event, if_absent=True)
        owner.append_external_event(sid, event, if_absent=True)
        owner.append_external_event(sid, event, if_absent=True)
        assert [e.uuid for e in conv.session.events].count("occurrence") == 1
        assert [e.uuid for e in store.load(sid).events].count("occurrence") == 1
    finally:
        owner.close()
        other.close()


@pytest.mark.parametrize("writer", ["conversation", "rollout", "steering"])
def test_host_append_preserves_journal_order_while_resident_advance_is_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from agent.runtime.steering import RunInputBuffer
    from agent.sessions import mutations
    from agent.steering.conversation import ConversationInputs

    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    sid = _create(manager)
    conv = manager.start_conversation(manager.open_for_execution(sid))
    at_resident_append, inspected = threading.Event(), threading.Event()
    append = conv.session.append
    first = Event("todo_reminder", "execution", datetime.now(UTC), {"title": "one"})
    second = Event("todo_reminder", "host", datetime.now(UTC), {"title": "two"})

    def pause_after_log(event: Event) -> None:
        if event.type == "run_started" or event.uuid == first.uuid:
            at_resident_append.set()
            assert inspected.wait(timeout=5)
        append(event)

    def append_host() -> bool:
        assert at_resident_append.wait(timeout=5)
        # Probe without blocking so the test can release the deliberately paused
        # writer even when exercising a broken implementation.
        lock = mutations._locks.get(sid)
        blocked = lock is not None and not lock.acquire(blocking=False)
        if lock is not None and not blocked:
            lock.release()
        inspected.set()
        manager.append_external_event(sid, second)
        return blocked

    monkeypatch.setattr(conv.session, "append", pause_after_log)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            competing = executor.submit(append_host)
            if writer == "rollout":
                assert conv._rollout_recorder is not None
                conv._rollout_recorder._append([first])
            elif writer == "steering":
                ConversationInputs(
                    conv.execution().inputs, RunInputBuffer(sid, "run"), None
                )._append(first)
            else:
                conv.append_run_started_event(
                    run_id="run", started_at=first.ts, owner_runtime_instance_id="owner"
                )
            assert competing.result(timeout=5)
        persisted = store.load(sid)
        assert [event.uuid for event in conv.session.events[-2:]] == [
            event.uuid for event in persisted.events[-2:]
        ]
        assert conv.session.events[-1].uuid == "host"
    finally:
        manager.close()


def test_startup_reconciliation_respects_live_writer_then_repairs_torn_orphan(
    tmp_path: Path,
) -> None:
    first = _manager(tmp_path, _RecordingLLM())
    sid = _create(first)
    _run(first, sid, "first")
    store = JsonlSessionStore(tmp_path / "sessions")
    probe = ToolTransactionReconciler(store, runtime_instance_id="new-owner")
    restarted = _manager(tmp_path, _RecordingLLM(), store=store, transaction_reconciler=probe)
    path = store.base_dir / f"{sid}.jsonl"
    try:
        orphan = Event(
            "tool_call_request",
            "lost-request",
            datetime.now(UTC),
            {"tool_call_id": "lost-call", "tool_name": "example", "args": {}},
            {"run_id": "orphan", "owner_runtime_instance_id": "old-owner"},
        )
        first.append_external_event(sid, orphan)
        before = path.read_bytes()
        assert probe.reconcile_known_sessions(mutation=restarted.mutation)[0].failed
        assert path.read_bytes() == before
        first.close()
        with path.open("ab") as file:
            file.write(b'{"type":"partial')
        assert not probe.reconcile_known_sessions(mutation=restarted.mutation)[0].failed
        loaded = store.load(sid)
        after = next(i for i, e in enumerate(loaded.events) if e.uuid == "lost-request") + 1
        assert [e.type for e in loaded.events[after:]] == [
            "rollout_segment",
            "tool_call_result",
            "run_terminal",
        ]
        assert [
            e.uuid for e in restarted.open_for_execution(sid).events if e.type == "tool_call_result"
        ] == [loaded.events[-2].uuid]
    finally:
        first.close()
        restarted.close()


def test_truncated_tail_recovers_last_commit_and_starts_new_epoch(tmp_path: Path) -> None:
    first = _manager(tmp_path, _RecordingLLM(["before crash"]))
    session_id = _create(first)
    _run(first, session_id, "first")
    first.close()

    path = tmp_path / "sessions" / f"{session_id}.jsonl"
    with path.open("ab") as file:
        file.write(b'{"type":"model_transcript_item","uuid":"partial')

    restarted_llm = _RecordingLLM(["after recovery"])
    restarted = _manager(tmp_path, restarted_llm)
    loaded = restarted.open(session_id)
    assert loaded.load_diagnostics.unhandled_tail_corruption is True
    conversation = restarted.start_conversation(loaded)
    diagnostics = conversation.cache_epoch_diagnostics
    assert diagnostics["recovery_disposition"] == "truncated_tail"
    assert diagnostics["reason"] == "truncated_tail"
    assert diagnostics["exact_process_continuation"] is False
    list(conversation.stream("continue", surface=DESKTOP_CHAT_SURFACE))
    restarted.close()

    reopened = _manager(tmp_path, _RecordingLLM())
    restored = reopened.start_conversation(reopened.open(session_id))
    assert restored.cache_epoch_diagnostics["recovery_disposition"] == "exact"


def test_accepted_but_unsent_user_event_is_preserved_once_and_not_auto_submitted(
    tmp_path: Path,
) -> None:
    first = _manager(tmp_path, _RecordingLLM(["terminal"]))
    session_id = _create(first)
    _run(first, session_id, "completed user")
    first.close()
    store = JsonlSessionStore(tmp_path / "sessions")
    store.append_event(
        session_id,
        Event(
            type="user_message",
            uuid="accepted-unsent-user",
            ts=datetime.now(UTC),
            payload={"content": "accepted but unsent"},
        ),
    )

    llm = _RecordingLLM()
    restarted = _manager(tmp_path, llm)
    conversation = restarted.start_conversation(restarted.open(session_id))

    assert llm.received == []
    assert conversation.cache_epoch_diagnostics["recovery_disposition"] == "interrupted"
    restored = restore_rollout(JsonlSessionStore(tmp_path / "sessions").load(session_id))
    assert restored.commit is not None
    assert all(item.uuid != "accepted-unsent-user" for item in restored.commit.messages)
    assert [item.content for item in restored.history.items].count("accepted but unsent") == 1
    assert [
        item.content
        for item in JsonlSessionStore(tmp_path / "sessions").load(session_id).business_llm_messages
    ].count("accepted but unsent") == 1


def test_rollout_filters_credential_shaped_metadata_and_manifest_fields(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(
        title="credentials",
        persona="default",
        model="deepseek/deepseek-chat",
    )
    store.create(session)
    message = Message(
        role="assistant",
        content="safe answer",
        meta={"api_key": "sk-secret-value", "nested": {"authorization": "Bearer secret"}},
    )
    history = SessionModelHistory(
        items=[message],
        active_event_uuids=(session.session_id,),
    )
    epoch = SessionCacheEpoch(
        envelope=CacheEnvelopeState(
            persona_id="persona",
            system_prompt="safe system",
            tools="[]",
            settings=json.dumps({"api_key": "settings-secret", "temperature": 0}),
            model_route=json.dumps({"provider_id": "test"}),
        )
    )
    recorder = SessionRolloutRecorder(store=store, session=session)
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=epoch,
        boundary="assistant_completed",
        turn_terminal=True,
    )

    persisted = (tmp_path / "sessions" / f"{session.session_id}.jsonl").read_text(encoding="utf-8")
    assert "sk-secret-value" not in persisted
    assert "Bearer secret" not in persisted
    assert "settings-secret" not in persisted
    restored = restore_rollout(store.load(session.session_id))
    assert restored.exact_continuation_candidate is False
    assert restored.reason == "credential_redacted"


def test_terminal_commit_roundtrips_content_free_final_wire_witness(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(title="witness", persona="default", model="deepseek/deepseek-chat")
    store.create(session)
    history = SessionModelHistory(
        items=[Message(role="assistant", content="answer")],
        active_event_uuids=(session.session_id,),
    )
    witness = witness_from_body(
        json.dumps({"messages": [{"role": "user", "content": "question"}]}).encode(),
        provider_id="test-provider",
        transport="test-transport",
        transform_identity="test:v1",
    )
    recorder = SessionRolloutRecorder(store=store, session=session)
    recorder.note_final_wire(
        witness,
        {
            "finished_at_unix_ms": 1,
            "cross_turn_lineage": {"input_tokens": 10, "response_model": "test-model"},
        },
    )
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
    )

    restored = restore_rollout(store.load(session.session_id))
    assert restored.commit is not None
    assert restored.commit.final_wire_witness == witness
    assert restored.commit.final_wire_witness is not None
    assert restored.commit.final_wire_witness.transcript_item_digests


def test_hard_delete_removes_rollout_and_writer_lease_while_archive_keeps_it(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path, _RecordingLLM(["answer"]))
    session_id = _create(manager)
    _run(manager, session_id, "hello")
    path = tmp_path / "sessions" / f"{session_id}.jsonl"
    lease_path = tmp_path / "sessions" / f".{session_id}.writer.lock"
    assert path.exists()
    assert lease_path.exists()

    manager.archive(session_id)
    assert path.exists()
    assert '"type": "rollout_commit"' in path.read_text(encoding="utf-8")

    manager.delete(session_id)
    assert not path.exists()
    assert not lease_path.exists()


def test_unknown_rollout_schema_blocks_writable_runtime_without_business_fallback(
    tmp_path: Path,
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(title="legacy", persona="default", model="deepseek/deepseek-chat")
    store.create(session)
    event = Event(
        type="rollout_segment",
        uuid="future-segment",
        ts=datetime.now(UTC),
        payload={"schema_version": 999},
    )
    store.append_event(session.session_id, event)
    restored = restore_rollout(store.load(session.session_id))
    assert restored.exact_continuation_candidate is False
    assert restored.reason == "incompatible_rollout_schema"
    assert restored.runtime_blocked is True
    assert restored.history.items == []

    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    with pytest.raises(SessionCorruptError, match="历史未通过完整性校验"):
        manager.start_conversation(manager.open(session.session_id))


def test_invalid_later_commit_recovers_previous_complete_commit(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(title="corrupt", persona="default", model="deepseek/deepseek-chat")
    store.create(session)
    history = SessionModelHistory(
        items=[Message(role="assistant", content="safe terminal")],
        active_event_uuids=(session.session_id,),
    )
    recorder = SessionRolloutRecorder(store=store, session=session)
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
    )
    store.append_event(
        session.session_id,
        Event(
            type="rollout_commit",
            uuid="invalid-commit",
            ts=datetime.now(UTC),
            payload={
                "schema_version": 1,
                "base_commit_id": recorder.commit_id,
                "relation": "append",
                "item_event_uuids": [],
                "item_count": 999,
                "transcript_sha256": "invalid",
            },
        ),
    )

    restored = restore_rollout(store.load(session.session_id))
    assert restored.reason == "corrupt_committed_history"
    assert restored.exact_continuation_candidate is False
    assert [item.content for item in restored.history.items] == ["safe terminal"]


def test_global_new_chat_default_does_not_replace_restored_session_model(tmp_path: Path) -> None:
    first = _manager(tmp_path, _RecordingLLM(["answer"]))
    existing_id = _create(first)
    _run(first, existing_id, "hello")
    first.close()

    restarted = _manager(tmp_path, _RecordingLLM())
    existing = restarted.start_conversation(_open_cached(restarted, existing_id))
    new_id = restarted.create(
        persona="default",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        model="kimi/kimi-k2.6",
        title="new default",
    ).session_id
    new_conversation = restarted.start_conversation(restarted.open(new_id))

    assert existing.current_model == "deepseek/deepseek-chat"
    assert existing.cache_epoch_diagnostics["recovery_disposition"] == "exact"
    assert new_conversation.current_model == "kimi/kimi-k2.6"


def test_explicit_model_switch_advances_only_target_session_epoch(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _RecordingLLM(["one", "two", "three"]))
    first_id = _create(manager, title="first")
    second_id = _create(manager, title="second")
    _run(manager, first_id, "first")
    _run(manager, second_id, "second")
    before_first = manager.runtime_state_diagnostics(first_id)
    before_second = manager.runtime_state_diagnostics(second_id)
    assert before_first is not None and before_second is not None
    before_first_generation = before_first["cacheEpochGeneration"]
    assert isinstance(before_first_generation, int)

    first = manager.start_conversation(manager.open(first_id))
    first.switch_model("kimi/kimi-k2.6")
    list(first.stream("after switch", surface=DESKTOP_CHAT_SURFACE))
    after_first = manager.runtime_state_diagnostics(first_id)
    after_second = manager.runtime_state_diagnostics(second_id)
    assert after_first is not None and after_second is not None

    assert after_first["cacheEpochGeneration"] == before_first_generation + 1
    assert after_first["cacheEpochId"] != before_first["cacheEpochId"]
    assert after_first["cacheEpochReason"] == "model_route_changed"
    assert after_second["cacheEpochGeneration"] == before_second["cacheEpochGeneration"]
    assert after_second["cacheEpochId"] == before_second["cacheEpochId"]


def test_rewrite_commit_replaces_old_history_and_preserves_compaction_epoch(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(title="rewrite", persona="default", model="deepseek/deepseek-chat")
    store.create(session)
    history = SessionModelHistory(
        items=[Message(role="user", content="old"), Message(role="assistant", content="old-a")],
        active_event_uuids=(session.session_id,),
    )
    epoch = SessionCacheEpoch()
    recorder = SessionRolloutRecorder(store=store, session=session)
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=epoch,
        boundary="assistant_completed",
        turn_terminal=True,
    )

    history.items = [
        Message(role="system", content="compacted summary"),
        Message(role="user", content="recent"),
    ]
    history.generation += 1
    history.last_relation = "rewrite"
    epoch.advance("compaction")
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=epoch,
        boundary="assistant_completed",
        turn_terminal=True,
    )

    restored = restore_rollout(store.load(session.session_id))
    assert restored.exact_continuation_candidate is True
    assert [item.content for item in restored.history.items] == ["compacted summary", "recent"]
    assert restored.cache_epoch.reason == "compaction"
    assert restored.history.generation == 1


@pytest.mark.parametrize(
    ("change", "expected_reason"),
    [
        ({"model_route": "route-b"}, "model_route_changed"),
        ({"settings": {"temperature": 1}}, "request_settings_changed"),
        ({"tools": [{"name": "tool-b"}]}, "core_tools_changed"),
        ({"persona_id": "persona-b"}, "persona_changed"),
        ({"system_prompt": "system-b"}, "system_prompt_changed"),
        ({"history_rewrite_reason": "compaction"}, "compaction"),
    ],
)
def test_restored_epoch_detects_each_incompatible_identity(
    tmp_path: Path,
    change: dict[str, Any],
    expected_reason: str,
) -> None:
    store = JsonlSessionStore(tmp_path / expected_reason / "sessions")
    session = Session.new(title="identity", persona="default", model="deepseek/deepseek-chat")
    store.create(session)
    history = SessionModelHistory(
        items=[Message(role="assistant", content="answer")],
        active_event_uuids=(session.session_id,),
    )
    baseline: dict[str, Any] = {
        "persona_id": "persona-a",
        "system_prompt": "system-a",
        "tools": [{"name": "tool-a"}],
        "settings": {"temperature": 0},
        "model_route": "route-a",
    }
    epoch = SessionCacheEpoch()
    epoch.observe(**baseline)
    recorder = SessionRolloutRecorder(store=store, session=session)
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=epoch,
        boundary="assistant_completed",
        turn_terminal=True,
    )
    # Verify another process can reuse the journal checkpoint before testing
    # changed provider/tool identities.
    store.load_execution(session.session_id)
    loaded = JsonlSessionStore(store.base_dir).load_execution(session.session_id)
    assert loaded.execution_snapshot_digest is not None
    restored = loaded.restored_rollout
    assert restored is not None
    previous_epoch_id = restored.cache_epoch.epoch_id

    update = restored.cache_epoch.observe(**{**baseline, **change})

    assert update.changed is True
    assert update.reason == expected_reason
    assert restored.cache_epoch.epoch_id != previous_epoch_id


def test_image_tool_result_survives_rollout_restart_and_route_change(tmp_path: Path) -> None:
    import io
    from dataclasses import replace

    from agent.attachments import AttachmentStore
    from agent.image_reading import ImageReadingService
    from llm_providers.catalog import DEEPSEEK_VISION_CAPABILITIES
    from llm_providers.spec import ResponsesRoute
    from PIL import Image

    from llm_providers import LLMClient, MultimodalInputAdapter, ProviderSpec

    image_bytes = io.BytesIO()
    Image.new("RGB", (3, 2), "red").save(image_bytes, format="PNG")
    assets = AttachmentStore(tmp_path / "assets")
    image = (
        ImageReadingService(assets)
        .snapshot(image_bytes.getvalue(), display_name="sample.png")
        .image
    )
    spec = ProviderSpec(
        model="openai/test",
        api_key="test",
        context_window=128000,
        attachment_capabilities=DEEPSEEK_VISION_CAPABILITIES,
        responses=ResponsesRoute("test", "https://example.test", "deepseek"),
    )
    client = LLMClient(spec)
    adapter = MultimodalInputAdapter(open_asset=assets.open)

    class ImageEcho(_CountingEcho):
        def invoke(self, args: dict[str, Any]) -> ToolResult:
            self.invocations += 1
            return ToolResult("snapshot", images=(image,))

    tool = ImageEcho()
    first_llm = _ToolLoopLLM()
    manager = _manager(
        tmp_path,
        first_llm,
        registry=ToolRegistry([tool]),
        message_renderer=lambda m, _c: adapter.render_message(m, client),
    )
    session_id = _create(manager)
    _run(manager, session_id, "use the tool")
    sent = next(item for item in first_llm.received[-1] if item["role"] == "tool")
    assert sent["content"][1]["type"] == "image_url"
    assert tool.invocations == 1
    manager.close()

    second_llm = _RecordingLLM()
    unsupported = LLMClient(replace(spec, responses=None))
    unsupported.tool_images_rejected = True
    second = _manager(
        tmp_path,
        second_llm,
        registry=ToolRegistry([tool]),
        message_renderer=lambda m, _c: adapter.render_message(m, unsupported),
    )
    conversation = second.start_conversation(_open_cached(second, session_id))
    assert any(item.images == (image,) for item in conversation._session_model_history.items)
    list(conversation.stream("continue", surface=DESKTOP_CHAT_SURFACE))
    old_result = next(item for item in second_llm.received[-1] if item["role"] == "tool")
    assert isinstance(old_result["content"], str) and "未提供" in old_result["content"]
    assert tool.invocations == 1
    assert any(item.images == (image,) for item in conversation._session_model_history.items)
    second.close()
