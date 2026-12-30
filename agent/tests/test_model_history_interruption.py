"""Crash the actual conversation writer without unwinding its tool or session guards."""

from __future__ import annotations

import multiprocessing
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest
from agent.approvals import ApprovalBroker
from agent.context.checkpoints import (
    bind_business_boundary,
    checkpoint_prefix_digest,
    compaction_payload,
    summary_message,
)
from agent.context.protocol import CompactionRecord
from agent.filesystem.models import ApprovalDecision, ApprovalItem, PendingFilesystemApproval
from agent.sessions import (
    Event,
    Session,
    SessionCacheEpoch,
    SessionModelContext,
    SessionModelHistory,
    SessionRolloutRecorder,
)
from agent.sessions.metadata import SessionMetadataStore
from agent.sessions.recovery import ToolTransactionReconciler
from agent.system_prompt import DESKTOP_CHAT_SURFACE

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    SessionManager,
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
    ProviderReasoningState,
)

_SID = "interrupted"
_MODEL = "deepseek/deepseek-v4-flash"
_EXIT = 73


class _CrashStore(JsonlSessionStore):
    def __init__(self, root: Path, stage: str) -> None:
        super().__init__(root)
        self.stage = stage

    def append_events(self, session_id: str, events: list[Event]) -> None:
        for index, event in enumerate(events):
            kind = event.type
            if kind == "rollout_commit":
                kind = event.payload["boundary"]
            if self.stage == f"before_{kind}" or self.stage == f"torn_{kind}":
                # Persist the actual encoded batch prefix, including its model
                # items. A lost commit need not have a malformed final line.
                super().append_events(session_id, events[:index])
                if self.stage.startswith("torn_"):
                    with (self.base_dir / f"{session_id}.jsonl").open("ab") as journal:
                        journal.write(event.to_jsonl().encode()[:30])
                        journal.flush()
                        os.fsync(journal.fileno())
                os._exit(_EXIT)
            if self.stage == f"after_{kind}":
                super().append_events(session_id, events[: index + 1])
                # The writer has fsynced, but its in-memory history is still old.
                os._exit(_EXIT)
        super().append_events(session_id, events)


class _Probe:
    tool_access = "query"
    name: ClassVar[str] = "read_probe"
    description: ClassVar[str] = "Read a named probe."
    execution_kind: ClassVar[str] = "parallel_read"
    parameters_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"key": {"type": "string", "enum": ["a", "b"]}},
        "required": ["key"],
        "additionalProperties": False,
    }

    def __init__(self, root: Path) -> None:
        self.root = root

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        # Count actual invocations independently of any results written by AF.
        key = args["key"]
        with (self.root / f"invoked-{key}").open("ab") as out:
            out.write(b"1")
        return ToolResult(text=f"probe-{key}")


