from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest
from agent.conversation_events import ConversationEvent, TextDelta, TurnDone
from agent.runtime import AgentRuntime, RunOutcome
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import InputReceipt, UserInput
from agent.sessions.events import Event, EventType
from agent.sessions.steering import received_input_event
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.routes.meta import register_routes as register_session_routes
from agent_bridge.session_requests import SessionRequestService
from agent_bridge.settings import BridgeSettings
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent import (
    AttachmentStore,
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    SessionManager,
    make_default_registry,
)
from llm_providers import (
    LanguageModel,
    LLMStreamEvent,
    LLMTextDelta,
    LLMTurnDone,
    ModelRequest,
    ModelResponse,
    ModelRuntimeConfig,
)


def make_runtime(
    tmp_path: Path,
    factory: Callable[[ModelRuntimeConfig], LanguageModel],
    assets: AttachmentStore | None = None,
) -> tuple[BridgeRuntime, SessionManager, AgentRuntime]:
    settings = BridgeSettings(sessions_dir=tmp_path / "sessions", memory_enabled=False)
    store = JsonlSessionStore(settings.sessions_dir)
    tools = make_default_registry()
    manager = SessionManager(
        store=store,
        llm_client_factory=factory,
        prompt_builder_factory=lambda p: MarkdownPromptBuilder(persona_id=p),
        context_manager_factory=NaiveContextManager,
        tool_registry=tools,
    )
    agent_runtime = AgentRuntime(conversation_factory=lambda _: cast(Conversation, None))
    runtime = BridgeRuntime(
        settings=settings,
        persistent_store=store,
        transient_store=store,
        persistent_session_manager=manager,
        catalog=PersonaCatalog(),
        tool_registry=tools,
        prompt_builder_factory=lambda p: MarkdownPromptBuilder(persona_id=p),
        default_persona="default",
        default_model="deepseek/deepseek-chat",
        attachment_store=assets,
        agent_runtime=agent_runtime,
    )
    return runtime, manager, agent_runtime


