"""Exercise durable human inputs through the real admission, execution and stop paths."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from threading import Event as Signal
from typing import cast
from unittest.mock import patch

import pytest
from agent.runtime import RunOutcome
from agent.runtime.models import RunCancelResult
from agent.session_requests.target import DesktopInputTarget
from agent.session_requests.user_input import InputReceipt
from agent.sessions.recovery import ToolTransactionReconciler
from agent_bridge.session_bridge import PersistentBootstrap
from agent_bridge.session_requests import SessionRequestService
from test_human_input import make_runtime
from test_startup_input_contention import wait_for_ready_preparation

from agent import JsonlSessionStore
from llm_providers import (
    LanguageModel,
    LLMStreamEvent,
    LLMTextDelta,
    LLMTurnDone,
    ModelRequest,
    ModelRuntimeConfig,
)


class _Model:
    context_window = 128_000

    def __init__(self, action: str = "reply") -> None:
        self.action = action
        self.entered, self.resume = Signal(), Signal()
        self.requests: list[ModelRequest] = []

    def client(self, _: ModelRuntimeConfig) -> LanguageModel:
        return cast(LanguageModel, self)

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.requests.append(request)
        if self.action == "partial":
            yield LLMTextDelta(text="seen part")
        if self.action == "error":
            raise RuntimeError("offline provider failed")
        if self.action in ("stop", "partial"):
            self.entered.set()
            assert self.resume.wait(10)
        yield LLMTextDelta(text="model reply")
        yield LLMTurnDone(stop_reason="end_turn")


def _send(
    root: Path, turn: str, model: _Model, outcome: RunOutcome, *, change_model: bool = False
) -> InputReceipt:
    runtime, manager, engine = make_runtime(root, model.client)
    store = cast(JsonlSessionStore, runtime.persistent_store)
    manager._transaction_reconciler = ToolTransactionReconciler(store, runtime_instance_id=turn)
    service = SessionRequestService(runtime)
    outcomes: list[RunOutcome] = []
    finished = Signal()

    def on_terminal(sid: str, rid: str, result: RunOutcome, reason: str) -> None:
        assert sid == "room" and rid == turn
        outcomes.append(result)
        finished.set()

    service.add_terminal_listener(on_terminal)
    engine.start()
    try:
        if turn == "first":
            manager.create("default", runtime.default_model, session_id="room")
        created = manager.reader.identity("room").created_at
        target = DesktopInputTarget(
            created,
            {
                "target": {
                    "kind": "existing",
                    "createdAt": created.isoformat(),
                    "purpose": "ordinary",
                }
            },
        )
        message_id = f"input-{turn}"
        with patch.object(store, "_iter_journal", wraps=store._iter_journal) as reads:
            if change_model:
                manager.update_model_config(
                    "room", model="deepseek/deepseek-reasoner", reasoning_preset=None
                )
            with (
                service.input_admission.submitting(("room", message_id)),
                manager.foreground_execution("room"),
            ):
                receipt = service.receive_human(
                    boot=PersistentBootstrap("room", turn, "default", runtime.default_model),
                    run_id=turn,
                    user_event_id=message_id,
                    target=target,
                )
            if outcome is RunOutcome.CANCELLED:
                assert model.entered.wait(10)
                assert service.cancel("room", turn)[0] is RunCancelResult.ACCEPTED
                model.resume.set()
            assert finished.wait(10)
            assert outcomes == [outcome]
            assert len(model.requests) == 1
            assert receipt == service.lookup_target_input("room", message_id, turn, target)
            if turn != "first":
                assert reads.call_count == 0
        return receipt
    finally:
        model.resume.set()
        engine.stop()
        manager.close()


def _reopen(root: Path, receipt: InputReceipt, *, prewarm: bool, model_changed: bool) -> None:
    model = _Model()
    runtime, manager, _ = make_runtime(root, model.client)
    store = cast(JsonlSessionStore, runtime.persistent_store)
    manager._transaction_reconciler = ToolTransactionReconciler(store, runtime_instance_id="new")
    try:
        with patch.object(store, "_iter_journal", wraps=store._iter_journal) as reads:
            if prewarm:
                wait_for_ready_preparation(manager, "room")
            conv = manager.start_conversation(manager.open_for_execution("room"))
            if model_changed:
                assert conv.current_model == "deepseek/deepseek-reasoner"
            service = SessionRequestService(runtime)
            assert service.lookup_human_input("room", receipt.message_id) == receipt
            assert reads.call_count == 0
            assert not model.requests
    finally:
        manager.close()


@pytest.mark.parametrize("action", ["stop", "partial", "error", "switch"])
def test_reopening_without_another_successful_turn_does_not_replay_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    previous = _send(tmp_path, "first", _Model(), RunOutcome.COMPLETED)
    folder = tmp_path / "sessions"
    if action == "switch":
        # A cold configuration change without sending is independent of model execution.
        runtime, owner, _ = make_runtime(tmp_path, _Model().client)
        store = cast(JsonlSessionStore, runtime.persistent_store)
        try:
            with patch.object(store, "_iter_journal", wraps=store._iter_journal) as reads:
                owner.update_model_config(
                    "room", model="deepseek/deepseek-reasoner", reasoning_preset=None
                )
                assert reads.call_count == 0
        finally:
            owner.close()
    else:
        expected = RunOutcome.FAILED if action == "error" else RunOutcome.CANCELLED
        previous = _send(tmp_path, "interrupted", _Model(action), expected)

    # A speculative read and an actual bind, in different owners. No model calls and no
    # successful reply between them to mask repeated replays of the interrupted suffix.
    for prewarm in (True, False):
        _reopen(tmp_path, previous, prewarm=prewarm, model_changed=action == "switch")

    final = _Model()
    latest = _send(
        tmp_path, "continue", final, RunOutcome.COMPLETED, change_model=action != "switch"
    )
    _reopen(tmp_path, latest, prewarm=False, model_changed=True)
    contents = [message.get("content") for message in final.requests[0].messages]
    assert contents.count("first") == contents.count("continue") == 1
    assert contents.count("interrupted") == int(action != "switch")
    assert not (folder / ".execution").exists()
    events = JsonlSessionStore(folder).load("room").events
    turns = ["first", *(["interrupted"] if action != "switch" else []), "continue"]
    assert [e.uuid for e in events if e.type == "user_input_received"] == [
        f"input-{turn}" for turn in turns
    ]
    terminals = [e for e in events if e.type == "run_terminal"]
    assert [e.meta["run_id"] for e in terminals] == turns
    if action != "switch":
        assert terminals[1].payload["status"] == ("failed" if action == "error" else "interrupted")
    if action == "partial":
        assert (
            sum(
                e.type == "assistant_message"
                and e.payload.get("content") == "seen part"
                and e.payload.get("partial") is True
                for e in events
            )
            == 1
        )