class _Model:
    context_window = 128000

    def __init__(self, *, tools: bool) -> None:
        self.tools = tools
        self.requests: list[ModelRequest] = []

    def generate(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("only streaming is expected")

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.requests.append(request)
        if self.tools and len(self.requests) == 1:
            yield LLMTextDelta(text="checking probes")
            for index, key in enumerate(("a", "b")):
                yield LLMToolCallDelta(
                    index=index,
                    tool_call_id=f"call-{key}",
                    tool_name=_Probe.name,
                    args_json_delta=f'{{"key":"{key}"}}',
                )
            yield LLMTurnDone(
                stop_reason="tool_use",
                reasoning_state=ProviderReasoningState(
                    provider_id="deepseek",
                    model_id=_MODEL,
                    format="reasoning_content",
                    replay_scope="conversation",
                    payload="synthetic-state",
                ),
            )
            return
        yield LLMTextDelta(text="probes finished" if self.tools else "followup complete")
        yield LLMTurnDone(stop_reason="end_turn")


def _manager(
    root: Path, store: JsonlSessionStore, model: _Model, reconciler: ToolTransactionReconciler
) -> SessionManager:
    catalog = PersonaCatalog(external_dir=root / "personas")
    return SessionManager(
        store=store,
        llm_client_factory=lambda config: model,
        prompt_builder_factory=lambda uid: MarkdownPromptBuilder(persona_id=uid, catalog=catalog),
        context_manager_factory=NaiveContextManager,
        tool_registry=ToolRegistry([_Probe(root)]),
        runtime_instance_id="old" if model.tools else "new",
        transaction_reconciler=reconciler,
    )


def _crash(root: Path, stage: str) -> None:
    store = _CrashStore(root / "sessions", stage)
    manager = _manager(
        root, store, _Model(tools=True), ToolTransactionReconciler(store, runtime_instance_id="old")
    )

    def wait_for_approval(name: str, args: dict[str, Any]) -> None:
        broker = ApprovalBroker(mode_store=SessionMetadataStore(root / "metadata.json"))
        proposal = PendingFilesystemApproval.create(
            session_id=_SID,
            run_id="scan",
            tool_call_id=f"call-{args['key']}",
            reason=name,
            items=(ApprovalItem("probe", root / "fixture", "file", frozenset({"read_text"})),),
            actions=(),
        )

        def on_pending(payload: dict[str, object]) -> None:
            if payload["status"] == "pending" and broker.pending() == (proposal,):
                (root / "pending-id").write_text(proposal.request_id, encoding="utf-8")
                os._exit(_EXIT)

        broker.add_listener(on_pending)
        broker.request(proposal, timeout_seconds=2)
        raise AssertionError("expected an unresolved approval before dispatch")

    conversation = manager.start_conversation(
        manager.open_for_execution(_SID),
        tool_pre_hook=wait_for_approval if stage == "pending_approval" else None,
    )
    conversation.set_runtime_identity("old", "direct_start")
    conversation.append_run_started_event(
        run_id="scan", started_at=datetime.now(UTC), owner_runtime_instance_id="old"
    )
    list(conversation.stream("check both", run_id="scan", surface=DESKTOP_CHAT_SURFACE))
    raise AssertionError(f"crash point not reached: {stage}")


def _seed(store: JsonlSessionStore) -> None:
    session = Session.new(
        title="crash",
        session_id=_SID,
        persona="default",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        model=_MODEL,
        reasoning_preset="high",
    )
    session.append(Event("user_message", "old", session.created_at, {"content": "old raw input"}))
    store.create(session)
    record = bind_business_boundary(
        CompactionRecord(
            summary="old summary",
            checkpoint_version=3,
            scope="model",
            summary_source_from_uuid="old",
            covered_through_uuid="old",
            model_prefix_sha256=checkpoint_prefix_digest(["old"]),
            summary_message_uuid="summary",
            activity_id="cp",
        ),
        session.business_llm_messages,
        session.active_events,
    )
    history = SessionModelHistory(
        items=[summary_message(record.summary, record.summary_message_uuid, record.activity_id)],
        active_event_uuids=session.model_event_uuids(),
    )
    SessionRolloutRecorder(store=store, session=session).commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="manual_checkpoint",
        turn_terminal=True,
        context_events=[
            Event("compaction", record.activity_id, session.created_at, compaction_payload(record))
        ],
    )


