from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from agent.conversation_events import ConversationEvent, TextDelta, TurnDone
from agent.runtime import AgentRuntime, RunOutcome
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import InputReceipt, UserInput
from agent.sessions import SessionPersistError
from agent.sessions.events import Event, EventType
from agent.sessions.steering import received_input_event, received_user_input
from agent.system_prompt import DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.protocols.im.provider import OutboundSendResult
from agent_bridge.routes.meta import register_routes as register_session_routes
from agent_bridge.session_bridge import PersistentBootstrap
from agent_bridge.session_delivery.service import SessionDeliveryService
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


def test_first_http_input_after_a_torn_write_recovers_and_completes(tmp_path: Path) -> None:
    calls: list[ModelRequest] = []

    class Model:
        context_window = 128_000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            calls.append(request)
            yield LLMTextDelta(text="reply")
            yield LLMTurnDone(stop_reason="end_turn")

    def factory(_: ModelRuntimeConfig) -> LanguageModel:
        return cast(LanguageModel, Model())

    runtime, first, _ = make_runtime(tmp_path, factory)
    session = first.create("default", runtime.default_model, session_id="room")
    list(first.start_conversation(session).stream("before the crash"))
    first.close()
    path = runtime.settings.sessions_dir / "room.jsonl"
    fragment = b'{"type":"model_transcript_item","uuid":"partial'
    with path.open("ab") as journal:
        journal.write(fragment)

    runtime, manager, engine = make_runtime(tmp_path, factory)
    service = SessionRequestService(runtime)
    done = threading.Event()
    outcomes: list[RunOutcome] = []

    def on_terminal(sid: str, run_id: str, outcome: RunOutcome, reason: str) -> None:
        outcomes.append(outcome)
        done.set()

    service.add_terminal_listener(on_terminal)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    body = {
        "thread_id": "room",
        "run_id": "after-restart",
        "messages": [{"id": "new-input", "role": "user", "content": "continue"}],
        "tools": [],
        "context": [],
        "state": {},
        "forwarded_props": {},
    }
    engine.start()
    try:
        with TestClient(app) as http:
            receipt = http.post("/ag-ui/input", json=body)
            assert receipt.status_code == 200, receipt.text
            assert done.wait(5)
            assert outcomes == [RunOutcome.COMPLETED]
            assert http.post("/ag-ui/input", json=body).json() == receipt.json()
        assert len(calls) == 2
        events = JsonlSessionStore(runtime.settings.sessions_dir).load("room").events
        recovery = next(e for e in events if e.payload.get("starts_after_corruption"))
        inputs = [e for e in events if e.uuid == "new-input"]
        assert len(inputs) == 1
        assert inputs[0].meta["previous_event_id"] == recovery.uuid
        assert events.index(recovery) < events.index(inputs[0])
        assert fragment in path.read_bytes()
    finally:
        engine.stop()
        manager.close()


