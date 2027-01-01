"""The same input must reach the same model boundary after releasing a session."""

from __future__ import annotations

import copy
import gc
import weakref
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agent.approvals import ApprovalBroker
from agent.approvals.models import SessionApprovalModeState
from agent.filesystem.models import ApprovalItem, PendingFilesystemApproval
from agent.sessions.metadata import SessionMetadataStore
from agent.sessions.recovery import ToolTransactionReconciler
from agent.sessions.residency import SessionResidency
from agent.sessions.steering import applied_input_event, received_input_event
from agent.system_prompt import DESKTOP_CHAT_SURFACE

from agent import Event, JsonlSessionStore, SessionManager, ToolRegistry, ToolResult
from llm_providers import (
    LLMStreamEvent,
    LLMTextDelta,
    LLMTurnDone,
    ModelRequest,
    ProviderAssistantTurn,
)

from .test_dynamic_context_cache_continuity import _MutableTimeProvider
from .test_session_rollout import _CountingEcho, _manager, _RecordingLLM, _ToolLoopLLM
from .test_session_write_compatibility import _seed


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))


@dataclass
class _Capture(_ToolLoopLLM):
    # Deliberately don't keep the request's runtime callbacks or transport session.
    metadata: list[tuple[Any, ...]] = field(default_factory=list)

    @staticmethod
    def answer(index: int) -> str:
        return f"answer-{index} " + "回复" * 350

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.metadata.append(
            (
                request.cache_key,
                copy.deepcopy(request.tools),
                copy.deepcopy(request.settings),
                request.control.transcript_item_domains,
            )
        )
        if not self.received:
            yield from super().stream(request)
            return
        self.received.append(copy.deepcopy(request.messages))
        text = self.answer(len(self.received))
        yield LLMTextDelta(text=text)
        yield LLMTurnDone(
            stop_reason="end_turn", assistant_turn=ProviderAssistantTurn(content=text)
        )


def _evict(manager: SessionManager, sid: str) -> None:
    policy = SessionResidency(max_entries=0)
    assert policy.sweep(
        manager.resident_states(),
        protected=manager.has_unresolved_tool_transactions,
        size=manager.resident_size,
        release=manager.release_idle_runtime,
        revision=manager.resident_revision,
    ) == (sid,)
    assert not manager.resident_states()


def _exercise(root: Path, version: int, *, evict: bool) -> _Capture:
    root.mkdir()
    path = _seed(root, version)
    sid = path.stem
    original = path.read_bytes()
    # Let the execution reader project the bodies, including the one invalidated by edit.
    discarded = "discarded " + "改" * 800
    shared = "shared once " + "投递" * 400
    tool_text = "result " + "工具原文" * 1200

    class LongEcho(_CountingEcho):
        def invoke(self, args: dict[str, Any]) -> ToolResult:
            super().invoke(args)
            return ToolResult(text=tool_text)

    model, tool = _Capture(), LongEcho()
    clock = _MutableTimeProvider(datetime(2027, 1, 2, 8, tzinfo=UTC))
    mode = SessionApprovalModeState("session_auto", 1)
    released: list[weakref.ReferenceType[object]] = []

    def new_manager() -> SessionManager:
        owner = _manager(root, model, registry=ToolRegistry([tool]), time_provider=clock)
        owner.approval_mode_provider = lambda _: mode
        return owner

    manager = new_manager()

    def turn(text: str, *, edit: str | None = None) -> None:
        conversation = manager.start_conversation(manager.open_for_execution(sid))
        run_id = f"run-{len(model.received)}"
        if edit is None:
            list(conversation.stream(text, run_id=run_id, surface=DESKTOP_CHAT_SURFACE))
        else:
            list(
                conversation.edit_resend_latest(
                    text, expected_user_content=edit, run_id=run_id, surface=DESKTOP_CHAT_SURFACE
                )
            )
        if evict:
            released.extend(
                [weakref.ref(conversation.session), weakref.ref(manager.resident_states()[sid])]
            )
            _evict(manager, sid)

    try:
        turn("use-tool")
        mode = SessionApprovalModeState("per_request", 2)
        turn(discarded)
        turn("corrected", edit=discarded)
        for _ in range(2):
            manager.append_delivered_message(
                sid,
                delivery_id="share",
                content=shared,
                source_session_id="inner",
                source_run_id="wake",
            )
        if evict:
            manager.close()
            manager = new_manager()
        turn("after-delivery")
        turn("continue")
        if evict:
            # Do this while the owner still lives. Closing the manager first
            # could mask an orphaned resident reference.
            gc.collect()
            assert all(ref() is None for ref in released)
        assert path.read_bytes().startswith(original)
        assert tool.invocations == 1
        assert len(model.received) == 6
        assert all(info[0] == sid for info in model.metadata)
        assert 'approval_mode="session_auto"' in str(model.received[0])
        assert 'approval_mode="per_request"' in str(model.received[2])
        final = model.received[-1]
        contents = [m.get("content") for m in final]
        assert discarded not in contents and model.answer(3) not in contents
        assert contents.count(model.answer(4)) == 1
        assert contents.count("corrected") == contents.count(shared) == 1
        assert contents.count(tool_text) == 1
        assert contents.count("accepted prefix" if version == 1 else "model only") == 1
        assert [m["tool_call_id"] for m in final if m["role"] == "tool"] == ["call-1"]
        return model
    finally:
        manager.close()