@pytest.mark.parametrize(
    ("stage", "boundary", "dispatches", "results"),
    [
        ("before_user_message", "manual_checkpoint", 0, 0),
        ("before_user_input_accepted", "manual_checkpoint", 0, 0),
        ("after_user_input_accepted", "user_input_accepted", 0, 0),
        ("before_assistant_message", "provider_input_accepted", 0, 0),
        ("after_assistant_message", "provider_input_accepted", 0, 0),
        ("after_provider_reasoning_state", "provider_input_accepted", 0, 0),
        ("after_tool_call_request", "provider_input_accepted", 0, 0),
        ("before_tool_call_received", "provider_input_accepted", 0, 0),
        ("after_tool_call_received", "tool_call_received", 0, 0),
        ("pending_approval", "tool_call_received", 0, 0),
        ("before_tool_call_result", "tool_call_received", 2, 0),
        ("before_tool_result_completed", "tool_call_received", 2, 1),
        ("after_tool_result_completed", "tool_result_completed", 2, 1),
        ("torn_assistant_completed", "provider_input_accepted", 2, 2),
        ("after_assistant_completed", "assistant_completed", 2, 2),
    ],
)
def test_resume_after_writer_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    boundary: str,
    dispatches: int,
    results: int,
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    _seed(JsonlSessionStore(tmp_path / "sessions"))
    child = multiprocessing.get_context("spawn").Process(target=_crash, args=(tmp_path, stage))
    child.start()
    try:
        child.join(60)
        assert child.exitcode == _EXIT
    finally:
        if child.is_alive():
            child.terminate()
            child.join(10)
        child.close()

    store = JsonlSessionStore(tmp_path / "sessions")
    raw = store.load(_SID)
    restored = store.load_execution(_SID).restored_rollout
    assert restored is not None and restored.commit is not None
    assert raw.model_summary(list(restored.commit.messages)).status == "materialized"
    assert restored.commit.boundary == boundary
    commits = [e.uuid for e in raw.events if e.type == "rollout_commit"]
    assert restored.commit.commit_id == commits[-1]
    committed = [m.content for m in restored.commit.messages]
    assert committed.count("check both") == int(boundary != "manual_checkpoint")
    assert committed.count("probes finished") == int(boundary == "assistant_completed")
    assert raw.load_diagnostics.unhandled_tail_corruption == stage.startswith("torn_")
    assert len(raw.active_events_of_type("tool_call_result")) == results
    assert len(list(tmp_path.glob("invoked-*"))) == dispatches
    calls = [e.payload["tool_call_id"] for e in raw.active_events_of_type("tool_call_request")]
    if stage == "after_tool_call_request":
        assert calls == ["call-a"]
    if dispatches:
        assert calls == ["call-a", "call-b"]
    state = raw.active_events_of_type("provider_reasoning_state")
    replies = [e.payload["content"] for e in raw.active_events_of_type("assistant_message")]
    model = _Model(tools=False)
    recovered: list[str] = []
    reconciler = ToolTransactionReconciler(store, runtime_instance_id="new")
    reconciler.add_terminal_observer(lambda session, event: recovered.append(event.uuid))
    manager = _manager(tmp_path, store, model, reconciler)
    try:
        conversation = manager.start_conversation(manager.open_for_execution(_SID))
        assert model.requests == []
        if stage == "pending_approval":
            broker = ApprovalBroker(mode_store=SessionMetadataStore(tmp_path / "metadata.json"))
            old_id = (tmp_path / "pending-id").read_text(encoding="utf-8")
            assert not broker.decide(
                old_id,
                ApprovalDecision(approved_permissions={"probe": frozenset({"read_text"})}),
                session_id=_SID,
                run_id="scan",
            )
        list(conversation.stream("continue", run_id="next", surface=DESKTOP_CHAT_SURFACE))
    finally:
        manager.close()

    (request,) = model.requests
    messages = request.messages
    contents = [m.get("content") for m in messages]
    assert "old raw input" not in contents
    assert sum("old summary" in str(text) for text in contents) == 1
    assert contents.count("check both") == int(stage != "before_user_message")
    assert contents.count("continue") == 1
    assert [m["content"] for m in messages if m["role"] == "assistant"] == replies
    reasoning = [m["reasoning_content"] for m in messages if "reasoning_content" in m]
    assert reasoning == ["synthetic-state"] * len(state)
    assert [c["id"] for m in messages for c in m.get("tool_calls", [])] == calls
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == calls
    reopened = JsonlSessionStore(tmp_path / "sessions").load(_SID)
    paired = reopened.active_events_of_type("tool_call_result")
    assert [e.payload["tool_call_id"] for e in paired] == calls
    assert [m["content"] for m in messages if m["role"] == "tool"] == [
        e.payload["content"] for e in paired
    ]
    assert [e.uuid for e in paired[:results]] == [
        e.uuid for e in raw.active_events_of_type("tool_call_result")
    ]
    for unknown in paired[results:]:
        assert unknown.payload["executed"] == "unknown"
        assert unknown.payload["is_error"] is True
        assert unknown.payload["authorization_requested"] is False
    assert [p.read_bytes() for p in tmp_path.glob("invoked-*")] == [b"1"] * dispatches
    (terminal,) = reopened.active_events_of_type("run_terminal")
    assert recovered == [terminal.uuid]
    assert terminal.payload["status"] == "interrupted"
    assert terminal.payload["run_id"] == "scan"