@pytest.mark.parametrize("fault", ("fsync", "lost_ack", "binding", "other_owner"))
def test_recover_original_receipt_without_replaying_failed_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    model = Mock(context_window=128_000)
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    manager.create("default", runtime.default_model, session_id="room")
    path = runtime.settings.sessions_dir / "room.jsonl"
    initial = path.stat()
    original_sync = os.fsync
    sync_failures = []

    def fail_journal_sync(fd: int) -> None:
        info = os.fstat(fd)
        if fault == "fsync" and os.path.samestat(initial, info) and info.st_size > initial.st_size:
            sync_failures.append(info.st_size)
            raise OSError("journal synchronization failed")
        original_sync(fd)

    service = SessionRequestService(runtime)
    terminal = threading.Event()
    service.add_terminal_listener(lambda *_: terminal.set())
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    body = {
        "thread_id": "room",
        "run_id": "original",
        "messages": [{"id": "input-a", "role": "user", "content": "one input"}],
        "tools": [],
        "context": [],
        "state": {},
        "forwarded_props": {},
    }
    lookup = "/v1/sessions/room/inputs/input-a"
    engine.start()
    try:
        with monkeypatch.context() as failing, TestClient(app) as http:
            if fault == "fsync":
                failing.setattr(os, "fsync", fail_journal_sync)
            elif fault == "lost_ack":
                append = manager.append_received_input

                def lose_ack(session_id: str, event: Event, *, require_new: bool) -> Event:
                    append(session_id, event, require_new=require_new)
                    raise SessionPersistError("lost acknowledgement after commit")

                failing.setattr(manager, "append_received_input", lose_ack)
            elif fault == "binding":
                from agent_bridge.session_bridge import SessionBridge

                def fail_binding(*args: object, **kwargs: object) -> None:
                    raise SessionPersistError("failed to bind after receiving input")

                failing.setattr(SessionBridge, "bind_persistent", fail_binding)
            else:
                append = manager.append_received_input

                def race_other_owner(session_id: str, event: Event, *, require_new: bool) -> Event:
                    # A separate owner won after our last admission read, using both original IDs.
                    other = SessionManager(JsonlSessionStore(runtime.settings.sessions_dir))
                    try:
                        other.append_received_input(
                            session_id,
                            replace(
                                event, meta={**event.meta, "owner_runtime_instance_id": "other"}
                            ),
                        )
                    finally:
                        other.close()
                    return append(session_id, event, require_new=require_new)

                failing.setattr(manager, "append_received_input", race_other_owner)

            response = http.post("/ag-ui/input", json=body)
            assert response.status_code == (503 if fault == "fsync" else 200), response.text
            assert terminal.wait(5)
            assert http.get(lookup).status_code == response.status_code
            assert http.post("/ag-ui/input", json=body).status_code == response.status_code
            if fault == "fsync":
                assert len(sync_failures) >= 3  # Writer, confirmation and later GET all failed.
            snapshot = engine.get_run_snapshot("original")
            assert snapshot and snapshot.outcome is (
                RunOutcome.SKIPPED if fault == "other_owner" else RunOutcome.FAILED
            )
            assert len(engine.list_run_snapshots()) == 1
    finally:
        engine.stop()
        manager.close()

    runtime, reopened, restarted = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=SessionRequestService(runtime)))
    restarted.start()
    try:
        with TestClient(app) as http:
            receipt = http.get(lookup)
            assert receipt.status_code == 200, receipt.text
            assert receipt.json()["ownerRunId"] == "original"
            assert (
                http.post("/ag-ui/input", json={**body, "run_id": "retry"}).json() == receipt.json()
            )
            assert restarted.list_run_snapshots() == []
        events = JsonlSessionStore(runtime.settings.sessions_dir).load("room").events
        assert [e.uuid for e in events if e.type == "user_input_received"] == ["input-a"]
        assert not any(e.type == "input_applied" for e in events)
        terminals = [e for e in events if e.type == "run_terminal"]
        if fault in {"fsync", "other_owner"}:
            # Neither an uncertain write nor another owner's receipt authorizes a terminal.
            assert not terminals
        else:
            assert len(terminals) == 1
            assert terminals[0].payload["status"] == "failed"
            assert terminals[0].payload["reason_code"] == snapshot.reason_code
        model.stream.assert_not_called()
    finally:
        restarted.stop()
        reopened.close()


def test_platform_source_replay_checks_the_original_input_fingerprint(tmp_path: Path) -> None:
    model = Mock()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    manager.create("default", runtime.default_model, session_id="room")
    service = SessionRequestService(runtime)
    source = {"platform_message_keys": ["QQ/private:room:one"]}
    original = UserInput("original", "hello", source=source, surface=DESKTOP_CHAT_SURFACE)
    manager.append_received_input("room", received_user_input(original, "owner"))
    boot = PersistentBootstrap(
        thread_id="room",
        new_user_input="hello",
        default_persona="default",
        default_model=runtime.default_model,
    )
    try:
        receipt = service.receive_human(
            boot=boot, run_id="candidate", user_event_id="alias", source=source
        )
        assert (receipt.message_id, receipt.run_id) == ("original", "owner")
        with pytest.raises(ValueError, match="user_input_id_conflict"):
            service.receive_human(
                boot=replace(boot, new_user_input="different"),
                run_id="candidate",
                user_event_id="alias",
                source=source,
            )
        assert not engine.list_run_snapshots()
        model.stream.assert_not_called()
    finally:
        manager.close()


