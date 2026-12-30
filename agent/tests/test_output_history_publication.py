"""Business writes survive a failed model commit without advancing the live cursor."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest
from agent.messages import Message
from agent.sessions import Event, Session, restore_rollout

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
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
)


class _Probe:
    tool_access = "query"
    name: ClassVar[str] = "probe"
    description: ClassVar[str] = "Record a dispatch."
    parameters_schema: ClassVar[dict[str, Any]] = {"type": "object", "properties": {}}

    def __init__(self) -> None:
        self.calls = 0

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        self.calls += 1
        return ToolResult(text="recorded")


@pytest.mark.parametrize("resident", [False, True])
def test_triggering_a_repair_requires_an_active_interruption_and_a_retained_source(
    resident: bool,
) -> None:
    session = Session.new("history", "default", "fake")
    if resident:
        session.use_committed_history()
    now = datetime.now(UTC)
    meta = {"run_id": "r"}
    launch = Event("tool_execution_checkpoint", "first", now, {"tool_call_id": "call"}, meta)
    session.append(launch)
    session.append(Event("tool_call_request", "request", now, {"tool_call_id": "call"}, meta))
    items = [Message(role="assistant", content="", uuid="request")]
    assert session.interrupted_runs_for(items) == {}
    for run_id in ("r", "unrelated"):
        session.append(
            Event(
                "run_terminal",
                f"end-{run_id}",
                now,
                {"run_id": run_id, "status": "interrupted", "reason_code": "cancelled"},
            )
        )
    assert session.interrupted_runs_for(items) == {"r": "cancelled"}
    assert session.interrupted_runs_for([]) == {}
    assert session.original_tool_checkpoint("r", "call") == launch
    assert session.original_tool_checkpoint("unrelated", "call") is None
    session.append(Event("turn_rewrite", "edit", now, {"inactive_event_uuids": ["first", "end-r"]}))
    assert session.interrupted_runs_for(items) == {}
    assert session.original_tool_checkpoint("r", "call") == launch


class _Model:
    context_window = 128000

    def __init__(self, calls: tuple[str, ...], *, interrupt: bool) -> None:
        self.calls = calls
        self.interrupt = interrupt

    def generate(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("stream expected")

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        if self.calls:
            calls, self.calls = self.calls, ()
            for i, call in enumerate(calls):
                yield LLMToolCallDelta(i, call, "probe", "{}")
            yield LLMTurnDone(stop_reason="tool_use")
        elif self.interrupt:
            yield LLMTextDelta(text="unfinished")
            raise RuntimeError("interrupted response")
        else:
            yield LLMTextDelta(text="finished")
            yield LLMTurnDone(stop_reason="end_turn")


@pytest.mark.parametrize(
    ("boundary", "calls", "dispatches", "last_fact"),
    [
        ("assistant_completed", (), 0, "assistant_message"),
        ("assistant_interrupted", (), 0, "assistant_message"),
        ("tool_call_received", ("a", "b"), 0, "tool_call_request"),
        ("tool_result_completed", ("a",), 1, "tool_call_result"),
        ("tool_result_completed", ("a", "b"), 2, "tool_call_result"),
        ("model_output_rejected", ("",), 0, "model_output_rejection"),
    ],
)
def test_failed_output_commit_preserves_earlier_model_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    calls: tuple[str, ...],
    dispatches: int,
    last_fact: str,
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    probe = _Probe()
    model = _Model(calls, interrupt=boundary == "assistant_interrupted")
    catalog = PersonaCatalog(external_dir=tmp_path / "personas")
    manager = SessionManager(
        store=store,
        llm_client_factory=lambda _config: model,
        prompt_builder_factory=lambda pid: MarkdownPromptBuilder(persona_id=pid, catalog=catalog),
        context_manager_factory=NaiveContextManager,
        tool_registry=ToolRegistry([probe]),
    )
    session = manager.create(
        persona="default", persona_id=BUILTIN_DEFAULT_PERSONA_ID, model="deepseek/deepseek-chat"
    )
    original = store.append_events
    failures = 0

    def fail_commit(sid: str, events: list[Event]) -> None:
        nonlocal failures
        if any(
            event.type == "rollout_commit" and event.payload["boundary"] == boundary
            for event in events
        ):
            failures += 1
            raise SessionPersistError("failed output commit")
        original(sid, events)

    try:
        conversation = manager.start_conversation(session)
        history = conversation._session_model_history
        monkeypatch.setattr(store, "append_events", fail_commit)
        with pytest.raises(SessionPersistError, match="failed output commit"):
            list(conversation.stream("run", run_id="original"))
        assert failures == 1
        assert probe.calls == dispatches
        journal = store.load(session.session_id)
        previous = restore_rollout(journal).commit
        assert previous is not None
        assert [m.uuid for m in history.items] == [m.uuid for m in previous.messages]
        assert history.active_event_uuids == previous.active_event_uuids
        facts = [row for row in journal.events if row.type == last_fact]
        assert len(facts) == (len(calls) if boundary == "tool_call_received" else 1)
        assert all(row.uuid not in history.active_event_uuids for row in facts)
        if boundary == "assistant_interrupted":
            assert facts[0].payload["partial"] and facts[0].payload["content"] == "unfinished"
        if boundary == "tool_result_completed":
            assert [
                call["source_event_uuid"]
                for message in previous.messages
                for call in message.meta.get("tool_calls", [])
            ] == [row.uuid for row in journal.events if row.type == "tool_call_request"]
        if boundary != "tool_result_completed" or len(calls) != 1:
            return

        # The already recorded result can be reattached without a new dispatch.
        results = conversation.execution().results
        with pytest.raises(SessionPersistError, match="failed output commit"):
            results.repair_incomplete_model_tool_transactions()
        assert history.active_event_uuids == previous.active_event_uuids
        assert all(m.uuid != facts[0].uuid for m in history.items)
        monkeypatch.setattr(store, "append_events", original)
        results.repair_incomplete_model_tool_transactions()
        results.repair_incomplete_model_tool_transactions()
        assert not history.unmatched_tool_calls()
        assert [m.uuid for m in history.items].count(facts[0].uuid) == 1
        assert probe.calls == 1
        assert len(store.load(session.session_id).active_events_of_type("tool_call_result")) == 1
    finally:
        manager.close()
