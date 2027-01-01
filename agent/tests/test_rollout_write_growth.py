"""Measure actual JSONL appends, including all phases and final-wire evidence."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from agent.messages import Message
from agent.sessions import (
    Event,
    JsonlSessionStore,
    Session,
    SessionCacheEpoch,
    SessionModelContext,
    SessionModelHistory,
    SessionRolloutRecorder,
    restore_rollout,
    rollout,
)
from agent.system_prompt import DESKTOP_CHAT_SURFACE
from llm_providers.request_witness import ProviderRequestWitness, witness_from_body

from agent import ToolRegistry
from llm_providers import (
    LLMResponseDiagnostics,
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
    ProviderAssistantTurn,
    ProviderToolCall,
)

from .test_session_request_history import _measure
from .test_session_rollout import _CountingEcho, _create, _manager, _ToolLoopLLM


def _witness(messages: object) -> ProviderRequestWitness:
    return witness_from_body(
        json.dumps({"messages": messages}).encode(),
        provider_id="offline",
        transport="fake",
        transform_identity="test:v1",
    )


def _append_cost(
    root: Path, active: int, unrelated: int, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, int]:
    store = JsonlSessionStore(root)
    session = Session.new("growth", "default", "fake")
    sid = session.session_id
    for i in range(unrelated):
        session.append(Event("run_started", f"old-{i}", session.created_at, {}))
    for i in range(active):
        session.append(
            Event("user_message", f"user-{i}", session.created_at, {"content": str(i) * 512})
        )
    store.create(session)
    # The execution owner keeps rollout rows on disk. Appending them to an
    # unbound raw session would measure building a new display projection.
    store.bind_execution_projection(session)
    session.use_committed_history()
    history = SessionModelHistory.from_session(session)
    recorder = SessionRolloutRecorder(store, session)
    epoch = SessionCacheEpoch()
    context = SessionModelContext()

    def publish(witness: ProviderRequestWitness) -> None:
        recorder.note_final_wire(witness, {})
        recorder.commit(
            history=history,
            model_context=context,
            cache_epoch=epoch,
            boundary="assistant_completed",
            turn_terminal=True,
        )

    publish(_witness([m.to_openai() for m in history.items]))
    assert store.checkpoint_growth(sid) == (0, 0)
    assert not (root / ".execution").exists()
    path = store._path(sid)
    start = path.stat().st_size
    event = Event("user_message", "added", session.created_at, {"content": "added"})
    with monkeypatch.context() as scoped:
        counters = _measure(scoped)
        store.append_event(sid, event)
        session.append(event)
        history.reconcile(session)
        assert len(history.items) == active + 1
        witness = _witness([m.to_openai() for m in history.items])
        with patch.object(rollout, "serialize_message", wraps=rollout.serialize_message) as encode:
            recorder.stage_request(
                history=tuple(history.items),
                model_context=context.snapshot,
                cache_epoch=epoch.prepare(
                    persona_id=None, system_prompt="", tools=None, settings={}, model_route="{}"
                ),
                history_generation=history.generation,
                run_id="new",
            )
            publish(witness)
        assert encode.call_count == 1
        assert counters["copied"] == 0 and counters["visits"] <= 40
    with path.open("rb") as journal:
        journal.seek(start)
        appended = journal.read()
    records = [json.loads(row) for row in appended.splitlines()]
    assert [r["payload"]["ordinal"] for r in records if r["type"] == "model_transcript_item"] == [
        active
    ]
    prepared, accepted = [r for r in records if r["type"] != "rollout_value"][-2:]
    assert prepared["type"] == "rollout_request_prepared"
    assert accepted["type"] == "rollout_commit"
    assert prepared["payload"]["item_event_uuids"] == accepted["payload"]["item_event_uuids"]
    recovered = restore_rollout(store.load(sid))
    assert recovered.exact_continuation_candidate
    assert recovered.commit and recovered.commit.final_wire_witness == witness
    assert recovered.history.items == history.items
    assert store.checkpoint_growth(sid) == (len(appended), len(records))
    cold = JsonlSessionStore(root)
    assert cold.load_execution(sid).restored_rollout == recovered
    observation = cold.execution_cache_observation(sid)
    assert observation.status == "hit" and observation.snapshot_bytes == 0
    assert observation.suffix_bytes == len(appended)
    assert observation.suffix_rows == len(records)
    assert not (root / ".execution").exists()
    print(
        f"active={active} unrelated={unrelated} journal_bytes={len(appended)} "
        f"snapshot_bytes={observation.snapshot_bytes} business_history={counters}"
    )
    return len(appended), observation.snapshot_bytes


def test_one_append_is_bounded_as_valid_and_unrelated_history_grow_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = _append_cost(tmp_path / "base", 32, 100, monkeypatch)
    active = _append_cost(tmp_path / "active", 320, 100, monkeypatch)
    unrelated = _append_cost(tmp_path / "unrelated", 32, 1000, monkeypatch)
    for before, more_active, more_unrelated in zip(base, active, unrelated, strict=True):
        assert max(more_active, more_unrelated) <= before * 2


class _RepeatedTool(_ToolLoopLLM):
    def __init__(self, count: int) -> None:
        super().__init__()
        self.count = count
        self.index = 0
        self.last_witness: ProviderRequestWitness | None = None

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.last_witness = _witness(request.messages)
        diagnostics = LLMResponseDiagnostics(request_witness=self.last_witness)
        if self.index == self.count:
            yield LLMTextDelta(text="complete")
            yield LLMTurnDone(
                stop_reason="end_turn",
                assistant_turn=ProviderAssistantTurn(content="complete"),
                diagnostics=diagnostics,
            )
            return
        call_id = f"call-{self.index:03d}"
        args = json.dumps({"message": f"probe-{self.index:03d}"})
        self.index += 1
        yield LLMToolCallDelta(
            index=0, tool_call_id=call_id, tool_name="counting_echo", args_json_delta=args
        )
        yield LLMTurnDone(
            stop_reason="tool_use",
            assistant_turn=ProviderAssistantTurn(
                content=None,
                tool_calls=(
                    ProviderToolCall(
                        index=0,
                        tool_call_id=call_id,
                        tool_name="counting_echo",
                        arguments_json=args,
                    ),
                ),
            ),
            diagnostics=diagnostics,
        )


def _tool_cost(root: Path, count: int) -> tuple[int, int]:
    tool = _CountingEcho()
    model = _RepeatedTool(count)
    store = JsonlSessionStore(root / "sessions")
    manager = _manager(root, model, registry=ToolRegistry([tool]), store=store)
    try:
        sid = _create(manager)
        conversation = manager.start_conversation(manager.open(sid))
        # Host metadata may round-trip as a list without changing a single
        # persisted byte. Keep the in-memory tuple throughout the tool loop.
        conversation._session_model_history.append(
            [Message(role="system", content="keep", meta={"labels": ("stable",)})]
        )
        list(conversation.stream("run the tools", surface=DESKTOP_CHAT_SURFACE))
    finally:
        manager.close()
    data = store._path(sid).read_bytes()
    rows = data.splitlines(keepends=True)
    item_sizes = [len(row) for row in rows if json.loads(row)["type"] == "model_transcript_item"]
    loaded = store.load(sid)
    restored = restore_rollout(loaded)
    assert restored.exact_continuation_candidate
    assert restored.commit and restored.commit.final_wire_witness == model.last_witness
    assert restored.history.items[-1].content == "complete"
    assert [m.meta["labels"] for m in restored.history.items if m.content == "keep"] == [["stable"]]
    assert [m.meta["tool_call_id"] for m in restored.history.items if m.role == "tool"] == [
        f"call-{i:03d}" for i in range(count)
    ]
    assert tool.invocations == count
    assert sum(e.type == "rollout_request_prepared" for e in loaded.events) == count + 1
    print(
        f"calls={count} journal_bytes={len(data)} "
        f"model_items={len(item_sizes)} model_bytes={sum(item_sizes)}"
    )
    return len(data), sum(item_sizes)


def test_tool_loop_write_cost_tracks_calls_including_request_evidence(tmp_path: Path) -> None:
    small = _tool_cost(tmp_path / "short", 10)
    large = _tool_cost(tmp_path / "long", 100)
    # Include the entire file and independently defend against a quadratic
    # model transcript hidden behind much larger unrelated business records.
    for before, after in zip(small, large, strict=True):
        assert after <= 12 * before


def test_alternating_sessions_continue_through_repeated_compaction_and_reopen(
    tmp_path: Path,
) -> None:
    store = JsonlSessionStore(tmp_path)
    recorders: list[SessionRolloutRecorder] = []
    histories: list[SessionModelHistory] = []
    epochs = [SessionCacheEpoch(), SessionCacheEpoch()]
    for title in ("left", "right"):
        session = Session.new(title, "default", "fake")
        store.create(session)
        session.use_committed_history()
        recorders.append(SessionRolloutRecorder(store, session))
        histories.append(SessionModelHistory.from_session(session))

    for step in range(100):
        turn, side = divmod(step, 2)
        recorder, history, epoch = recorders[side], histories[side], epochs[side]
        session = recorder.session
        sid, ts = session.session_id, session.created_at
        rows = [
            Event("user_message", f"u{step}", ts, {"content": f"q{step}"}),
            Event("assistant_message", f"a{step}", ts, {"content": f"answer{step}"}),
        ]
        assert isinstance(recorder.store, JsonlSessionStore)
        recorder.store.append_events(sid, rows)
        for event in rows:
            session.append(event)
        history.reconcile(session)
        context = []
        if (turn + 1) % 10 == 0:
            key = f"cut-{step}"
            context.append(Event("compaction", key, ts, {"summary": key}))
            summary = Message(
                role="system",
                content=key,
                meta={"synthetic": "context_summary", "compaction_id": key},
            )
            history.items = [summary, *history.items[-4:]]
            history.generation += 1
            history.last_relation = "rewrite"
            epoch.advance("compaction")
        recorder.commit(
            history=history,
            model_context=SessionModelContext(),
            cache_epoch=epoch,
            boundary="assistant_completed",
            turn_terminal=True,
            context_events=context,
        )
        history.note_active_events(session)
        if context:
            # Reopen after each cut. Folded messages remain business history but
            # never enter the first post-restart provider window again.
            cold = JsonlSessionStore(tmp_path)
            loaded = cold.load(sid)
            restored = restore_rollout(loaded)
            assert restored.exact_continuation_candidate
            assert restored.commit == recorder.latest_commit
            assert restored.history.items == history.items
            assert restored.history.generation == (turn + 1) // 10
            assert len(loaded.messages) == 2 * (turn + 1)
            assert [m.content for m in restored.history.items] == [
                f"cut-{step}",
                f"q{step - 2}",
                f"answer{step - 2}",
                f"q{step}",
                f"answer{step}",
            ]
            loaded.use_committed_history()
            histories[side] = restored.history
            epochs[side] = restored.cache_epoch
            recorders[side] = SessionRolloutRecorder(cold, loaded, restored.commit)
    for recorder in recorders:
        events = recorder.session.events
        # Each cut materializes its own summary and four messages. The 45
        # ordinary turns must still write only their two new messages.
        commits = [e for e in events if e.type == "rollout_commit"]
        assert len(commits) == 50
        for index, event in enumerate(commits, start=1):
            cut = index % 10 == 0
            assert len(event.payload["item_event_uuids"]) == (5 if cut else 2)
            if cut:
                assert event.meta["independent_window"] is True
                assert event.payload["relation"] == "rewrite"
        assert sum(e.type == "model_transcript_item" for e in events) == 45 * 2 + 5 * 5