def test_bound_failure_keeps_original_reason_when_terminal_write_also_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.sessions.errors import SessionWriterConflictError

    class FailedExecution(RuntimeError):
        reason_code = "execution_failed_after_binding"

    original = FailedExecution("failed before the model call")

    def fail_execution(*args: object, **kwargs: object) -> Iterator[ConversationEvent]:
        raise original

    def fail_terminal(*args: object, **kwargs: object) -> bool:
        raise SessionWriterConflictError("resident writer is stale")

    monkeypatch.setattr(Conversation, "stream", fail_execution)
    monkeypatch.setattr(Conversation, "append_run_terminal_event", fail_terminal)
    runtime, manager, engine = make_runtime(
        tmp_path, lambda _: cast(LanguageModel, Mock(context_window=128_000))
    )
    service = SessionRequestService(runtime)
    done = threading.Event()
    service.add_terminal_listener(lambda *_: done.set())
    engine.start()
    try:
        boot = PersistentBootstrap(
            thread_id="room",
            new_user_input="hello",
            default_persona="default",
            default_model=runtime.default_model,
        )
        receipt = service.receive_human(
            boot=boot, run_id="bound", user_event_id="input", allow_create=True
        )
        assert done.wait(5)
        assert receipt == service.lookup_human_input("room", "input")
        snapshot = engine.get_run_snapshot("bound")
        assert snapshot and snapshot.outcome is RunOutcome.FAILED
        assert snapshot.reason_code == original.reason_code
        assert any("SessionWriterConflictError" in note for note in original.__notes__)
    finally:
        engine.stop()
        manager.close()


@pytest.mark.parametrize("changed_after_failure", [False, True])
def test_next_execution_retires_only_its_own_unconfirmed_resident_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_after_failure: bool
) -> None:
    calls: list[ModelRequest] = []

    class Model:
        context_window = 128_000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            calls.append(request)
            yield LLMTextDelta(text="reply")
            yield LLMTurnDone(stop_reason="end_turn")

    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, Model()))
    session = manager.create("default", runtime.default_model, session_id="room")
    manager.start_conversation(session)
    resident = manager.resident_states()["room"]
    path = runtime.settings.sessions_dir / "room.jsonl"
    before = path.stat()
    original_sync = os.fsync

    def fail_sync(fd: int) -> None:
        info = os.fstat(fd)
        if os.path.samestat(before, info) and info.st_size > before.st_size:
            raise OSError("could not sync receipt on the resident writer")
        original_sync(fd)

    done = threading.Event()
    service = SessionRequestService(runtime)
    service.add_terminal_listener(lambda *_: done.set())
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))

    def body(uid: str) -> dict[str, Any]:
        return {
            "thread_id": "room",
            "run_id": f"run-{uid}",
            "messages": [{"id": uid, "role": "user", "content": uid}],
            "tools": [],
            "context": [],
            "state": {},
            "forwarded_props": {},
        }

    engine.start()
    try:
        with TestClient(app) as http:
            with monkeypatch.context() as failing:
                failing.setattr(os, "fsync", fail_sync)
                assert http.post("/ag-ui/input", json=body("uncertain")).status_code == 503
                assert done.wait(5)
            assert http.get("/v1/sessions/room/inputs/uncertain").status_code == 200
            assert manager.resident_states()["room"] is resident
            if changed_after_failure:
                JsonlSessionStore(path.parent).append_event(
                    "room",
                    Event("user_message", "external", datetime.now(UTC), {"content": "other"}),
                )
            done.clear()
            response = http.post("/ag-ui/input", json=body("new"))
            assert response.status_code == (503 if changed_after_failure else 200), response.text
            assert done.wait(5)
            assert bool(calls) is not changed_after_failure
            if calls:
                assert len(calls) == 1
                users = [
                    item.get("content") for item in calls[0].messages if item.get("role") == "user"
                ]
                assert "new" in users and "uncertain" not in users
    finally:
        engine.stop()
        manager.close()