def test_input_receipts_survive_lost_ack_and_expired_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io

    from PIL import Image

    assets = AttachmentStore(tmp_path / "assets")
    monkeypatch.setattr(BridgeRuntime, "session_files_available", property(lambda _: True))
    data = io.BytesIO()
    Image.new("RGB", (2, 2)).save(data, format="PNG")
    draft, ref = assets.import_image_bytes(data.getvalue(), display_name="sample.png")
    started, finish, terminal = threading.Event(), threading.Event(), threading.Event()
    seen: list[list[str]] = []
    calls: list[str] = []
    finishes: list[tuple[str, RunOutcome]] = []
    runtime, manager, agent_runtime = make_runtime(
        tmp_path, lambda _: cast(LanguageModel, Mock(context_window=128_000)), assets
    )
    service = SessionRequestService(runtime)

    def on_terminal(sid: str, run_id: str, outcome: RunOutcome, reason: str) -> None:
        finishes.append((run_id, outcome))
        terminal.set()

    service.add_terminal_listener(on_terminal)
    service.add_output_listener(lambda sid, run, event: calls.append(event.type))

    def stream(
        conv: Conversation, _: str, *, input_buffer: RunInputBuffer, **kwargs: Any
    ) -> Iterator[ConversationEvent]:
        run_id = input_buffer.run_id

        def persist(message: UserInput) -> InputReceipt:
            event = manager.append_received_input(
                "room",
                received_input_event(
                    message.message_id,
                    run_id,
                    message.event_payload(),
                    request_fingerprint=message.fingerprint,
                    source=message.source,
                ),
            )
            return InputReceipt("room", run_id, message.message_id, event.meta["previous_event_id"])

        started.set()
        while True:
            revision = input_buffer.revision
            input_buffer.receive(persist)
            batch = [item.message_id for item in input_buffer.pending_inputs()]
            if batch:
                seen.append(batch)
                input_buffer.mark_applied(batch)
            if finish.is_set() and input_buffer.try_seal():
                break
            input_buffer.wait_for_change(revision, 0.02)
        # More output than a handle's queue: only the bridge's one consumer can drain it.
        for _i in range(150):
            yield TextDelta(text="a")
        yield TurnDone()

    monkeypatch.setattr(Conversation, "stream", stream)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    client = TestClient(app)
    agent_runtime.start()

    def body(mid: str, candidate: str, text: str, draft_id: str | None = None) -> dict[str, Any]:
        content: Any = text
        if draft_id:
            content = [
                {"type": "text", "text": text},
                {
                    "type": "image",
                    "source": {
                        "type": "url",
                        "value": f"/v1/attachments/drafts/{draft_id}/content",
                        "mime_type": "image/png",
                    },
                },
            ]
        return {
            "thread_id": "room",
            "run_id": candidate,
            "messages": [{"id": mid, "role": "user", "content": content}],
            "tools": [],
            "context": [],
            "state": {},
            "forwarded_props": {},
        }

    try:
        assert client.get("/v1/sessions/room/inputs/first").status_code == 404
        first = client.post("/ag-ui/input", json=body("first", "run-1", "hello", draft))
        assert first.status_code == 200, first.text
        assert first.json()["ownerRunId"] == "run-1"
        assert started.wait(5)
        assets.release_draft(draft)
        assert (
            client.post("/ag-ui/input", json=body("first", "retry", "hello", draft)).json()
            == first.json()
        )
        assert (
            client.post("/ag-ui/input", json=body("first", "retry", "changed", draft)).status_code
            == 409
        )
        assert client.get("/v1/sessions/room/inputs/first").json() == first.json()
        persisted = manager.reader.event("room", "first")
        assert persisted and persisted.payload["attachments"][0]["asset_id"] == ref.asset_id
        followup = body("second", "other-candidate", "new direction")
        ref_source = {"kind": "session_message", "message_event_uuid": "missing"}
        followup["forwarded_props"]["quotedTextReferences"] = [
            {
                "reference_id": "r1",
                "availability": "available",
                "quoted_text": "hello",
                "source_role": "assistant",
                "source": ref_source,
                "locator": {"kind": "whole_message"},
            }
        ]
        rejected = client.post("/ag-ui/input", json=followup)
        assert rejected.status_code == 409
        assert rejected.json()["detail"]["error"] == "invalid_message_reference"
        assert client.get("/v1/sessions/room/inputs/second").status_code == 404
        ref_source["message_event_uuid"] = "first"
        second = client.post("/ag-ui/input", json=followup)
        assert second.status_code == 200, second.text
        assert second.json()["ownerRunId"] == "run-1"
        assert client.post("/ag-ui/input", json=followup).json() == second.json()
        steered = manager.reader.event("room", "second")
        assert steered and steered.payload["references"][0]["source_role"] == "user"
        assert not terminal.is_set()
        finish.set()
        assert terminal.wait(5)
        assert finishes == [("run-1", RunOutcome.COMPLETED)]
        assert [mid for batch in seen for mid in batch] == ["first", "second"]
        assert calls.count("text_delta") == 150
        assert not service.store.list(
            "room"
        )  # Ordinary messages never become scheduled request rows.
        terminal.clear()
        third = client.post("/ag-ui/input", json=body("third", "run-1", "after finish"))
        assert third.status_code == 200, third.text
        assert third.json()["ownerRunId"] != "run-1"
        assert terminal.wait(5)
        assert finishes[-1] == (third.json()["ownerRunId"], RunOutcome.COMPLETED)

        original = manager.append_received_input

        def fail_append(sid: str, event: Event) -> Event:
            if event.uuid == "ack-lost":
                original(sid, event)
            raise OSError("simulated receipt write failure")

        monkeypatch.setattr(manager, "append_received_input", fail_append)
        lost = client.post("/ag-ui/input", json=body("ack-lost", "run-lost", "written"))
        assert lost.status_code == 200, lost.text
        assert client.get("/v1/sessions/room/inputs/ack-lost").json() == lost.json()
        failed = client.post("/ag-ui/input", json=body("not-written", "run-failed", "missing"))
        assert failed.status_code == 503
        assert failed.json()["detail"]["error"] == "input_unconfirmed"
        assert client.get("/v1/sessions/room/inputs/not-written").status_code == 404
    finally:
        finish.set()
        agent_runtime.stop()
        manager.close()


