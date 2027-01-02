"""Startup submission revalidates one original destination, including retries."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from agent.approvals.broker import ApprovalBroker
from agent.session_requests.errors import InputTargetChanged
from agent.session_requests.user_input import UserInput
from agent.sessions.events import Event
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.routes.meta import register_routes as register_sessions
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_human_input import make_runtime

from agent import SessionMetadataStore
from llm_providers import LanguageModel, LLMStreamEvent, LLMTextDelta, LLMTurnDone, ModelRequest


def body(kind: dict[str, str], **props: object) -> dict[str, Any]:
    return {
        "thread_id": "target",
        "run_id": "startup-run",
        "messages": [{"role": "user", "id": "first-input", "content": "original text"}],
        "tools": [],
        "context": [],
        "state": {},
        "forwarded_props": {"inputTarget": kind, **props},
    }


@pytest.mark.parametrize("new_session", (True, False))
def test_conditional_first_input_and_replay(tmp_path: Path, new_session: bool) -> None:
    calls: list[ModelRequest] = []
    finished = threading.Event()

    class Model:
        context_window = 128_000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            calls.append(request)
            yield LLMTextDelta(text="reply")
            yield LLMTurnDone(stop_reason="end_turn")

    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, Model()))
    service = SessionRequestService(runtime)
    service.add_terminal_listener(lambda *_: finished.set())
    app = FastAPI()
    runtime = replace(runtime, session_request_service=service)
    register_routes(app, runtime)
    register_sessions(app, runtime)
    http = TestClient(app)
    endpoint = "/ag-ui/input/targeted"
    target = {"kind": "new"}
    if not new_session:
        original = manager.create("default", runtime.default_model, session_id="target")
        config = http.get("/v1/sessions/target/composer").json()
        assert config["created_at"] == original.created_at.isoformat()
        assert config["supports_input_target"] is True and config["navigation_visible"] is True
        target = {"kind": "existing", "createdAt": config["created_at"]}
    data = body(target)
    engine.start()
    try:
        assert http.post(endpoint + "/receipt", json=data).status_code == 404
        ack = http.post(endpoint, json=data)
        assert ack.status_code == 200, ack.text
        assert (
            ack.json()["sessionCreatedAt"]
            == manager.reader.identity("target").created_at.isoformat()
        )
        assert finished.wait(8)
        for path in (endpoint, endpoint + "/receipt"):
            assert http.post(path, json=data).json() == ack.json()
            assert http.post(path, json={**data, "run_id": "retry"}).json() == ack.json()
            changed = {**data, "messages": [{**data["messages"][0], "content": "other"}]}
            assert http.post(path, json=changed).status_code == 409
        assert len(calls) == 1
        manager.delete("target")
        # A lost response followed by permanent deletion must never recreate the target.
        assert http.post(endpoint, json=data).status_code in {409, 503}
        assert not manager.exists("target")
        successor = manager.create("default", runtime.default_model, session_id="target")
        assert http.post(endpoint, json=data).status_code == 409
        assert http.post(endpoint + "/receipt", json=data).status_code == 409
        assert manager.reader.identity("target").created_at == successor.created_at
        assert manager.reader.latest("target", "user_input_received") is None
    finally:
        engine.stop()
        manager.close()


def test_input_target_is_checked_at_append_after_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    original = manager.create("default", runtime.default_model, session_id="target")
    target = {"kind": "existing", "createdAt": original.created_at.isoformat()}
    service = SessionRequestService(runtime)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    persist = manager.append_received_input
    rejected: list[str] = []

    def replace_before_writer(sid: str, event: Event, **kwargs: Any) -> Event:
        manager.delete(sid)
        manager.create("default", runtime.default_model, session_id=sid)
        try:
            return persist(sid, event, **kwargs)
        except InputTargetChanged:
            rejected.append(event.uuid)
            raise

    monkeypatch.setattr(manager, "append_received_input", replace_before_writer)
    engine.start()
    try:
        response = TestClient(app).post("/ag-ui/input/targeted", json=body(target))
        assert response.status_code == 409, response.text
        assert rejected == ["first-input"]
        assert manager.reader.latest("target", "user_input_received") is None
    finally:
        engine.stop()
        manager.close()


def test_malformed_target_never_enters_legacy_submit(tmp_path: Path) -> None:
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    app = FastAPI()
    register_routes(app, runtime)
    http = TestClient(app)
    try:
        for target in ({}, {"kind": "existing"}, {"kind": "existing", "createdAt": "bogus"}):
            assert http.post("/ag-ui/input", json=body(target)).status_code == 400
        without_target = {**body({"kind": "new"}), "forwarded_props": {}}
        assert http.post("/ag-ui/input/targeted", json=without_target).status_code == 400
        assert http.post("/ag-ui/run", json=body({"kind": "new"})).status_code == 400
        assert not manager.exists("target")
    finally:
        manager.close()


def test_existing_start_applies_selected_model_but_steering_preserves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    calls: list[ModelRequest] = []

    class Model:
        context_window = 128_000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            calls.append(request)
            if len(calls) == 1:
                yield LLMTextDelta(text="early")
                entered.set()
                assert release.wait(8)
            yield LLMTextDelta(text="reply")
            yield LLMTurnDone(stop_reason="end_turn")

    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, Model()))
    session = manager.create("default", runtime.default_model, session_id="target")
    target = {"kind": "existing", "createdAt": session.created_at.isoformat()}
    first = body(
        target,
        applyModelConfig=True,
        modelConfig={"model": "kimi/kimi-k2.6", "reasoningPreset": "off"},
    )
    other = body(
        target,
        applyModelConfig=True,
        modelConfig={"model": "kimi/kimi-k2.6", "reasoningPreset": "on"},
    )
    other.update(
        run_id="second-run", messages=[{"role": "user", "id": "second-input", "content": "second"}]
    )
    service = SessionRequestService(runtime)
    service.add_terminal_listener(lambda *_: finished.set())
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    offer = engine.offer_user_input

    def on_offer(sid: str, message: UserInput) -> Any:
        ticket = offer(sid, message)
        if ticket and message.message_id == "second-input":
            assert message.expected_session_created_at == session.created_at
            release.set()
        return ticket

    monkeypatch.setattr(engine, "offer_user_input", on_offer)
    engine.start()
    try:
        http = TestClient(app)
        start = http.post("/ag-ui/input/targeted", json=first)
        assert start.status_code == 200, start.text
        assert entered.wait(8)
        assert engine.can_offer_user_input("target")
        assert not engine.can_offer_user_input("other")
        reply = http.post("/ag-ui/input/targeted", json=other)
        assert reply.status_code == 200, reply.text
        assert reply.json()["ownerRunId"] == "startup-run"
        assert finished.wait(8)
        assert not engine.can_offer_user_input("target")
        assert len(calls) == 2
        assert manager.composer_session("target").current_model_config.reasoning_preset == "off"
        assert http.post("/ag-ui/input/targeted/receipt", json=other).json() == reply.json()
    finally:
        release.set()
        engine.stop()
        manager.close()


@pytest.mark.parametrize("unrelated", (10, 1000))
def test_composer_uses_one_metadata_record_without_listing_other_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unrelated: int
) -> None:
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    manager.create("default", runtime.default_model, session_id="target")
    store = SessionMetadataStore(runtime.settings.sessions_dir / "metadata.json")
    monkeypatch.setattr(manager, "_metadata_store", store)
    manager.approval_mode_provider = ApprovalBroker(mode_store=store).mode_state
    records: dict[str, dict[str, object]] = {
        f"other-{i}": {"display_title": "old"} for i in range(unrelated)
    }
    records["target"] = {"approval_mode": "session_auto", "approval_mode_version": 1}
    store.path.write_text(json.dumps({"version": 1, "sessions": records}), encoding="utf-8")
    assert store.get("target").approval_mode == "session_auto"  # Finish the one-time migration.
    reads: list[object] = []
    decode = store._decode

    def record(row: tuple[object, ...]) -> Any:
        reads.append(row[0])
        return decode(row)

    def unexpected_list(*_args: object, **_kwargs: object) -> None:
        pytest.fail("restoring one target enumerated the session directory")

    monkeypatch.setattr(store, "_decode", record)
    monkeypatch.setattr(store, "load_all", unexpected_list)
    monkeypatch.setattr(manager, "list", unexpected_list)
    app = FastAPI()
    register_sessions(app, runtime)
    http = TestClient(app)
    try:
        response = http.get("/v1/sessions/target/composer")
        assert response.status_code == 200, response.text
        assert response.json()["approval_mode"] == "session_auto"
        assert response.json()["navigation_visible"] is True
        # The approval broker must obtain its own fresh authority after the display read.
        assert reads == ["target", "target"]
        other = SessionMetadataStore(store.path)
        other.compare_and_set_approval_mode("target", expected_version=1, mode="per_request")
        other.set_archived_at("target", datetime(2026, 12, 12, 10, tzinfo=UTC))
        updated = http.get("/v1/sessions/target/composer").json()
        assert updated["approval_mode"] == "per_request" and updated["navigation_visible"] is False
        assert reads == ["target"] * 4
    finally:
        manager.close()