@pytest.mark.parametrize("phase", ["prewarmed", "active-sampling", "cold-loading"])
def test_immediate_qq_reply_sees_persisted_share(
    tmp_path: Path, phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[ModelRequest] = []
    entered, done, sent, stop = (threading.Event() for _ in range(4))

    class Model:
        context_window = 128000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            requests.append(request)
            if phase == "active-sampling" and len(requests) == 1:
                entered.set()
                deadline = monotonic() + 10
                while not stop.wait(0.01):
                    assert monotonic() < deadline
                    assert request.control.cancel_check is not None
                    request.control.cancel_check()
            yield LLMTextDelta(text="收到。")
            yield LLMTurnDone(stop_reason="end_turn")

    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, Model()))
    for sid in ("source", "target"):
        manager.create("default", runtime.default_model, session_id=sid)
    im = Mock()
    runtime = replace(runtime, im_runtime=im)
    inbox = SessionRequestService(runtime)
    inbox.add_terminal_listener(lambda *_: done.set())
    delivery = SessionDeliveryService(runtime)
    if phase == "cold-loading":
        original_open = manager.open_for_execution

        def slow_loading(sid: str, *, cancel_check: Callable[[], None] | None = None) -> Any:
            entered.set()
            deadline = monotonic() + 12
            while not sent.is_set() and not stop.wait(0.01):
                assert monotonic() < deadline
                if cancel_check is not None:
                    cancel_check()
            return original_open(sid, cancel_check=cancel_check)

        monkeypatch.setattr(manager, "open_for_execution", slow_loading)
    im.presence_snapshots.return_value = [
        SimpleNamespace(
            destination_id="qq-owner",
            session_id="target",
            binding_id="original",
            session_created_at=manager.reader.identity("target").created_at,
            im_type="qq",
            chat_scope="c2c",
            chat_id="owner",
            provider_bind_id="owner",
            online=True,
            last_interaction_at=None,
        )
    ]

    def user(mid: str, body: str) -> InputReceipt:
        return inbox.receive_human(
            boot=PersistentBootstrap("target", body, "default", runtime.default_model),
            run_id=f"run-{mid}",
            user_event_id=mid,
            surface=IM_QQ_SURFACE,
            interaction_destination_id="qq-owner",
            source={"kind": "im"},
        )

    def qq(
        destination: str, content: str, *, prepared_event_uuid: str, **_: Any
    ) -> OutboundSendResult:
        assert destination == "qq-owner" and content == "海报上的手写字很漂亮。"
        restored = JsonlSessionStore(runtime.settings.sessions_dir).load("target")
        fact = next(e for e in restored.events if e.uuid == prepared_event_uuid)
        assert (
            fact.payload["content"] == content
            and fact.meta["message_source"]["kind"] == "agent_initiated"
        )
        assert not done.is_set() and len(requests) == int(phase == "active-sampling")
        receipt = user("reply", "我也这么觉得。")
        assert receipt.run_id == ("run-reply" if phase == "prewarmed" else "run-original")
        sent.set()
        return OutboundSendResult("delivered", "ack")

    im.send_proactive.side_effect = qq
    engine.start()
    delivery.start()
    try:
        if phase != "prewarmed":
            user("original", "昨天聊的是电影。")
            assert entered.wait(5)
        else:
            manager.prepare_execution("target")
            deadline = monotonic() + 5
            while manager.preparation_status("target") == "preparing":
                assert monotonic() < deadline
                stop.wait(0.005)
            assert manager.preparation_status("target") == "ready"
        row = delivery.submit(
            {
                "__agent_friend_current_session_id": "source",
                "__agent_friend_run_id": "wake",
                "__agent_friend_tool_call_id": "share",
                "target_session_id": "target",
                "content": "海报上的手写字很漂亮。",
                "notify_im": True,
                "destination_id": "qq-owner",
            }
        )
        assert sent.wait(5), delivery.store.get(row["delivery_id"])
        assert done.wait(5)
        assert len(requests) == (2 if phase == "active-sampling" else 1)
        roles = [(m.get("role"), m.get("content")) for m in requests[-1].messages]
        idx = roles.index(("assistant", "海报上的手写字很漂亮。"))
        assert roles[idx - 1][0] == "system" and "主动发来" in str(roles[idx - 1][1])
        assert idx < roles.index(("user", "我也这么觉得。"))
        saved = manager.open("target")
        mids = [e.uuid for e in saved.active_events]
        assert mids.index(f"delivery-{row['delivery_id']}") < mids.index("reply")
        page = manager.query_page("target", turn_limit=1)
        pages = list(page.active_events)
        while page.history_cursor:
            page = manager.query_page(
                "target", turn_limit=1, before=page.history_cursor, history_epoch=page.history_epoch
            )
            pages[:0] = list(page.active_events)
        public = [e.uuid for e in pages if e.uuid in {"reply", f"delivery-{row['delivery_id']}"}]
        assert public == [f"delivery-{row['delivery_id']}", "reply"]
        assert im.send_proactive.call_count == 1
    finally:
        stop.set()
        delivery.stop()
        engine.stop()
        manager.close()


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

    from agent_bridge.attachment_reconciliation import reconcile_attachments

    removed_before_receipt: list[int] = []
    append = manager.append_received_input

    def complete(sid: str, event: Event, **kwargs: Any) -> Event:
        if event.uuid == "first":
            # A user can release the upload once ingress has consumed its
            # lease, before the execution writer flushes the first receipt.
            assets.release_draft(draft)
            os.utime(assets.metadata_dir / f"{ref.asset_id}.json", (1, 1))
            swept = reconcile_attachments(runtime, threading.Event())
            assert swept is not None
            removed_before_receipt.append(swept["removed_assets"])
        return append(sid, event, **kwargs)

    monkeypatch.setattr(manager, "append_received_input", complete)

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
        assert removed_before_receipt == [0]
        assert assets.verify(ref.asset_id).is_file()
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

        def fail_append(sid: str, event: Event, *, require_new: bool = False) -> Event:
            if event.uuid == "ack-lost":
                original(sid, event, require_new=require_new)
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


