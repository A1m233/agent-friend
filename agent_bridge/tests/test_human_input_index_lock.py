"""The public input receipt stays unknown while its SQLite projection is locked."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Event as Signal
from typing import cast

import pytest
from agent.runtime import RunOutcome
from agent.sessions.business_index import reads
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_human_input import make_runtime

from agent import JsonlSessionStore
from llm_providers import LanguageModel, LLMStreamEvent, LLMTextDelta, LLMTurnDone, ModelRequest


@pytest.mark.parametrize("release_during_request", [True, False], ids=["short", "sustained"])
def test_first_input_recovers_after_index_lock_and_executes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_during_request: bool
) -> None:
    calls: list[ModelRequest] = []
    outcomes: list[RunOutcome] = []
    done = Signal()

    class Model:
        context_window = 128_000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            calls.append(request)
            yield LLMTextDelta(text="ok")
            yield LLMTurnDone(stop_reason="end_turn")

    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, Model()))
    manager.create("default", runtime.default_model, session_id="room")
    store = cast(JsonlSessionStore, runtime.persistent_store)
    assert store.reader.event("room", "room") is not None
    service = SessionRequestService(runtime)

    def completed(sid: str, rid: str, outcome: RunOutcome, reason: str) -> None:
        outcomes.append(outcome)
        done.set()

    service.add_terminal_listener(completed)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    payload = {
        "thread_id": "room",
        "run_id": "first-run",
        "messages": [{"id": "first-input", "role": "user", "content": "hi"}],
        "tools": [],
        "context": [],
        "state": {},
        "forwarded_props": {},
    }
    lookup = "/v1/sessions/room/inputs/first-input"
    engine.start()
    try:
        with TestClient(app) as client:
            with closing(
                sqlite3.connect(store._business_index.path("room"), check_same_thread=False)
            ) as blocker:
                blocker.execute("PRAGMA journal_mode=DELETE")
                blocker.execute("BEGIN EXCLUSIVE")
                if release_during_request:
                    # Release after this request actually sees BUSY, regardless of scheduling.
                    with monkeypatch.context() as m:
                        m.setattr(reads, "sleep", lambda seconds: blocker.rollback())
                        first = client.post("/ag-ui/input", json=payload)
                    assert not blocker.in_transaction
                else:
                    failed = client.post("/ag-ui/input", json=payload)
                    assert failed.status_code == 503, failed.text
                    assert failed.json()["detail"]["error"] == "input_unconfirmed"
                    assert client.get(lookup).status_code == 503
                    assert not calls and not outcomes
            if not release_during_request:
                assert client.get(lookup).status_code == 404
                first = client.post("/ag-ui/input", json=payload)
            assert first.status_code == 200, first.text
            assert first.json()["ownerRunId"] == "first-run"
            assert done.wait(10)
            assert outcomes == [RunOutcome.COMPLETED]
            assert client.get(lookup).json() == first.json()
            assert client.post("/ag-ui/input", json=payload).json() == first.json()
            assert len(calls) == 1
        events = JsonlSessionStore(runtime.settings.sessions_dir).load("room").events
        assert [e.uuid for e in events if e.type == "user_input_received"] == ["first-input"]
        assert [e.payload["message_ids"] for e in events if e.type == "input_applied"] == [
            ["first-input"]
        ]
    finally:
        engine.stop()
        manager.close()
