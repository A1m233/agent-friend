"""Desktop retries retain their destination and original content across a Bridge restart."""

from __future__ import annotations

import threading
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from agent.conversation_events import InputReceived
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.routes.meta import register_routes as register_sessions
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from llm_providers.catalog import ModelRouteCapabilities
from test_human_input import make_runtime
from test_startup_input_contention import RecordingModel
from test_startup_input_target import body

from agent import AttachmentStore
from llm_providers import LanguageModel

SUBMIT = "/ag-ui/input/targeted"
LOOKUP = SUBMIT + "/receipt"


def _image(draft: str) -> dict[str, Any]:
    return {
        "type": "image",
        "source": {
            "type": "url",
            "value": f"/v1/attachments/drafts/{draft}/content",
            "mime_type": "image/png",
        },
    }


@pytest.mark.parametrize("new", [True, False], ids=["new", "existing"])
def test_rich_input_replay_after_bridge_restart_and_draft_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new: bool
) -> None:
    assets = AttachmentStore(tmp_path / "attachments")
    monkeypatch.setattr(BridgeRuntime, "session_files_available", property(lambda _: True))
    draft, ref = assets.import_image_bytes(b"\x89PNG\r\n\x1a\n1", display_name="one.png")
    target = {"kind": "new", "purpose": "ordinary"}
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model), assets)
    service = SessionRequestService(runtime)
    finished = threading.Event()
    service.add_terminal_listener(lambda *_: finished.set())
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    register_sessions(app, runtime)
    engine.start()
    try:
        with TestClient(app) as http:
            if not new:
                original = manager.create("default", runtime.default_model, session_id="target")
                config = http.get("/v1/sessions/target/composer").json()
                assert config["supports_ordinary_input_target"] is True
                target.update(kind="existing", createdAt=original.created_at.isoformat())
            data = body(target, skills=[{"id": "skill:one"}])
            data["messages"][0]["content"] = [{"type": "text", "text": "hello"}, _image(draft)]
            missing = http.post(LOOKUP, json=data)
            assert missing.status_code == 404, missing.text
            assert missing.json()["detail"]["error"] == "input_not_found"
            assert manager.exists("target") == (not new)
            assert not engine.list_run_snapshots()
            response = http.post(SUBMIT, json=data)
            assert response.status_code == 200, response.text
            ack = response.json()
            assert (
                ack["sessionCreatedAt"] == manager.reader.identity("target").created_at.isoformat()
            )
            assert finished.wait(8)
            event = manager.reader.event("target", "first-input")
            assert event and event.payload["attachments"][0]["asset_id"] == ref.asset_id
            assert event.payload["skills"][0]["id"] == "skill:one"
    finally:
        engine.stop()
        manager.close()

    assets.release_draft(draft)
    another, _ = assets.import_image_bytes(b"\x89PNG\r\n\x1a\n2", display_name="two.png")
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model), assets)
    app = FastAPI()
    register_routes(app, runtime)
    engine.start()
    try:
        with TestClient(app) as http:
            altered_attachment = deepcopy(data)
            altered_attachment["messages"][0]["content"][1] = _image(another)
            altered_skill = deepcopy(data)
            altered_skill["forwarded_props"]["skills"][0]["id"] = "skill:two"
            for endpoint in (LOOKUP, SUBMIT):
                assert http.post(endpoint, json={**data, "run_id": "retry"}).json() == ack
                assert http.post(endpoint, json=altered_attachment).status_code == 409
                assert http.post(endpoint, json=altered_skill).status_code == 409
            assert not engine.list_run_snapshots()
            assert assets.draft(another).display_name == "two.png"
            manager.delete("target")
            manager.create("default", runtime.default_model, session_id="target")
            for endpoint in (LOOKUP, SUBMIT):
                assert http.post(endpoint, json=data).status_code == 409
            assert manager.reader.latest("target", "user_input_received") is None
    finally:
        engine.stop()
        manager.close()