@pytest.mark.parametrize("version", [1, 2])
def test_repeated_eviction_matches_resident_with_edit_delivery_and_permission_change(
    tmp_path: Path, version: int
) -> None:
    resident = _exercise(tmp_path / "resident", version, evict=False)
    reopened = _exercise(tmp_path / "evicted", version, evict=True)
    assert reopened.received == resident.received
    assert reopened.metadata == resident.metadata


def test_unapplied_receipt_does_not_enter_model_on_eviction(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    model = _RecordingLLM()
    owner = _manager(tmp_path, model)
    delayed = "delayed input " + "迟到" * 400
    received = received_input_event(
        "late", "original", {"content": delayed}, request_fingerprint="late", source={}
    )
    try:
        conversation = owner.start_conversation(owner.open_for_execution(sid))
        list(conversation.stream("opening", surface=DESKTOP_CHAT_SURFACE))
        owner.append_received_input(sid, received)
        _evict(owner, sid)
        # A receipt is visible to the user, but not yet part of model history.
        conversation = owner.start_conversation(owner.open_for_execution(sid))
        assert all(m.uuid != "late" for m in conversation._session_model_history.items)
        assert len(model.received) == 1
        assert owner.append_received_input(sid, received).uuid == "late"
        owner.append_applied_inputs(sid, applied_input_event("original", 0, ["late"]))
        _evict(owner, sid)
        for i in range(2):
            conversation = owner.start_conversation(owner.open_for_execution(sid))
            list(conversation.stream(f"next-{i}", surface=DESKTOP_CHAT_SURFACE))
            assert [m.get("content") for m in model.received[-1]].count(delayed) == 1
            _evict(owner, sid)
        assert len(model.received) == 3
        assert sum(e.uuid == "late" for e in JsonlSessionStore(path.parent).load(sid).events) == 1
    finally:
        owner.close()


def test_approval_rechecked_after_eviction_and_kept_while_pending(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    broker = ApprovalBroker(mode_store=SessionMetadataStore(tmp_path / "metadata.json"))
    broker.set_session_mode(sid, mode="session_auto", expected_version=0)
    observed: list[tuple[str, tuple[str, ...]]] = []

    class Probe(_CountingEcho):
        def invoke(self, args: dict[str, Any]) -> ToolResult:
            request = PendingFilesystemApproval.create(
                session_id=sid,
                run_id=run,
                tool_call_id="call-1",
                reason="offline request",
                items=(ApprovalItem("test", tmp_path / "unused", "file", frozenset({"edit"})),),
                actions=(),
            )
            # This probe never touches the path. The invocation count stands for
            # the action that may only proceed after the host grants it.
            if broker.request(request, timeout_seconds=3).approved:
                return super().invoke(args)
            return ToolResult(text="declined")

    def decline(event: dict[str, object]) -> None:
        if event["status"] == "pending":
            (pending,) = broker.pending_for_session(sid)
            released = SessionResidency(max_entries=0).sweep(
                owner.resident_states(),
                protected=lambda key: bool(broker.pending_for_session(key)),
                size=owner.resident_size,
                release=owner.release_idle_runtime,
            )
            observed.append((pending.run_id, released))
            broker.decide(pending.request_id, pending.cancelled_decision())

    broker.add_listener(decline)
    tool = Probe()
    model = _ToolLoopLLM()
    owner = _manager(tmp_path, model, registry=ToolRegistry([tool]))
    owner.approval_mode_provider = broker.mode_state
    try:
        for run in ("before", "after"):
            model.received.clear()
            conversation = owner.start_conversation(owner.open_for_execution(sid))
            list(conversation.stream(run, run_id=run, surface=DESKTOP_CHAT_SURFACE))
            assert len(model.received) == 2
            assert tool.invocations == 1
            _evict(owner, sid)
            if run == "before":
                broker.set_session_mode(sid, mode="per_request", expected_version=1)
        assert observed == [("after", ())]
        assert not broker.pending()
        assert "declined" in str(model.received[-1])
    finally:
        owner.close()


@pytest.mark.parametrize("extension_proven", [True, False])
def test_reclaim_after_torn_tool_transaction_never_reinvokes_or_duplicates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extension_proven: bool,
) -> None:
    path = _seed(tmp_path)
    sid = path.stem
    tool = _CountingEcho()
    model = _RecordingLLM()
    store = JsonlSessionStore(path.parent)
    owner = _manager(tmp_path, model, registry=ToolRegistry([tool]), store=store)
    try:
        conversation = owner.start_conversation(owner.open_for_execution(sid))
        list(conversation.stream("first", surface=DESKTOP_CHAT_SURFACE))
        _evict(owner, sid)
    finally:
        owner.close()
    store.append_event(
        sid,
        Event(
            "tool_call_request",
            "unfinished",
            datetime.now(UTC),
            {"tool_call_id": "lost", "tool_name": tool.name, "args": {"message": "unsafe"}},
            {"run_id": "pending", "owner_runtime_instance_id": "old"},
        ),
    )
    with path.open("ab") as journal:
        journal.write(b'{"type":"tool_call_result"')
    before = path.read_bytes()
    store = JsonlSessionStore(path.parent)
    if not extension_proven:
        # No version handoff is available on a store with batch writes only.
        monkeypatch.setattr(store, "append_prepared_event", None)
    owner = _manager(
        tmp_path,
        model,
        registry=ToolRegistry([tool]),
        store=store,
        transaction_reconciler=ToolTransactionReconciler(store, runtime_instance_id="new"),
    )
    try:
        for i in range(2):
            loaded = owner.open_for_execution(sid)
            conversation = owner.start_conversation(loaded)
            if i == 0:
                # A successful fence on the pinned source preserves the cold
                # projection. Without proof the reconciler must read it again.
                assert (conversation.session is loaded) is extension_proven
            assert len(model.received) == i + 1
            list(conversation.stream(f"after-{i}", surface=DESKTOP_CHAT_SURFACE))
            _evict(owner, sid)
            assert tool.invocations == 0
            assert path.read_bytes().startswith(before)
            session = store.load(sid)
            assert not session.has_unresolved_tool_transactions()
            assert not session.load_diagnostics.unhandled_tail_corruption
            assert (
                sum(
                    e.type == "tool_call_result" and e.payload["tool_call_id"] == "lost"
                    for e in session.events
                )
                == 1
            )
            assert sum(m.get("tool_call_id") == "lost" for m in model.received[-1]) == 1
    finally:
        owner.close()