@pytest.mark.parametrize("resume", [False, True], ids=["new-run", "continue-tool-result"])
def test_http_steer_reaches_next_model_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resume: bool,
) -> None:
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    requests: list[ModelRequest] = []
    output: list[ConversationEvent] = []

    class Model:
        context_window = 128_000

        def generate(self, request: ModelRequest) -> ModelResponse:
            raise AssertionError("unexpected nonstreaming request")

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            requests.append(request)
            if len(requests) == 1:
                yield LLMTextDelta(text="prefix")
                entered.set()
                assert release.wait(8)
                yield LLMTextDelta(text="superseded")
            else:
                yield LLMTextDelta(text="new answer")
            yield LLMTurnDone(stop_reason="end_turn")

    runtime, manager, engine = make_runtime(tmp_path, lambda _: Model())
    service = SessionRequestService(runtime)
    service.add_output_listener(lambda sid, rid, event: output.append(event))
    service.add_terminal_listener(lambda sid, rid, result, reason: done.set())
    app = FastAPI()
    runtime = replace(runtime, session_request_service=service)
    register_routes(app, runtime)
    register_session_routes(app, runtime)
    http = TestClient(app)
    sid = "integration"
    if resume:
        manager.create(persona="default", model=runtime.default_model, session_id=sid)
        seed: list[tuple[EventType, dict[str, Any]]] = [
            ("run_started", {"run_id": "old", "started_at": datetime.now(UTC).isoformat()}),
            ("user_message", {"content": "first request"}),
            ("run_error", {"run_id": "old", "code": "upstream_transient", "recoverable": True}),
            ("run_terminal", {"run_id": "old", "status": "failed"}),
        ]
        for kind, payload in seed:
            runtime.persistent_store.append_event(
                sid,
                Event(kind, f"old-{kind}", datetime.now(UTC), payload, meta={"run_id": "old"}),
            )
    offer = engine.offer_user_input

    def forward(session_id: str, message: UserInput) -> Any:
        ticket = offer(session_id, message)
        if ticket is not None and message.message_id == "second":
            release.set()
        return ticket

    monkeypatch.setattr(engine, "offer_user_input", forward)

    def post(mid: str, candidate: str, value: str) -> Any:
        return http.post(
            "/ag-ui/input",
            json={
                "thread_id": sid,
                "run_id": candidate,
                "messages": [{"role": "user", "id": mid, "content": value}],
                "tools": [],
                "state": {},
                "context": [],
                "forwarded_props": {},
            },
        )

    engine.start()
    try:
        with ThreadPoolExecutor(1) as worker:
            if resume:
                response = worker.submit(
                    http.post,
                    f"/v1/sessions/{sid}/continue-tool-result",
                    json={"runId": "current", "sourceRunId": "old"},
                )
            else:
                response = None
                first = post("first", "current", "first request")
                assert first.status_code == 200, first.text
            try:
                assert entered.wait(8)
                second = post("second", "candidate", "use the revision")
                assert second.status_code == 200, second.text
                assert second.json()["ownerRunId"] == "current"
                assert done.wait(8)
            finally:
                release.set()
            if response:
                finished = response.result(timeout=8)
                assert finished.status_code == 200, finished.text
                assert '"type":"RUN_ERROR"' not in finished.text
        assert len(requests) == 2
        latest = [m.get("content") for m in requests[-1].messages if m.get("role") == "user"]
        assert latest.count("use the revision") == 1, latest
        assert sum(e.type == "input_received" and e.message_id == "second" for e in output) == 1
        assert [e.text for e in output if isinstance(e, TextDelta)][-1] == "new answer"
        assert engine.get_run_snapshot("candidate") is None
    finally:
        release.set()
        engine.stop()
        manager.close()