def test_ordinary_receipt_checks_original_quote_without_reopening_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    service = SessionRequestService(runtime)
    finished = threading.Event()
    service.add_terminal_listener(lambda *_: finished.set())
    pushes: list[InputReceived] = []
    service.add_output_listener(
        lambda _, __, event: pushes.append(event) if isinstance(event, InputReceived) else None
    )
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    engine.start()
    try:
        with TestClient(app) as http:
            first = http.post(SUBMIT, json=body({"kind": "new"})).json()
            assert finished.wait(8)
            finished.clear()
            target = {"kind": "existing", "createdAt": first["sessionCreatedAt"]}
            quote = {
                "reference_id": "q",
                "source_role": "assistant",
                "availability": "available",
                "quoted_text": "original text",
                "source": {"kind": "session_message", "message_event_uuid": "first-input"},
                "locator": {"kind": "whole_message"},
            }
            data = body(target, quotedTextReferences=[quote])
            data["messages"][0]["id"] = "quoted"
            data["run_id"] = "second"
            # A startup-only request, a misspelled purpose or an unknown guard cannot opt in.
            for extra in ({}, {"purpose": "other"}, {"purpose": "ordinary", "other": "1"}):
                data["forwarded_props"]["inputTarget"] = {**target, **extra}
                assert http.post(SUBMIT, json=data).status_code == 400
            data["forwarded_props"]["inputTarget"] = {**target, "purpose": "ordinary"}
            response = http.post(SUBMIT, json=data)
            assert response.status_code == 200, response.text
            assert finished.wait(8)
            event = manager.reader.event("target", "quoted")
            assert event and event.payload["references"][0]["source_role"] == "user"
            assert [(p.message_id, p.session_created_at) for p in pushes] == [
                ("first-input", first["sessionCreatedAt"]),
                ("quoted", first["sessionCreatedAt"]),
            ]

            def unexpected_lookup(*args: Any, **kwargs: Any) -> None:
                pytest.fail("a confirmed quote must not depend on a still-active anchor")

            monkeypatch.setattr(manager.reader, "events_by_id", unexpected_lookup)
            for endpoint in (LOOKUP, SUBMIT):
                assert http.post(endpoint, json=data).json() == response.json()
                changed = deepcopy(data)
                changed["forwarded_props"]["quotedTextReferences"][0]["quoted_text"] = "changed"
                assert http.post(endpoint, json=changed).status_code == 409
            assert len(model.calls) == 2
    finally:
        engine.stop()
        manager.close()


def test_attachment_with_requested_model_is_checked_before_configuration_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assets = AttachmentStore(tmp_path / "attachments")
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model), assets)
    monkeypatch.setattr(BridgeRuntime, "session_files_available", property(lambda _: True))
    allowed = {runtime.default_model}
    monkeypatch.setattr(
        BridgeRuntime,
        "attachment_capabilities",
        lambda _self, name: ModelRouteCapabilities(tool_calling=name in allowed),
    )
    draft, _ = assets.import_image_bytes(b"\x89PNG\r\n\x1a\n1", display_name="one.png")
    original = manager.create("default", runtime.default_model, session_id="target")
    target = {
        "kind": "existing",
        "createdAt": original.created_at.isoformat(),
        "purpose": "ordinary",
    }
    requested = "kimi/kimi-k2.6"
    data = body(
        target, applyModelConfig=True, modelConfig={"model": requested, "reasoningPreset": "off"}
    )
    data["messages"][0]["content"] = [_image(draft)]
    service = SessionRequestService(runtime)
    finished = threading.Event()
    service.add_terminal_listener(lambda *_: finished.set())
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    engine.start()
    try:
        with TestClient(app) as http:
            refused = http.post(SUBMIT, json=data)
            assert refused.status_code == 400, refused.text
            assert refused.json()["detail"]["error"] == "attachment_file_processing_unavailable"
            assert manager.composer_session("target").current_model == runtime.default_model
            assert not engine.list_run_snapshots()
            # If a live receiver seals after preflight, the successor must still
            # validate its own model before changing the session or accepting.
            with monkeypatch.context() as race:
                race.setattr(engine, "can_offer_user_input", lambda sid: True)
                sealed = http.post(SUBMIT, json=data)
                assert sealed.status_code == 400
                assert sealed.json()["detail"]["error"] == "attachment_file_processing_unavailable"
                assert manager.composer_session("target").current_model == runtime.default_model
                assert not engine.list_run_snapshots()
            allowed = {requested}
            receipt = http.post(SUBMIT, json=data)
            assert receipt.status_code == 200, receipt.text
            assert finished.wait(8)
            assert manager.composer_session("target").current_model == requested
    finally:
        engine.stop()
        manager.close()


def test_closed_target_can_confirm_receipt_but_never_authorize_resubmission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    service = SessionRequestService(runtime)
    finished = threading.Event()
    service.add_terminal_listener(lambda *_: finished.set())
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    original = manager.create("default", runtime.default_model, session_id="target")
    data = body(
        {
            "kind": "existing",
            "createdAt": original.created_at.isoformat(),
            "purpose": "ordinary",
        }
    )
    engine.start()
    try:
        with TestClient(app) as http:
            response = http.post(SUBMIT, json=data)
            assert response.status_code == 200, response.text
            assert finished.wait(8)
            monkeypatch.setattr(manager, "is_archived", lambda sid: True)
            assert http.post(LOOKUP, json=data).json() == response.json()
            data["messages"][0]["id"] = "never-submitted"
            for endpoint in (LOOKUP, SUBMIT):
                unavailable = http.post(endpoint, json=data)
                assert unavailable.status_code == 409
                assert unavailable.json()["detail"]["error"] == "target_session_archived"
            assert len(model.calls) == 1
    finally:
        engine.stop()
        manager.close()