def test_plain_text_enqueue_does_not_acquire_attachment_collection_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Local:
        context_window = 128_000

        def stream(self, _: ModelRequest) -> Iterator[LLMStreamEvent]:
            yield LLMTextDelta(text="ok")
            yield LLMTurnDone(stop_reason="end_turn")

    def forbidden(*args: object) -> None:
        pytest.fail("plain text should not wait for a collector holding the attachment lock")

    assets = AttachmentStore(tmp_path / "assets")
    monkeypatch.setattr(AttachmentStore, "reference_guard", property(forbidden))
    runtime, manager, engine = make_runtime(
        tmp_path, lambda _: cast(LanguageModel, Local()), assets
    )
    service = SessionRequestService(runtime)
    app = FastAPI()
    register_routes(app, replace(runtime, session_request_service=service))
    engine.start()
    try:
        with TestClient(app) as http:
            response = http.post(
                "/ag-ui/run?enqueue=true",
                json={
                    "thread_id": "room",
                    "run_id": "queued",
                    "messages": [{"id": "u", "role": "user", "content": "hello"}],
                    "tools": [],
                    "context": [],
                    "state": {},
                    "forwarded_props": {},
                },
            )
            assert response.status_code == 202, response.text
    finally:
        engine.stop()
        manager.close()
