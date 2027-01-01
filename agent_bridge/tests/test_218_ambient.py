"""Reopen after non-desktop writes, without another reply to refresh the checkpoint."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest.mock import patch
from uuid import uuid4

import pytest
from agent.runtime import RunOutcome
from agent.sessions import Event
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.routes.voice_sessions import register_voice_session_routes
from agent_bridge.session_bridge import PersistentBootstrap, SessionBridge
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_218_human_recovery import _Model, _send
from test_human_input import make_runtime

from agent import JsonlSessionStore


def _write(runtime: BridgeRuntime, action: str) -> str:
    manager = runtime.persistent_session_manager
    created = manager.reader.identity("room").created_at
    if action == "voice":
        app = FastAPI()
        register_voice_session_routes(app.router, runtime)
        target = {
            "session_id": "room",
            "expected_session_created_at": created.isoformat(),
            "call_id": str(uuid4()),
        }
        with TestClient(app) as client:
            assert client.post("/voice/sessions/bind", json=target).status_code == 200
            assert manager.open_for_execution("room").current_channel == "voice"
            assert client.post("/voice/sessions/release", json=target).status_code == 200
        return "channel_change"
    if action == "qq":
        # Project a successful receipt against an existing assistant item. No media transport.
        with manager.reader.snapshot("room") as read:
            source = read.latest("assistant_message")
        assert source is not None
        SessionBridge(runtime).record_image_delivery(
            "room",
            run_id="first",
            source=source.uuid,
            part_index=0,
            outcome="delivered",
            error_kind=None,
        )
        return "image_delivery"
    if action == "reminder":
        manager.append_external_event(
            "room",
            Event("todo_reminder", "todo", datetime.now(UTC), {"title": "read"}),
            if_absent=True,
        )
        return "todo_reminder"
    if action == "shares":
        for n in range(32):
            manager.append_delivered_message(
                "room",
                delivery_id=str(n),
                content=f"prepared-share-{n:02d}",
                source_session_id="other",
                source_run_id="wake",
            )
        return "assistant_message"
    if action == "scheduled":
        handle = SessionRequestService(runtime).submit(
            boot=PersistentBootstrap("room", "scheduled check", "default", runtime.default_model),
            run_id="task",
            user_event_id="scheduled:one",
            source={"kind": "scheduled_task", "task_id": "task", "occurrence_id": "one"},
            expected_created_at=created,
            supersede_background=False,
            detached=True,
        )
        terminal = handle.wait(10)
        assert terminal is not None and terminal.outcome == RunOutcome.COMPLETED
        return "run_terminal"
    conversation = manager.start_conversation(manager.open_for_execution("room"))
    list(
        conversation.dispatch_system_turn(
            source_kind=action,
            system_prompt_addendum="Check recent changes",
            presentation="none",
            run_id="wake",
        )
    )
    return "system_trigger"


@pytest.mark.parametrize(
    "action", ["voice", "qq", "reminder", "shares", "scheduled", "companionship", "todo_reminder"]
)
def test_reopen_and_continue_after_background_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    _send(tmp_path, "first", _Model(), RunOutcome.COMPLETED)
    model = _Model()
    runtime, manager, engine = make_runtime(tmp_path, model.client)
    store = cast(JsonlSessionStore, runtime.persistent_store)
    engine.start()
    try:
        with patch.object(store, "_iter_journal", wraps=store._iter_journal) as reads:
            kind = _write(runtime, action)
            with manager.reader.snapshot("room") as read:
                expected = read.latest(kind)
            assert expected is not None
            if action == "voice":
                assert expected.payload == {"from": "voice", "to": "text"}
            elif action == "qq":
                assert expected.payload["outcome"] == "delivered"
            elif action == "scheduled":
                assert expected.meta["run_id"] == "task"
            elif kind == "system_trigger":
                assert expected.payload["source_kind"] == action
            assert reads.call_count == 0
    finally:
        engine.stop()
        manager.close()
    assert len(model.requests) == int(action in {"scheduled", "companionship", "todo_reminder"})

    for _ in range(2):
        cold_model = _Model()
        runtime, owner, _engine = make_runtime(tmp_path, cold_model.client)
        store = cast(JsonlSessionStore, runtime.persistent_store)
        try:
            with patch.object(store, "_iter_journal", wraps=store._iter_journal) as reads:
                session = owner.open_for_execution("room")
                assert session.current_channel == "text"
                assert owner.reader.event("room", expected.uuid) == expected
                assert not cold_model.requests
                assert reads.call_count == 0
        finally:
            owner.close()

    final = _Model()
    _send(tmp_path, "continue", final, RunOutcome.COMPLETED)
    contents = [m.get("content") for m in final.requests[0].messages]
    assert contents.count("first") == contents.count("continue") == 1
    if action == "shares":
        assert [s for s in contents if isinstance(s, str) and s.startswith("prepared-share-")] == [
            f"prepared-share-{n:02d}" for n in range(32)
        ]
    assert not (tmp_path / "sessions" / ".execution").exists()
