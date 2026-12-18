"""007 起 agent_bridge 新增 ``POST /v1/sessions`` + ``POST /v1/sessions/{id}/channel``
两个端点的集成测试。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Generator, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event as ThreadEvent
from typing import TYPE_CHECKING, Any, ClassVar
from unittest.mock import Mock
from uuid import uuid4

import pytest
from agent.conversation_engine.context import ContextBuilder
from agent.scheduled_tasks import ScheduledTaskService, ScheduledTaskStatus, ScheduledTaskStore
from agent.scheduling import OnceSchedule
from agent.sessions.changes import SessionChangeBroker, SessionRevisionStore
from agent.sessions.query import CancelCheck
from agent.sessions.reading import SessionState
from agent.sessions.store import NotifyingSessionStore
from agent_bridge.app import create_app_with_runtime
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.settings import BridgeSettings
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from agent import (
    AttachmentStore,
    Conversation,
    Event,
    EventType,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    SessionManager,
    SessionMetadataStore,
    SessionNotFoundError,
    SessionSummary,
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

if TYPE_CHECKING:
    from voice_bridge.assembly import VoiceBridgeRuntime


class _RouteLLM:
    seen_messages: ClassVar[list[list[dict[str, Any]]]] = []
    seen_tools: ClassVar[list[list[dict[str, Any]] | None]] = []
    context_window = 128000

    def generate(self, request: ModelRequest) -> ModelResponse:  # pragma: no cover
        return ModelResponse(text="")

    def stream(
        self,
        request: ModelRequest,
    ) -> Iterator[LLMStreamEvent]:
        self.seen_messages.append(request.messages)
        self.seen_tools.append(request.tools)
        yield LLMTextDelta(text="new answer")
        yield LLMTurnDone(stop_reason="end_turn")


@pytest.fixture
def runtime(tmp_path: Path) -> BridgeRuntime:
    """构造一个全新 BridgeRuntime，sessions 落到 tmp_path 隔离。"""
    _RouteLLM.seen_messages = []
    _RouteLLM.seen_tools = []
    settings = BridgeSettings(
        sessions_dir=tmp_path / "sessions",
        attachments_dir=tmp_path / "attachments",
    )
    # Match production assembly, including the notification decorator.
    persistent_store = NotifyingSessionStore(
        JsonlSessionStore(settings.sessions_dir),
        SessionChangeBroker(SessionRevisionStore(settings.sessions_dir / "revisions.json")),
    )
    catalog = PersonaCatalog()
    tool_registry = make_default_registry()

    def _llm_factory(model: ModelRuntimeConfig) -> LanguageModel:
        return _RouteLLM()

    def _prompt_factory(persona_id: str) -> MarkdownPromptBuilder:
        return MarkdownPromptBuilder(persona_id=persona_id)

    persistent_session_manager = SessionManager(
        store=persistent_store,
        llm_client_factory=_llm_factory,
        prompt_builder_factory=_prompt_factory,
        context_manager_factory=NaiveContextManager,
        tool_registry=tool_registry,
        metadata_store=SessionMetadataStore(settings.sessions_dir / "metadata.json"),
    )

    return BridgeRuntime(
        settings=settings,
        persistent_store=persistent_store,
        transient_store=persistent_store,  # 测试用同一个就行
        persistent_session_manager=persistent_session_manager,
        catalog=catalog,
        tool_registry=tool_registry,
        prompt_builder_factory=_prompt_factory,
        default_persona=catalog.find_by_name("default").name,
        default_model="deepseek/deepseek-chat",
        attachment_store=AttachmentStore(settings.attachments_dir),
    )


@pytest.fixture
def client(runtime: BridgeRuntime) -> TestClient:
    app = create_app_with_runtime(runtime)
    return TestClient(app)


@pytest.fixture
async def voice_pair(
    runtime: BridgeRuntime,
) -> AsyncIterator[tuple[AsyncClient, AsyncClient, VoiceBridgeRuntime]]:
    from voice_bridge.app import create_app_with_runtime as create_voice_app
    from voice_bridge.assembly import build_runtime
    from voice_bridge.clients import AgentBridgeClient
    from voice_bridge.settings import VoiceBridgeSettings

    # Connect the two real HTTP apps in memory. Deferred start keeps the call local.
    agent_url = "http://agent.test"
    async with AsyncClient(
        transport=ASGITransport(app=create_app_with_runtime(runtime)), base_url=agent_url
    ) as agent_http:
        voice = build_runtime(
            VoiceBridgeSettings(
                public_url="https://voice.test",
                volc_access_key="test",
                volc_secret_key="test",
                volc_rtc_app_id="test",
                volc_rtc_app_key="test",
                volc_speech_app_id="test",
                volc_speech_access_token="test",
            )
        )
        voice = replace(voice, agent_bridge=AgentBridgeClient(agent_url, http_client=agent_http))
        async with AsyncClient(
            transport=ASGITransport(app=create_voice_app(voice)), base_url="http://voice.test"
        ) as voice_http:
            yield agent_http, voice_http, voice


async def test_voice_old_call_cannot_switch_delete_or_answer_after_handoff(
    runtime: BridgeRuntime,
    voice_pair: tuple[AsyncClient, AsyncClient, VoiceBridgeRuntime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_http, voice_http, voice = voice_pair
    endpoint = "/voice/calls/targeted"
    first = (await voice_http.post(endpoint, json={"defer_start": True})).json()
    sid = first["session_id"]
    created_at = first["session_created_at"]
    composer = (await agent_http.get(f"/v1/sessions/{sid}/composer")).json()
    assert composer["created_at"] == created_at
    old_id = first["call_id"]
    check_started, release = asyncio.Event(), asyncio.Event()

    async def wait_for_successor(session_id: str) -> bool:
        assert session_id == sid
        check_started.set()
        await release.wait()
        return False

    monkeypatch.setattr(voice.agent_bridge, "has_dialog", wait_for_successor)
    old_stop = asyncio.create_task(voice_http.post(f"/voice/calls/{old_id}/stop"))
    try:
        await asyncio.wait_for(check_started.wait(), timeout=5)
        target = {"session_id": sid, "expected_session_created_at": created_at, "defer_start": True}
        second = await voice_http.post(endpoint, json=target)
        assert second.is_success, second.text
        second_id = second.json()["call_id"]
    finally:
        release.set()
        stopped = await old_stop
    assert stopped.is_success
    manager = runtime.persistent_session_manager
    assert manager.open(sid).current_channel == "voice"
    assert not manager.deletions.journal.pending("empty_voice", sid)
    assert (
        await agent_http.post(f"/v1/sessions/{sid}/channel", json={"channel": "text"})
    ).status_code == 409
    headers = {
        "X-Agent-Friend-Session-Id": sid,
        "X-Agent-Friend-Session-Created-At": created_at,
        "X-Agent-Friend-Voice-Call-Id": old_id,
        "X-Agent-Friend-Voice-Trace-Id": old_id,
        "X-Agent-Friend-Voice-Round-Seq": "1",
    }
    body = {"messages": [{"role": "user", "content": "voice"}], "stream": True}
    url = "/v1/voice/chat/completions"
    stale = await agent_http.post(url, json=body, headers=headers)
    assert stale.status_code == 409
    assert not _RouteLLM.seen_messages
    headers["X-Agent-Friend-Voice-Call-Id"] = second_id
    current = await agent_http.post(url, json=body, headers=headers)
    assert current.status_code == 200 and "new answer" in current.text
    assert len(_RouteLLM.seen_messages) == 1
    assert (await voice_http.post(f"/voice/calls/{second_id}/stop")).is_success
    assert manager.open(sid).current_channel == "text"


async def test_voice_recreated_session_is_not_the_original_target(
    runtime: BridgeRuntime, voice_pair: tuple[AsyncClient, AsyncClient, VoiceBridgeRuntime]
) -> None:
    agent_http, voice_http, _ = voice_pair
    endpoint = "/voice/calls/targeted"
    old = (await voice_http.post(endpoint, json={"defer_start": True})).json()
    sid = old["session_id"]
    assert (await agent_http.delete(f"/v1/sessions/{sid}")).is_success
    assert (
        await agent_http.post("/v1/sessions", json={"creation_id": sid, "channel": "voice"})
    ).is_success
    assert (await voice_http.post(f"/voice/calls/{old['call_id']}/stop")).is_success
    assert runtime.persistent_session_manager.open(sid).current_channel == "voice"
    target = dict(
        session_id=sid, expected_session_created_at=old["session_created_at"], defer_start=True
    )
    assert (await voice_http.post(endpoint, json=target)).status_code == 502
    assert runtime.persistent_session_manager.open(sid).current_channel == "voice"


@pytest.mark.parametrize("endpoint", ["/voice/calls", "/voice/calls/targeted"])
@pytest.mark.parametrize(
    "history", ["empty", "receipt", "old-message", "assistant", "inactive-receipt", "late-receipt"]
)
async def test_voice_hangup_checks_saved_dialog(
    runtime: BridgeRuntime,
    history: str,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    voice_pair: tuple[AsyncClient, AsyncClient, VoiceBridgeRuntime],
) -> None:
    from agent.session_requests.user_input import UserInput
    from agent.sessions.steering import received_user_input

    agent_http, voice_http, voice = voice_pair
    start = await voice_http.post(endpoint, json={"defer_start": True})
    assert start.status_code == 200, start.text
    call = start.json()
    sid = call["session_id"]
    if history in {"receipt", "inactive-receipt"}:
        runtime.persistent_session_manager.append_received_input(
            sid, received_user_input(UserInput("message", "Hello"), "run")
        )
    elif history in {"old-message", "assistant"}:
        runtime.persistent_store.append_event(
            sid,
            Event(
                type="user_message" if history == "old-message" else "assistant_message",
                uuid="message",
                ts=datetime.now(UTC),
                payload={"content": "Hello"},
            ),
        )
    if history == "inactive-receipt":
        runtime.persistent_store.append_event(
            sid,
            Event(
                type="turn_rewrite",
                uuid="rewrite",
                ts=datetime.now(UTC),
                payload={"inactive_event_uuids": ["message"]},
            ),
        )
        with runtime.persistent_session_manager.reader.snapshot(sid) as read:
            assert read.event("message") is None

    status_url = f"/v1/sessions/{sid}/dialog-status"
    status = await agent_http.get(status_url)
    assert status.status_code == 200
    assert status.json() == {"has_dialog": history not in {"empty", "late-receipt"}}
    if history == "late-receipt":
        has_dialog = voice.agent_bridge.has_dialog

        async def receive_before_cleanup(session_id: str) -> bool:
            assert not await has_dialog(session_id)
            runtime.persistent_session_manager.append_received_input(
                sid, received_user_input(UserInput("late", "Keep this input"), "later")
            )
            return False

        monkeypatch.setattr(voice.agent_bridge, "has_dialog", receive_before_cleanup)
    stop = await voice_http.post(f"/voice/calls/{call['call_id']}/stop")
    assert stop.status_code == 200 and stop.json()["state"] == "stopped"
    after = await agent_http.get(status_url)
    assert after.status_code == (404 if history == "empty" else 200)
    if history == "late-receipt":
        assert after.json() == {"has_dialog": True}


# ===== POST /v1/sessions =====


def test_navigation_list_omits_execution_configuration(client: TestClient) -> None:
    sid = client.post("/v1/sessions", json={}).json()["session_id"]
    nav = next(
        row for row in client.get("/v1/sessions?navigation=true").json() if row["session_id"] == sid
    )
    full = next(row for row in client.get("/v1/sessions").json() if row["session_id"] == sid)
    assert "model" not in nav and "reasoningPreset" not in nav
    assert full["model"] and nav["updated_at"] == full["updated_at"]


def test_diagnostic_stream_matches_json_scope_and_filters_private_state(
    client: TestClient, runtime: BridgeRuntime
) -> None:
    import json

    sid = client.post("/v1/sessions", json={}).json()["session_id"]
    for index in range(3):
        runtime.persistent_store.append_event(
            sid,
            Event(
                type="user_message",
                uuid=f"u{index}",
                ts=datetime.now(UTC),
                payload={"content": str(index)},
            ),
        )
    runtime.persistent_store.append_event(
        sid,
        Event(
            type="provider_reasoning_state",
            uuid="private",
            ts=datetime.now(UTC),
            payload={"data": "private-provider-state"},
        ),
    )
    response = client.get(f"/v1/sessions/{sid}/diagnostics/stream?turn_limit=1")
    assert response.status_code == 200
    assert "private-provider-state" not in response.text
    records = [json.loads(line) for line in response.text.splitlines()]
    expected = client.get(f"/v1/sessions/{sid}/diagnostics?turn_limit=1").json()
    assert [record["event"] for record in records if record["kind"] == "event"] == expected[
        "events"
    ]
    assert records[-1]["session_id"] == sid
    assert records[-1]["coverage"]["includedTurns"] == 1
    full = client.get(f"/v1/sessions/{sid}/diagnostics/stream?all_turns=true")
    assert json.loads(full.text.splitlines()[-1])["coverage"]["includedTurns"] == 3


@pytest.mark.parametrize("delete", [False, True])
def test_target_lifecycle_stops_tasks_without_resuming_on_unarchive(
    runtime: BridgeRuntime, tmp_path: Path, delete: bool
) -> None:
    store = ScheduledTaskStore(tmp_path / "scheduled.db")
    service = ScheduledTaskService(store)
    runtime = replace(runtime, scheduled_task_store=store, scheduled_task_service=service)
    client = TestClient(create_app_with_runtime(runtime))
    target = client.post("/v1/sessions", json={}).json()["session_id"]
    task = service.create(
        name="target-bound",
        instruction="hello",
        target_session_id=target,
        schedule=OnceSchedule((datetime.now(UTC) + timedelta(days=1)).replace(tzinfo=None), "UTC"),
        persona_name="default",
        model_id="fake/model",
    )
    response = (
        client.delete(f"/v1/sessions/{target}")
        if delete
        else client.patch(f"/v1/sessions/{target}", json={"archived": True})
    )
    assert response.status_code == 200
    stopped = service.get(task.id)
    assert stopped.status is ScheduledTaskStatus.PAUSED
    assert stopped.pause_reason == (
        "target_session_missing" if delete else "target_session_archived"
    )
    assert stopped.next_fire_at_utc is None
    if not delete:
        assert client.patch(f"/v1/sessions/{target}", json={"archived": False}).status_code == 200
        assert service.get(task.id).status is ScheduledTaskStatus.PAUSED


class TestCreateSessionEndpoint:
    def test_default_creates_text_channel(self, client: TestClient) -> None:
        resp = client.post("/v1/sessions", json={})
        assert resp.status_code == 200
        data = resp.json()
        assert data["session_id"]
        assert data["channel"] == "text"
        assert data["persona"]
        assert data["model"]

    def test_voice_channel_persists_to_session_meta(
        self, client: TestClient, runtime: BridgeRuntime
    ) -> None:
        resp = client.post("/v1/sessions", json={"channel": "voice"})
        assert resp.status_code == 200
        sid = resp.json()["session_id"]

        # 直接通过 store 重新读 session，确认 initial_channel 落盘
        loaded = runtime.persistent_session_manager.open(sid)
        assert loaded.current_channel == "voice"
        assert loaded.events[0].payload.get("initial_channel") == "voice"

    def test_persona_argument(self, client: TestClient) -> None:
        resp = client.post("/v1/sessions", json={"persona": "default"})
        assert resp.status_code == 200
        assert resp.json()["persona"]

    def test_unknown_persona_returns_400(self, client: TestClient) -> None:
        resp = client.post("/v1/sessions", json={"persona": "totally_made_up"})
        assert resp.status_code == 400


# ===== GET /v1/sessions/{id} =====


class TestGetSessionEndpoint:
    @pytest.mark.parametrize("view", ["full", "active"])
    @pytest.mark.parametrize("changed_during_read", [False, True])
    def test_detail_reuses_loaded_session_and_rechecks_revision(
        self,
        client: TestClient,
        runtime: BridgeRuntime,
        monkeypatch: pytest.MonkeyPatch,
        view: str,
        changed_during_read: bool,
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        metadata = SessionMetadataStore(runtime.settings.sessions_dir / "metadata.json")
        metadata.compare_and_set_approval_mode(sid, expected_version=0, mode="session_auto")
        manager = runtime.persistent_session_manager
        original_read = manager.query if view == "active" else manager.open
        reads = 0
        revision = 0

        def read(session_id: str, *, cancel_check: CancelCheck = None) -> object:
            nonlocal reads, revision
            reads += 1
            snapshot = original_read(session_id, cancel_check=cancel_check)
            if changed_during_read and reads == 1:
                runtime.persistent_store.append_event(
                    session_id,
                    Event(
                        type="user_message",
                        uuid="concurrent-message",
                        ts=datetime.now(UTC),
                        payload={"content": "synthetic concurrent append"},
                    ),
                )
                revision += 1
            return snapshot

        monkeypatch.setattr(manager, "query" if view == "active" else "open", read)
        monkeypatch.setattr(
            runtime.persistent_session_manager, "current_revision", lambda _id: revision
        )

        response = client.get(f"/v1/sessions/{sid}?view={view}")

        assert response.status_code == 200
        assert reads == (2 if changed_during_read else 1)
        detail = response.json()
        assert detail["revision"] == revision
        assert detail["approval_mode"] == "session_auto"
        assert detail["approval_mode_version"] == 1
        assert any(ev["uuid"] == "concurrent-message" for ev in detail["active_events"]) == (
            changed_during_read
        )
        assert ("events" in detail) == (view == "full")

    def test_full_view_remains_backward_compatible(self, client: TestClient) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]

        resp = client.get(f"/v1/sessions/{sid}", headers={"accept-encoding": "identity"})

        assert resp.status_code == 200
        detail = resp.json()
        assert detail["session_id"] == sid
        assert detail["events"]
        assert detail["active_events"] == detail["events"]

    def test_active_view_omits_raw_events(self, client: TestClient) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]

        resp = client.get(
            f"/v1/sessions/{sid}?view=active",
            headers={"accept-encoding": "identity"},
        )

        assert resp.status_code == 200
        detail = resp.json()
        assert detail["session_id"] == sid
        assert detail["active_events"]
        assert "events" not in detail

    def test_provider_reasoning_state_is_redacted_from_rest(
        self, client: TestClient, runtime: BridgeRuntime
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        runtime.persistent_store.append_event(
            sid,
            Event(
                type="provider_reasoning_state",
                uuid="reasoning-state",
                ts=datetime.now(UTC),
                payload={
                    "provider": "deepseek",
                    "model": "deepseek/deepseek-flash",
                    "format": "text",
                    "replayScope": "conversation",
                    "data": "private-reasoning-continuation",
                },
            ),
        )

        response = client.get(f"/v1/sessions/{sid}")

        assert response.status_code == 200
        assert "private-reasoning-continuation" not in response.text
        reasoning_event = next(
            event
            for event in response.json()["events"]
            if event["type"] == "provider_reasoning_state"
        )
        assert reasoning_event["payload"] == {
            "provider": "deepseek",
            "model": "deepseek/deepseek-flash",
            "format": "text",
            "replayScope": "conversation",
            "dataCharCount": len("private-reasoning-continuation"),
            "redacted": True,
        }

    def test_unknown_view_returns_422(self, client: TestClient) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]

        resp = client.get(f"/v1/sessions/{sid}?view=unknown")

        assert resp.status_code == 422

    def test_large_json_response_supports_gzip(
        self,
        client: TestClient,
        runtime: BridgeRuntime,
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        runtime.persistent_store.append_event(
            sid,
            Event(
                type="assistant_message",
                uuid="large-assistant-message",
                ts=datetime.now(UTC),
                payload={"content": "可压缩的长会话内容" * 1000, "partial": False},
            ),
        )

        compressed = client.get(
            f"/v1/sessions/{sid}?view=active",
            headers={"accept-encoding": "gzip"},
        )
        identity = client.get(
            f"/v1/sessions/{sid}?view=active",
            headers={"accept-encoding": "identity"},
        )

        assert compressed.status_code == 200
        assert compressed.headers["content-encoding"] == "gzip"
        assert "Accept-Encoding" in compressed.headers["vary"]
        assert "content-encoding" not in identity.headers
        assert compressed.json() == identity.json()


# ===== DELETE /v1/sessions/{id} =====


class TestDeleteSessionEndpoint:
    def test_voice_cleanup_retry_is_scoped_to_its_condition_and_creation(
        self, client: TestClient, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = str(uuid4())
        create = {"channel": "voice", "creation_id": sid}
        original = client.post("/v1/sessions", json=create).json()["creation_identity"]
        url = f"/v1/sessions/{sid}/cleanup-empty-voice"
        args = {"creation_identity": original, "operation_id": str(uuid4())}
        # The first attempt fails before unlink, leaving an operation that can be retried.
        with monkeypatch.context() as failed:
            failed.setattr(runtime.persistent_store, "delete", Mock(side_effect=OSError("busy")))
            assert client.post(url, json=args).is_error
        assert (
            client.delete(
                f"/v1/sessions/{sid}", params={"operation_id": args["operation_id"]}
            ).status_code
            == 409
        )
        runtime.persistent_store.append_event(
            sid, Event("user_message", "m", datetime.now(UTC), {"content": "new"})
        )
        assert client.post(url, json=args).status_code == 409
        assert runtime.persistent_session_manager.exists(sid)
        # Manual deletion is still unconditional; reusing the old cleanup token cannot remove
        # a new session even if a client chooses a fresh operation ID.
        assert client.delete(f"/v1/sessions/{sid}").status_code == 200
        replacement = client.post("/v1/sessions", json=create).json()["creation_identity"]
        assert replacement != original
        args["operation_id"] = str(uuid4())
        assert client.post(url, json=args).status_code == 409
        assert runtime.persistent_session_manager.exists(sid)
        args["creation_identity"] = replacement
        assert client.post(url, json=args).json()["deleted"] is True
        assert client.post(url, json=args).json()["deleted"] is True

    def test_voice_cleanup_preserves_queued_run(self, runtime: BridgeRuntime) -> None:
        from agent.runtime import RunHandle, RunOutcome, RunRequest, UserEvent
        from agent.runtime.scheduler import RunScheduler

        started, release = ThreadEvent(), ThreadEvent()

        def execute(request: RunRequest, _handle: RunHandle) -> None:
            if request.session_id == "worker":
                started.set()
                assert release.wait(15)

        scheduler = RunScheduler(execute, max_workers=1)
        engine = Mock()
        engine.try_reserve_session_mutation = scheduler.try_reserve_session_mutation
        client = TestClient(create_app_with_runtime(replace(runtime, agent_runtime=engine)))
        session = client.post("/v1/sessions", json={"channel": "voice"}).json()
        sid = session["session_id"]
        scheduler.start()
        try:
            scheduler.submit(RunRequest(event=UserEvent("worker", "")))
            assert started.wait(5)
            queued = scheduler.submit(RunRequest(event=UserEvent(sid, "")))
            response = client.post(
                f"/v1/sessions/{sid}/cleanup-empty-voice",
                json={
                    "operation_id": str(uuid4()),
                    "creation_identity": session["creation_identity"],
                },
            )
            assert response.status_code == 409
            assert runtime.persistent_session_manager.exists(sid)
            release.set()
            assert (
                queued.wait(5)
                and queued.terminal
                and queued.terminal.outcome == RunOutcome.COMPLETED
            )
        finally:
            release.set()
            scheduler.stop()

    def test_restart_finishes_original_cleanup_before_allowing_same_id_creation(
        self, runtime: BridgeRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from agent.message_exposure.store import MessageExposureStore
        from agent.sessions import Session, SessionPersistError

        exposure = MessageExposureStore(tmp_path / "exposure.sqlite")
        runtime = replace(runtime, message_exposure=Mock(store=exposure))
        client = TestClient(create_app_with_runtime(runtime))
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        exposure.record(sid, "m", "v", "full", observed_at=datetime.now(UTC))
        operation_id = str(uuid4())
        path = f"/v1/sessions/{sid}"
        params = {"operation_id": operation_id}
        query = f"/v1/session-deletions/{operation_id}"
        with monkeypatch.context() as failed:
            failed.setattr(
                exposure, "delete_session", Mock(side_effect=OSError("temporarily locked"))
            )
            assert client.delete(path, params=params).status_code == 503
            assert not runtime.persistent_store.exists(sid)
            assert client.get(query).status_code == 202
            pending = client.get(
                "/v1/session-deletions", params={"kind": "single", "selection": sid}
            )
            assert [item["operation_id"] for item in pending.json()["operations"]] == [operation_id]
            assert exposure.get(sid, "m", "v")["extent"] == "full"
            other = JsonlSessionStore(runtime.settings.sessions_dir)
            replacement = Session.new(
                session_id=sid, title="next", persona="default", model="fixture"
            )
            with pytest.raises(SessionPersistError):
                other.create(replacement)

        restarted = replace(
            runtime,
            persistent_store=other,
            persistent_session_manager=SessionManager(
                other,
                metadata_store=SessionMetadataStore(
                    runtime.settings.sessions_dir / "metadata.json"
                ),
            ),
        )
        with TestClient(create_app_with_runtime(restarted)) as fresh:
            assert fresh.get(query).status_code == 200
            assert exposure.get(sid, "m", "v")["extent"] == "unknown"
            other.create(replacement)
            assert fresh.delete(path, params=params).json() == fresh.get(query).json()
            assert other.load(sid).initial_title == "next"
            assert fresh.delete("/v1/sessions/archived", params=params).status_code == 409

    def test_partly_deleted_batch_retries_exact_selection_after_second_unlink_fails(
        self, runtime: BridgeRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from agent.message_exposure.store import MessageExposureStore

        exposure = MessageExposureStore(tmp_path / "display.sqlite")
        runtime = replace(runtime, message_exposure=Mock(store=exposure))
        client = TestClient(create_app_with_runtime(runtime))
        manager = runtime.persistent_session_manager
        selected = [client.post("/v1/sessions", json={}).json()["session_id"] for _ in range(2)]
        for sid in selected:
            manager.archive(sid)
            exposure.record(sid, "m", "v", "full", observed_at=datetime.now(UTC))
        first, second = (item.session_id for item in manager.list(archived=True))
        original = runtime.persistent_store.delete

        def fail_second(sid: str) -> None:
            if sid == second:
                raise OSError("injected unlink failure")
            original(sid)

        params = {"operation_id": str(uuid4())}
        with monkeypatch.context() as failed:
            failed.setattr(runtime.persistent_store, "delete", fail_second)
            assert client.delete("/v1/sessions/archived", params=params).is_error
        assert not manager.exists(first) and manager.exists(second)
        assert exposure.get(first, "m", "v")["extent"] == "unknown"
        assert exposure.get(second, "m", "v")["extent"] == "full"
        late = client.post("/v1/sessions", json={}).json()["session_id"]
        manager.archive(late)
        status = client.get(f"/v1/session-deletions/{params['operation_id']}")
        assert status.status_code == 202
        assert [(row["session_id"], row["phase"]) for row in status.json()["targets"]] == [
            (first, "done"),
            (second, "selected"),
        ]
        response = client.delete("/v1/sessions/archived", params=params)
        assert response.json()["session_ids"] == [first, second]
        assert manager.exists(late)
        assert exposure.get(second, "m", "v")["extent"] == "unknown"

    def test_selection_change_terminates_original_request_without_accepting_a_later_archive(
        self, runtime: BridgeRuntime, client: TestClient
    ) -> None:
        manager = runtime.persistent_session_manager
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        manager.archive(sid)
        params = {"operation_id": str(uuid4())}
        with runtime.turn_coordinator.try_hold(sid):
            assert client.delete("/v1/sessions/archived", params=params).status_code == 409
        manager.unarchive(sid)
        manager.archive(sid)
        result = client.delete("/v1/sessions/archived", params=params)
        assert result.status_code == 409 and result.json()["detail"]["error"] == "deletion_rejected"
        assert client.get(f"/v1/session-deletions/{params['operation_id']}").status_code == 409
        assert client.get("/v1/session-deletions", params={"kind": "archived"}).json() == {
            "operations": []
        }
        assert manager.exists(sid)

    def test_delete_session_removes_file(self, client: TestClient, runtime: BridgeRuntime) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        resp = client.delete(f"/v1/sessions/{sid}")
        assert resp.status_code == 200
        assert resp.json() == {
            "session_id": sid,
            "deleted": True,
            "workspace_cleanup": {"status": "not_managed"},
        }

        with pytest.raises(SessionNotFoundError, match="会话不存在"):
            runtime.persistent_session_manager.open(sid)

    def test_delete_unknown_session_returns_404(self, client: TestClient) -> None:
        resp = client.delete("/v1/sessions/nonexistent-uuid")
        assert resp.status_code == 404

    def test_retained_cleanup_can_be_observed_after_session_deletion_without_replaying(
        self,
        client: TestClient,
        runtime: BridgeRuntime,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent.session_workspaces.coordination import CleanupObservation
        from agent.session_workspaces.manager import WorkspaceManager

        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        manager = runtime.persistent_session_manager
        workspaces = WorkspaceManager(tmp_path / "workspaces")
        manager._workspace_manager = workspaces
        recovery = Mock(spec=["reconcile_cleanup", "grant_for_cleanup"])
        manager._workspace_recovery = recovery
        scope = workspaces.ensure(workspaces.plan(sid))
        retained = scope.path / "retained.txt"
        retained.write_text("preserve this asset", encoding="utf-8")
        removal = Mock(return_value=(CleanupObservation("partial", 1), "fixture_partial"))
        monkeypatch.setattr(workspaces, "_remove_workspace", removal)

        response = client.delete(f"/v1/sessions/{sid}")
        assert response.status_code == 200
        expected = response.json()["workspace_cleanup"]
        assert expected["status"] == "partial" and expected["removed_count"] == 1
        assert not runtime.persistent_store.exists(sid)
        removal.assert_called_once_with(scope)

        for _ in range(2):
            observed = client.get(f"/v1/sessions/{sid}/workspace-cleanup")
            assert observed.status_code == 200
            assert observed.json() == {"session_id": sid, "workspace_cleanup": expected}
        assert recovery.reconcile_cleanup.call_count == 3
        recovery.reconcile_cleanup.assert_called_with(sid)
        recovery.grant_for_cleanup.assert_not_called()
        removal.assert_called_once_with(scope)
        assert retained.read_text(encoding="utf-8") == "preserve this asset"
        assert client.get("/v1/sessions/other/workspace-cleanup").status_code == 404

    def test_cleanup_query_reports_unavailable_state(
        self, client: TestClient, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            runtime.persistent_session_manager,
            "workspace_cleanup_status",
            lambda _: {"status": "unavailable", "error": "workspace_state_unavailable"},
        )
        assert client.get("/v1/sessions/retained/workspace-cleanup").status_code == 503


# ===== PATCH /v1/sessions/{id} + archived listing/deletion =====


class TestSessionLifecycleEndpoint:
    def test_rename_overrides_list_title(self, client: TestClient) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]

        resp = client.patch(f"/v1/sessions/{sid}", json={"title": "新的标题"})

        assert resp.status_code == 200
        assert resp.json()["title"] == "新的标题"
        items = client.get("/v1/sessions").json()
        assert items[0]["session_id"] == sid
        assert items[0]["title"] == "新的标题"
        assert items[0]["archived_at"] is None

    def test_rename_empty_title_returns_400(self, client: TestClient) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]

        resp = client.patch(f"/v1/sessions/{sid}", json={"title": "   "})

        assert resp.status_code == 400

    def test_archive_moves_session_to_archived_list(self, client: TestClient) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]

        resp = client.patch(f"/v1/sessions/{sid}", json={"archived": True})

        assert resp.status_code == 200
        assert resp.json()["archived_at"]
        assert client.get("/v1/sessions").json() == []
        archived = client.get("/v1/sessions?archived=true").json()
        assert [item["session_id"] for item in archived] == [sid]

    def test_unarchive_returns_session_to_default_list(self, client: TestClient) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        client.patch(f"/v1/sessions/{sid}", json={"archived": True})

        resp = client.patch(f"/v1/sessions/{sid}", json={"archived": False})

        assert resp.status_code == 200
        assert resp.json()["archived_at"] is None
        assert client.get("/v1/sessions?archived=true").json() == []
        assert [item["session_id"] for item in client.get("/v1/sessions").json()] == [sid]

    def test_archived_search_runs_on_backend_title(self, client: TestClient) -> None:
        first = client.post("/v1/sessions", json={}).json()["session_id"]
        second = client.post("/v1/sessions", json={}).json()["session_id"]
        client.patch(f"/v1/sessions/{first}", json={"title": "查 Codex 5.5 缓存时长"})
        client.patch(f"/v1/sessions/{first}", json={"archived": True})
        client.patch(f"/v1/sessions/{second}", json={"title": "别的聊天"})
        client.patch(f"/v1/sessions/{second}", json={"archived": True})

        resp = client.get("/v1/sessions?archived=true&q=codex")

        assert resp.status_code == 200
        assert [item["session_id"] for item in resp.json()] == [first]

    def test_delete_archived_removes_only_archived_sessions(
        self, client: TestClient, runtime: BridgeRuntime
    ) -> None:
        archived_sid = client.post("/v1/sessions", json={}).json()["session_id"]
        normal_sid = client.post("/v1/sessions", json={}).json()["session_id"]
        client.patch(f"/v1/sessions/{archived_sid}", json={"archived": True})

        resp = client.delete("/v1/sessions/archived")

        assert resp.status_code == 200
        assert resp.json()["deleted"] == 1
        assert resp.json()["session_ids"] == [archived_sid]
        with pytest.raises(SessionNotFoundError, match="会话不存在"):
            runtime.persistent_session_manager.open(archived_sid)
        assert runtime.persistent_session_manager.open(normal_sid).session_id == normal_sid

    @pytest.mark.parametrize("initially_empty", [False, True])
    def test_delete_archived_never_expands_the_reserved_batch(
        self,
        client: TestClient,
        runtime: BridgeRuntime,
        monkeypatch: pytest.MonkeyPatch,
        initially_empty: bool,
    ) -> None:
        manager = runtime.persistent_session_manager
        first = client.post("/v1/sessions", json={}).json()["session_id"]
        late = client.post("/v1/sessions", json={}).json()["session_id"]
        if not initially_empty:
            manager.archive(first)
        original = manager.list

        def list_then_archive(**kwargs: Any) -> list[SessionSummary]:
            targets = original(**kwargs)
            # Another request archives a session just after selection, before reservations.
            monkeypatch.setattr(manager, "list", original)
            manager.archive(late)
            return targets

        monkeypatch.setattr(manager, "list", list_then_archive)
        response = client.delete("/v1/sessions/archived")
        assert response.status_code == 200
        assert response.json()["session_ids"] == ([] if initially_empty else [first])
        assert manager.exists(late) and manager.is_archived(late)

    @pytest.mark.parametrize("change", ["unarchive", "rename"])
    def test_delete_archived_rechecks_selection_before_deleting_any_session(
        self,
        client: TestClient,
        runtime: BridgeRuntime,
        monkeypatch: pytest.MonkeyPatch,
        change: str,
    ) -> None:
        manager = runtime.persistent_session_manager
        ids = [client.post("/v1/sessions", json={}).json()["session_id"] for _ in range(2)]
        for sid in ids:
            manager.rename(sid, "Selected")
            manager.archive(sid)
        original = manager.list

        def list_then_change(**kwargs: Any) -> list[SessionSummary]:
            targets = original(**kwargs)
            monkeypatch.setattr(manager, "list", original)
            if change == "unarchive":
                manager.unarchive(targets[-1].session_id)
            else:
                manager.rename(targets[-1].session_id, "No longer matches")
            return targets

        monkeypatch.setattr(manager, "list", list_then_change)
        response = client.delete("/v1/sessions/archived", params={"q": "selected"})
        assert response.status_code == 409
        assert all(manager.exists(sid) for sid in ids)

    def test_delete_archived_rejects_rename_after_selection_is_validated(
        self,
        client: TestClient,
        runtime: BridgeRuntime,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        manager = runtime.persistent_session_manager
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        # Ordinary turns must not prevent title edits.
        with runtime.turn_coordinator.try_hold(sid):
            renamed = client.patch(f"/v1/sessions/{sid}", json={"title": "Selected"})
            assert renamed.status_code == 200
        manager.archive(sid)
        original = runtime.persistent_store.delete
        responses: list[int] = []

        def rename_then_delete(session_id: str) -> None:
            response = client.patch(f"/v1/sessions/{session_id}", json={"title": "Keep"})
            responses.append(response.status_code)
            original(session_id)

        monkeypatch.setattr(runtime.persistent_store, "delete", rename_then_delete)
        response = client.delete("/v1/sessions/archived", params={"q": "selected"})
        assert response.status_code == 200
        assert responses == [409]
        assert not manager.exists(sid)

    def test_delete_archived_reserves_all_targets_before_first_delete(
        self, client: TestClient, runtime: BridgeRuntime
    ) -> None:
        manager = runtime.persistent_session_manager
        ids = sorted(client.post("/v1/sessions", json={}).json()["session_id"] for _ in range(2))
        for sid in ids:
            manager.archive(sid)
        with runtime.turn_coordinator.try_hold(ids[-1]):
            response = client.delete("/v1/sessions/archived")
        assert response.status_code == 409
        assert all(manager.exists(sid) for sid in ids)
        assert client.delete("/v1/sessions/archived").json()["deleted"] == 2


# ===== POST /v1/sessions/{id}/edit-resend-latest =====


class TestEditResendLatestEndpoint:
    @pytest.mark.parametrize("has_legacy_turn", [False, True])
    def test_edit_after_ordinary_desktop_receipt(
        self, runtime: BridgeRuntime, has_legacy_turn: bool
    ) -> None:
        from agent_bridge.agent_runtime_factory import build_agent_runtime
        from agent_bridge.session_requests import SessionRequestService

        engine = build_agent_runtime(
            settings=runtime.settings,
            session_manager=runtime.persistent_session_manager,
            memory=None,
            session_turn_guard=runtime.turn_coordinator.hold,
        )
        runtime = replace(runtime, agent_runtime=engine)
        requests = SessionRequestService(runtime)
        finished = ThreadEvent()
        requests.add_terminal_listener(lambda *_: finished.set())
        runtime = replace(runtime, session_request_service=requests)
        with TestClient(create_app_with_runtime(runtime)) as client:
            sid = client.post("/v1/sessions", json={}).json()["session_id"]
            if has_legacy_turn:
                runtime.persistent_store.append_event(
                    sid,
                    Event(
                        type="user_message",
                        uuid="legacy",
                        ts=datetime.now(UTC),
                        payload={"content": "older"},
                    ),
                )
            receipt = client.post(
                "/ag-ui/input",
                json={
                    "thread_id": sid,
                    "run_id": "ordinary-run",
                    "messages": [{"id": "ordinary-input", "role": "user", "content": "original"}],
                    "tools": [],
                    "context": [],
                    "state": {},
                    "forwarded_props": {},
                },
            )
            assert receipt.status_code == 200, receipt.text
            assert receipt.json()["messageId"] == "ordinary-input"
            assert finished.wait(5)
            edit = {
                "runId": "edit-run",
                "text": "replacement",
                "expectedUserMessageId": "ordinary-input",
                "expectedUserContent": "original",
                "expectedReferenceFingerprint": "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
            }
            route = f"/v1/sessions/{sid}/edit-resend-latest"
            assert (
                client.post(route, json={**edit, "expectedUserMessageId": "legacy"}).status_code
                == 409
            )
            assert (
                client.post(
                    route, json={**edit, "expectedReferenceFingerprint": "0" * 64}
                ).status_code
                == 409
            )
            response = client.post(route, json=edit)
            assert response.status_code == 200, response.text
            assert "RUN_FINISHED" in response.text
            events = runtime.persistent_store.load(sid).active_events
            assert all(event.uuid != "ordinary-input" for event in events)
            assert any(
                event.type == "user_message" and event.payload["content"] == "replacement"
                for event in events
            )
            assert any(event.uuid == "legacy" for event in events) == has_legacy_turn

    def test_runtime_edit_failure_is_durable_without_route_callback(
        self, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dataclasses import replace

        from agent.context.errors import ContextCompactionUnavailableError
        from agent_bridge.agent_runtime_factory import build_agent_runtime

        def unavailable(self: _RouteLLM, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            raise ContextCompactionUnavailableError("unavailable")
            yield  # pragma: no cover

        monkeypatch.setattr(_RouteLLM, "stream", unavailable)
        engine = build_agent_runtime(
            settings=runtime.settings,
            session_manager=runtime.persistent_session_manager,
            memory=None,
            session_turn_guard=runtime.turn_coordinator.hold,
        )
        runtime = replace(runtime, agent_runtime=engine)
        client = TestClient(create_app_with_runtime(runtime))
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        runtime.persistent_store.append_event(
            sid,
            Event(
                type="user_message",
                uuid="old-user",
                ts=datetime.now(UTC),
                payload={"content": "old question"},
            ),
        )
        engine.start()
        try:
            response = client.post(
                f"/v1/sessions/{sid}/edit-resend-latest",
                json={
                    "runId": "failed-edit",
                    "text": "replacement",
                    "expectedUserContent": "old question",
                },
            )
            assert response.status_code == 200
            events = runtime.persistent_store.load(sid).active_events
            errors = [e for e in events if e.type == "run_error"]
            assert len(errors) == 1
            assert errors[0].payload["run_id"] == "failed-edit"
            assert errors[0].payload["message"]
            assert errors[0].payload["code"] == "context_compaction_unavailable"
            assert any(e.type == "run_terminal" and e.payload["status"] == "failed" for e in events)
            # Reload uses the same durable error, independent of the SSE consumer.
            detail = client.get(f"/v1/sessions/{sid}").json()
            assert sum(e["type"] == "run_error" for e in detail["active_events"]) == 1
        finally:
            engine.stop()

    @pytest.mark.asyncio
    async def test_pending_edit_check_does_not_block_other_chat_history(
        self, client: TestClient, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with AsyncClient(
            transport=ASGITransport(app=client.app), base_url="http://test"
        ) as http:
            source = (await http.post("/v1/sessions", json={})).json()["session_id"]
            other = (await http.post("/v1/sessions", json={})).json()["session_id"]
            manager = runtime.persistent_session_manager
            query = manager.reader.state
            loop = asyncio.get_running_loop()
            entered, release = asyncio.Event(), ThreadEvent()

            def slow_query(session_id: str, *, cancel_check: CancelCheck = None) -> SessionState:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
                return query(session_id, cancel_check=cancel_check)

            monkeypatch.setattr(manager.reader, "state", slow_query)
            edit = asyncio.create_task(
                http.post(f"/v1/sessions/{source}/edit-resend-latest", json={"text": "edit"})
            )
            try:
                await asyncio.wait_for(entered.wait(), 5)
                history = await asyncio.wait_for(http.get(f"/v1/sessions/{other}/history"), 3)
                assert history.status_code == 200
                assert not edit.done()
            finally:
                release.set()
            assert (await edit).status_code == 400  # empty source has no target, and no LLM call

    def test_edit_resend_latest_streams_and_exposes_active_events(
        self, client: TestClient, runtime: BridgeRuntime
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        old_user = Event(
            type="user_message",
            uuid="old-user",
            ts=datetime.now(UTC),
            payload={"content": "old question"},
        )
        old_assistant = Event(
            type="assistant_message",
            uuid="old-assistant",
            ts=datetime.now(UTC),
            payload={"content": "old answer", "partial": False},
        )
        runtime.persistent_store.append_event(sid, old_user)
        runtime.persistent_store.append_event(sid, old_assistant)

        with client.stream(
            "POST",
            f"/v1/sessions/{sid}/edit-resend-latest",
            json={
                "runId": "edit-client-run",
                "text": "new question",
                "expectedUserContent": "old question",
            },
            headers={"accept": "text/event-stream"},
        ) as resp:
            body = "".join(resp.iter_text())

        assert resp.status_code == 200
        assert "content-encoding" not in resp.headers
        assert "new answer" in body
        assert "edit-client-run" in body

        detail = client.get(f"/v1/sessions/{sid}").json()
        assert [ev["type"] for ev in detail["events"]].count("turn_rewrite") == 1
        active_message_contents = [
            ev["payload"].get("content")
            for ev in detail["active_events"]
            if ev["type"] in {"user_message", "assistant_message"}
        ]
        assert active_message_contents == [
            "new question",
            "new answer",
        ]
        assert any(
            '<surface type="desktop_chat" />' in message.get("content", "")
            for message in _RouteLLM.seen_messages[-1]
        )

    def test_edit_resend_replaces_original_and_new_attachments_in_request_order(
        self, client: TestClient, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(BridgeRuntime, "session_files_available", property(lambda _: True))
        sid = client.post(
            "/v1/sessions",
            json={"model": "kimi/kimi-k2.6"},
        ).json()["session_id"]
        assert runtime.attachment_store is not None
        old_draft_id, old_ref = asyncio.run(
            runtime.attachment_store.import_stream(
                _bytes(b"old attachment"),
                display_name="old.txt",
                declared_media_type="text/plain",
            )
        )
        runtime.attachment_store.consume_draft(old_draft_id)
        new_draft_id, new_ref = asyncio.run(
            runtime.attachment_store.import_stream(
                _bytes(b"new attachment"),
                display_name="new.txt",
                declared_media_type="text/plain",
            )
        )
        runtime.persistent_store.append_event(
            sid,
            Event(
                type="user_message",
                uuid="old-user-with-attachment",
                ts=datetime.now(UTC),
                payload={"content": "", "attachments": [old_ref.to_dict()]},
            ),
        )

        with client.stream(
            "POST",
            f"/v1/sessions/{sid}/edit-resend-latest",
            json={
                "text": "",
                "expectedUserMessageId": "old-user-with-attachment",
                "expectedUserContent": "",
                "attachments": [
                    {"source": "draft", "draftId": new_draft_id, "kind": "document"},
                    {"source": "existing", "assetId": old_ref.asset_id},
                ],
            },
            headers={"accept": "text/event-stream"},
        ) as response:
            body = "".join(response.iter_text())

        assert response.status_code == 200
        assert "new answer" in body
        active_user = next(
            event
            for event in reversed(runtime.persistent_session_manager.open(sid).active_events)
            if event.type == "user_message"
        )
        assert [item["asset_id"] for item in active_user.payload["attachments"]] == [
            new_ref.asset_id,
            old_ref.asset_id,
        ]

    def test_edit_resend_rejects_existing_asset_outside_target(
        self, client: TestClient, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(BridgeRuntime, "session_files_available", property(lambda _: True))
        sid = client.post(
            "/v1/sessions",
            json={"model": "kimi/kimi-k2.6"},
        ).json()["session_id"]
        assert runtime.attachment_store is not None
        _, unrelated = asyncio.run(
            runtime.attachment_store.import_stream(
                _bytes(b"unrelated"),
                display_name="unrelated.txt",
                declared_media_type="text/plain",
            )
        )
        runtime.persistent_store.append_event(
            sid,
            Event(
                type="user_message",
                uuid="target-user",
                ts=datetime.now(UTC),
                payload={"content": "old"},
            ),
        )

        response = client.post(
            f"/v1/sessions/{sid}/edit-resend-latest",
            json={
                "text": "new",
                "expectedUserMessageId": "target-user",
                "attachments": [
                    {"source": "existing", "assetId": unrelated.asset_id},
                ],
            },
            headers={"accept": "text/event-stream"},
        )

        assert response.status_code == 400
        assert response.json()["detail"]["error"] == "attachment_not_on_edit_target"
        assert not any(
            event.type == "turn_rewrite"
            for event in runtime.persistent_session_manager.open(sid).events
        )

    def test_edit_resend_rejects_stale_target_before_sse(
        self, client: TestClient, runtime: BridgeRuntime
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        runtime.persistent_store.append_event(
            sid,
            Event(
                type="user_message",
                uuid="current-user",
                ts=datetime.now(UTC),
                payload={"content": "current"},
            ),
        )

        response = client.post(
            f"/v1/sessions/{sid}/edit-resend-latest",
            json={
                "text": "new",
                "expectedUserMessageId": "stale-user",
                "expectedUserContent": "current",
                "attachments": [],
            },
            headers={"accept": "text/event-stream"},
        )

        assert response.status_code == 409
        assert not response.headers["content-type"].startswith("text/event-stream")


async def _bytes(value: bytes) -> AsyncIterator[bytes]:
    yield value


class TestContinueToolResultEndpoint:
    def test_missing_session_returns_not_found_without_starting_a_run(
        self, client: TestClient
    ) -> None:
        response = client.post(
            "/v1/sessions/missing/continue-tool-result", json={"runId": "unused"}
        )
        assert response.status_code == 404
        assert not _RouteLLM.seen_messages

    @pytest.mark.parametrize("scheduled", [False, True], ids=["manual", "scheduled-task"])
    def test_runtime_continuation_survives_lifecycle_events_and_rejects_stale_requests(
        self,
        client: TestClient,
        runtime: BridgeRuntime,
        monkeypatch: pytest.MonkeyPatch,
        scheduled: bool,
    ) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event as ThreadEvent

        from agent.runtime import AgentRuntime

        entered, release = ThreadEvent(), ThreadEvent()
        original_stream = _RouteLLM.stream

        def blocked_stream(model: _RouteLLM, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            entered.set()
            assert release.wait(10), "test did not release the model"
            yield from original_stream(model, request)

        monkeypatch.setattr(_RouteLLM, "stream", blocked_stream)
        manager = runtime.persistent_session_manager
        engine = AgentRuntime(
            conversation_factory=lambda sid: manager.start_conversation(
                manager.open_for_execution(sid)
            ),
            session_turn_guard=runtime.turn_coordinator.hold,
        )
        from dataclasses import replace

        runtime = replace(runtime, agent_runtime=engine)
        client = TestClient(create_app_with_runtime(runtime))
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        user_payload: dict[str, Any] = {"content": "finish the remaining work"}
        if scheduled:
            user_payload["request_source"] = {
                "kind": "scheduled_task",
                "task_id": "daily-task",
                "occurrence_id": "daily-occurrence",
                "task_name": "daily routine",
            }
        seed: list[tuple[EventType, dict[str, Any]]] = [
            ("run_started", {"run_id": "failed", "started_at": datetime.now(UTC).isoformat()}),
            ("user_message", user_payload),
            ("run_error", {"run_id": "failed", "code": "upstream_transient", "recoverable": True}),
            ("run_terminal", {"run_id": "failed", "status": "failed"}),
        ]
        for kind, payload in seed:
            runtime.persistent_store.append_event(
                sid,
                Event(
                    type=kind,
                    uuid=f"old-{kind}",
                    ts=datetime.now(UTC),
                    payload=payload,
                    meta={"run_id": "failed"},
                ),
            )
        engine.start()
        try:
            before = client.get(f"/v1/sessions/{sid}?view=active").json()
            assert before["recovery"]["sourceRunId"] == "failed"
            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(
                    client.post,
                    f"/v1/sessions/{sid}/continue-tool-result",
                    json={"runId": "continued", "sourceRunId": "failed"},
                )
                try:
                    assert entered.wait(10)
                    for duplicate_id in ("continued", "competing"):
                        rejected = client.post(
                            f"/v1/sessions/{sid}/continue-tool-result",
                            json={"runId": duplicate_id, "sourceRunId": "failed"},
                        )
                        assert rejected.status_code == 409
                finally:
                    release.set()
                response = pending.result(timeout=10)
            assert response.status_code == 200
            assert "new answer" in response.text and '"type":"RUN_ERROR"' not in response.text
            snapshot = client.get("/v1/runs/continued").json()
            assert snapshot["outcome"] == "completed"
            assert snapshot["source_run_id"] == snapshot["root_run_id"] == "failed"
            after = client.get(f"/v1/sessions/{sid}?view=active").json()
            assert after["recovery"] is None
            users = [e for e in after["active_events"] if e["type"] == "user_message"]
            assert len(users) == 1
            assert users[0]["uuid"] == "old-user_message"
            assert users[0]["payload"] == user_payload
            start = next(
                e
                for e in after["active_events"]
                if e["type"] == "run_started" and e["payload"]["run_id"] == "continued"
            )
            assert start["payload"]["source_run_id"] == "failed"
            assert len(_RouteLLM.seen_messages) == 1
            assert engine.get_run_snapshot("competing") is None
            refused = client.post(
                f"/v1/sessions/{sid}/continue-tool-result",
                json={"runId": "stale", "sourceRunId": "failed"},
            )
            assert refused.status_code == 409
            assert len(manager.query(sid).active_events) == len(after["active_events"])
        finally:
            engine.stop()

    @pytest.mark.parametrize("scheduled", [False, True], ids=["manual", "scheduled-task"])
    def test_continues_from_saved_result_with_normal_tools(
        self, client: TestClient, runtime: BridgeRuntime, scheduled: bool
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        user_payload: dict[str, Any] = {"content": "查一下"}
        if scheduled:
            user_payload["request_source"] = {
                "kind": "scheduled_task",
                "task_id": "daily-task",
                "occurrence_id": "daily-occurrence",
                "task_name": "daily routine",
            }
        events = [
            Event(
                type="user_message",
                uuid="user-1",
                ts=datetime.now(UTC),
                payload=user_payload,
            ),
            Event(
                type="assistant_message",
                uuid="assistant-tool",
                ts=datetime.now(UTC),
                payload={"content": "", "partial": False},
            ),
            Event(
                type="tool_call_request",
                uuid="tool-request",
                ts=datetime.now(UTC),
                payload={
                    "tool_call_id": "provider-call",
                    "event_tool_call_id": "tool-1",
                    "tool_name": "web_search",
                    "args": {"query": "latest"},
                },
            ),
            Event(
                type="tool_call_result",
                uuid="tool-result",
                ts=datetime.now(UTC),
                payload={
                    "tool_call_id": "provider-call",
                    "event_tool_call_id": "tool-1",
                    "tool_name": "web_search",
                    "content": "saved result",
                    "is_error": False,
                },
            ),
            Event(
                type="run_error",
                uuid="run-error",
                ts=datetime.now(UTC),
                payload={
                    "code": "upstream_transient",
                    "message": "模型服务连接不稳定",
                    "recoverable": True,
                },
            ),
        ]
        for event in events:
            runtime.persistent_store.append_event(sid, event)

        with client.stream(
            "POST",
            f"/v1/sessions/{sid}/continue-tool-result",
            json={"runId": "continue-client-run"},
            headers={"accept": "text/event-stream"},
        ) as resp:
            body = "".join(resp.iter_text())

        assert resp.status_code == 200
        assert "new answer" in body
        assert "continue-client-run" in body
        assert '"type":"RUN_ERROR"' not in body
        after = client.get(f"/v1/sessions/{sid}?view=active").json()
        assert after["recovery"] is None
        users = [e for e in after["active_events"] if e["type"] == "user_message"]
        assert len(users) == 1
        assert users[0]["uuid"] == "user-1"
        assert users[0]["payload"] == user_payload
        assert _RouteLLM.seen_tools[-1]
        assert any(
            message.get("role") == "tool" and message.get("content") == "saved result"
            for message in _RouteLLM.seen_messages[-1]
        )
        assert any(
            '<surface type="desktop_chat" />' in message.get("content", "")
            for message in _RouteLLM.seen_messages[-1]
        )


def test_continue_route_forwards_compaction_mode_after_source_validation(
    client: TestClient, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent import TurnDone

    sid = client.post("/v1/sessions", json={}).json()["session_id"]
    for event in (
        Event(
            type="user_message",
            uuid="compact-goal",
            ts=datetime.now(UTC),
            payload={"content": "keep this task"},
        ),
        Event(
            type="run_error",
            uuid="compact-failure",
            ts=datetime.now(UTC),
            payload={
                "code": "context_compaction_unavailable",
                "recoverable": True,
                "run_id": "old",
                "message": "fixture",
            },
        ),
    ):
        runtime.persistent_store.append_event(sid, event)
    seen: list[dict[str, Any]] = []

    def capture(self: Conversation, **kwargs: Any) -> Iterator[TurnDone]:
        seen.append(kwargs)
        yield TurnDone(stop_reason="end_turn")

    monkeypatch.setattr(Conversation, "continue_after_tool_error", capture)
    invalid = client.post(
        f"/v1/sessions/{sid}/continue-tool-result", json={"recoveryMode": "unsafe"}
    )
    assert invalid.status_code == 422 and not seen
    response = client.post(
        f"/v1/sessions/{sid}/continue-tool-result",
        json={
            "runId": "compact-retry",
            "sourceRunId": "old",
            "recoveryMode": "compact_then_resume",
        },
    )
    assert response.status_code == 200
    assert seen[0]["recovery_mode"] == "compact_then_resume"
    assert seen[0]["source_run_id"] == "old"
    saved = runtime.persistent_store.load(sid)
    assert sum(event.type == "user_message" for event in saved.active_events) == 1


# ===== POST /ag-ui/run channel boundary =====


class TestAgUiRunChannelBoundary:
    def test_text_run_uses_text_prompt_without_mutating_voice_session(
        self, client: TestClient, runtime: BridgeRuntime
    ) -> None:
        sid = client.post("/v1/sessions", json={"channel": "voice"}).json()["session_id"]
        assert runtime.persistent_session_manager.open(sid).current_channel == "voice"

        resp = client.post(
            "/ag-ui/run",
            json={
                "thread_id": sid,
                "run_id": "run-text-1",
                "messages": [{"id": "u-1", "role": "user", "content": "这是啥情况"}],
                "tools": [],
                "context": [],
                "forwarded_props": {},
                "state": {},
            },
            headers={"accept": "text/event-stream"},
        )

        assert resp.status_code == 200
        assert "new answer" in resp.text
        loaded = runtime.persistent_session_manager.open(sid)
        assert loaded.current_channel == "voice"
        assert _RouteLLM.seen_messages
        system_prompt = _RouteLLM.seen_messages[-1][0]["content"]
        assert "正在通过电话和用户对话" not in system_prompt
        messages = _RouteLLM.seen_messages[-1]
        context_index = next(
            index
            for index, message in enumerate(messages)
            if '<surface type="desktop_chat" />' in message.get("content", "")
        )
        assert messages[context_index]["role"] == "user"
        user_index = next(
            index
            for index, message in enumerate(messages)
            if message.get("content") == "这是啥情况"
        )
        assert context_index < user_index

    def test_text_run_error_persists_run_error_event(
        self, client: TestClient, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]

        def _fail_stream(
            self: _RouteLLM,
            messages: list[dict[str, Any]],
            *,
            tools: list[dict[str, Any]] | None = None,
            **overrides: Any,
        ) -> Iterator[LLMStreamEvent]:
            raise RuntimeError("upstream overloaded")
            yield  # pragma: no cover

        monkeypatch.setattr(_RouteLLM, "stream", _fail_stream)

        resp = client.post(
            "/ag-ui/run",
            json={
                "thread_id": sid,
                "run_id": "run-error-1",
                "messages": [{"id": "u-1", "role": "user", "content": "继续说"}],
                "tools": [],
                "context": [],
                "forwarded_props": {},
                "state": {},
            },
            headers={"accept": "text/event-stream"},
        )

        assert resp.status_code == 200
        assert "RUN_ERROR" in resp.text
        assert "这轮回答中断了，没有生成完整回复。请稍后重试。" in resp.text
        loaded = runtime.persistent_session_manager.open(sid)
        assert [
            event.type
            for event in loaded.events
            if event.type
            not in {
                "rollout_segment",
                "model_transcript_item",
                "rollout_request_prepared",
                "rollout_commit",
                "rollout_value",
            }
        ] == [
            "session_meta",
            "user_message",
            "assistant_phase",
            "run_error",
        ]
        user_events = [event for event in loaded.events if event.type == "user_message"]
        assert len(user_events) == 1
        assert user_events[0].payload == {"content": "继续说"}
        run_errors = [event for event in loaded.events if event.type == "run_error"]
        assert len(run_errors) == 1
        assert run_errors[0].payload == {
            "code": "internal_error",
            "message": "这轮回答中断了，没有生成完整回复。请稍后重试。",
            "recoverable": False,
            "source": "ag_ui",
            "run_id": "run-error-1",
        }

    def test_text_context_build_error_keeps_user_before_run_error(
        self, client: TestClient, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]

        def _fail_context_build(
            self: ContextBuilder, *args: Any, **kwargs: Any
        ) -> Generator[Any, None, list[dict[str, Any]]]:
            del self, args, kwargs
            raise RuntimeError("attachment provider render failed")
            yield  # pragma: no cover

        monkeypatch.setattr(
            ContextBuilder,
            "build_openai_messages_first_turn_stream",
            _fail_context_build,
        )

        resp = client.post(
            "/ag-ui/run",
            json={
                "thread_id": sid,
                "run_id": "run-context-error",
                "messages": [
                    {
                        "id": "user-context-error",
                        "role": "user",
                        "content": "这条 query 不能消失",
                    }
                ],
                "tools": [],
                "context": [],
                "forwarded_props": {},
                "state": {},
            },
            headers={"accept": "text/event-stream"},
        )

        assert resp.status_code == 200
        assert "RUN_ERROR" in resp.text
        loaded = runtime.persistent_session_manager.open(sid)
        assert [event.type for event in loaded.active_events] == [
            "session_meta",
            "user_message",
            "run_error",
        ]
        assert loaded.events[1].uuid == "user-context-error"
        assert loaded.events[1].payload == {"content": "这条 query 不能消失"}
        assert loaded.active_events[2].payload["run_id"] == "run-context-error"


# ===== POST /v1/sessions/{id}/model =====


class TestSwitchModelEndpoint:
    def test_switch_does_not_open_or_restore_conversation(
        self, client: TestClient, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        manager = runtime.persistent_session_manager

        def forbidden(*args: object, **kwargs: object) -> None:
            raise AssertionError("configuration update must not cold-restore a conversation")

        monkeypatch.setattr(manager, "open", forbidden)
        monkeypatch.setattr(manager, "start_conversation", forbidden)
        response = client.post(f"/v1/sessions/{sid}/model", json={"model": "kimi/kimi-k2.6"})
        assert response.status_code == 200
        assert manager.query(sid).current_model == "kimi/kimi-k2.6"
        assert manager.runtime_state_diagnostics(sid) is None

    def test_switch_model_persists_event(self, client: TestClient, runtime: BridgeRuntime) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]

        response = client.post(
            f"/v1/sessions/{sid}/model",
            json={"model": "kimi/kimi-k2.6"},
        )

        assert response.status_code == 200
        assert response.json() == {"session_id": sid, "model": "kimi/kimi-k2.6"}
        loaded = runtime.persistent_session_manager.open(sid)
        assert loaded.current_model == "kimi/kimi-k2.6"
        changes = [event for event in loaded.events if event.type == "model_config_change"]
        assert len(changes) == 1
        assert changes[0].payload["to"] == {
            "model": "kimi/kimi-k2.6",
            "reasoningPreset": "on",
        }

    def test_switch_model_is_idempotent(self, client: TestClient, runtime: BridgeRuntime) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        client.post(f"/v1/sessions/{sid}/model", json={"model": "kimi/kimi-k2.6"})
        before = len(runtime.persistent_session_manager.open(sid).events)

        response = client.post(
            f"/v1/sessions/{sid}/model",
            json={"model": "kimi/kimi-k2.6"},
        )

        assert response.status_code == 200
        assert len(runtime.persistent_session_manager.open(sid).events) == before

    def test_switch_model_returns_stable_errors(
        self, client: TestClient, runtime: BridgeRuntime
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        unsupported = client.post(
            f"/v1/sessions/{sid}/model",
            json={"model": "unknown/model"},
        )
        assert unsupported.status_code == 400
        assert unsupported.json()["error"]["code"] == "unsupported_model"

        missing = client.post(
            "/v1/sessions/missing/model",
            json={"model": "kimi/kimi-k2.6"},
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "session_not_found"

        with runtime.turn_coordinator.hold(sid):
            busy = client.post(
                f"/v1/sessions/{sid}/model",
                json={"model": "kimi/kimi-k2.6"},
            )
        assert busy.status_code == 409
        assert busy.json()["error"]["code"] == "session_busy"


class TestRuntimeConfigEndpoint:
    def test_create_and_partial_update_persist_atomic_config(
        self, client: TestClient, runtime: BridgeRuntime
    ) -> None:
        created = client.post(
            "/v1/sessions",
            json={"model": "kimi/kimi-k2.6", "reasoningPreset": "off"},
        )
        assert created.status_code == 200
        sid = created.json()["session_id"]
        assert created.json()["reasoningPreset"] == "off"

        response = client.patch(
            f"/v1/sessions/{sid}/runtime-config",
            json={"reasoningPreset": "on"},
        )

        assert response.status_code == 200
        assert response.json()["runtimeConfig"] == {
            "model": "kimi/kimi-k2.6",
            "reasoningPreset": "on",
        }
        loaded = runtime.persistent_session_manager.open(sid)
        assert loaded.current_model_config == ModelRuntimeConfig("kimi/kimi-k2.6", "on")
        assert loaded.events[-1].type == "model_config_change"
        summary = next(
            item for item in client.get("/v1/sessions").json() if item["session_id"] == sid
        )
        assert summary["model"] == "kimi/kimi-k2.6"
        assert summary["reasoningPreset"] == "on"
        assert "reasoning_preset" not in summary

    def test_model_only_update_uses_target_default(self, client: TestClient) -> None:
        sid = client.post(
            "/v1/sessions",
            json={"model": "kimi/kimi-k2.6", "reasoningPreset": "off"},
        ).json()["session_id"]

        response = client.patch(
            f"/v1/sessions/{sid}/runtime-config",
            json={"model": "openrouter/openai/gpt-5.6-luna"},
        )

        assert response.status_code == 200
        assert response.json()["runtimeConfig"] == {
            "model": "openrouter/openai/gpt-5.6-luna",
            "reasoningPreset": "medium",
        }

    def test_invalid_preset_and_busy_use_stable_errors(
        self, client: TestClient, runtime: BridgeRuntime, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(BridgeRuntime, "session_files_available", property(lambda _: True))
        sid = client.post(
            "/v1/sessions",
            json={"model": "kimi/kimi-k2.6"},
        ).json()["session_id"]

        unsupported = client.patch(
            f"/v1/sessions/{sid}/runtime-config",
            json={"reasoningPreset": "max"},
        )
        assert unsupported.status_code == 400
        assert unsupported.json()["error"]["code"] == "unsupported_reasoning_preset"

        with runtime.turn_coordinator.hold(sid):
            busy = client.patch(
                f"/v1/sessions/{sid}/runtime-config",
                json={"reasoningPreset": "off"},
            )
        assert busy.status_code == 409
        assert busy.json()["error"]["code"] == "session_busy"


# ===== POST /v1/sessions/{id}/channel =====


class TestSwitchChannelEndpoint:
    def test_switch_text_to_voice(self, client: TestClient, runtime: BridgeRuntime) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        resp = client.post(f"/v1/sessions/{sid}/channel", json={"channel": "voice"})
        assert resp.status_code == 200
        assert resp.json()["channel"] == "voice"

        # 验证落盘了 channel_change 事件
        loaded = runtime.persistent_session_manager.open(sid)
        change_events = [e for e in loaded.events if e.type == "channel_change"]
        assert len(change_events) == 1
        assert change_events[0].payload["to"] == "voice"
        assert change_events[0].payload["from"] == "text"

    def test_switch_idempotent_no_event(self, client: TestClient, runtime: BridgeRuntime) -> None:
        """切换到当前 channel 不应再写事件。"""
        sid = client.post("/v1/sessions", json={"channel": "voice"}).json()["session_id"]
        before = runtime.persistent_session_manager.open(sid)
        before_count = len(before.events)
        resp = client.post(f"/v1/sessions/{sid}/channel", json={"channel": "voice"})
        assert resp.status_code == 200
        after = runtime.persistent_session_manager.open(sid)
        assert len(after.events) == before_count

    def test_switch_unknown_session_returns_404(self, client: TestClient) -> None:
        resp = client.post(
            "/v1/sessions/nonexistent-uuid/channel",
            json={"channel": "voice"},
        )
        assert resp.status_code == 404

    def test_invalid_channel_value_returns_422(self, client: TestClient) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        resp = client.post(f"/v1/sessions/{sid}/channel", json={"channel": "garbage"})
        # pydantic Literal 校验失败 → 422
        assert resp.status_code == 422

    def test_switch_back_appends_another_event(
        self, client: TestClient, runtime: BridgeRuntime
    ) -> None:
        sid = client.post("/v1/sessions", json={}).json()["session_id"]
        client.post(f"/v1/sessions/{sid}/channel", json={"channel": "voice"})
        client.post(f"/v1/sessions/{sid}/channel", json={"channel": "text"})
        loaded = runtime.persistent_session_manager.open(sid)
        change_events = [e for e in loaded.events if e.type == "channel_change"]
        assert len(change_events) == 2
        assert change_events[0].payload["to"] == "voice"
        assert change_events[1].payload["to"] == "text"
        assert loaded.current_channel == "text"


def test_destructive_session_mutations_reject_busy_session(
    client: TestClient,
    runtime: BridgeRuntime,
) -> None:
    sid = client.post("/v1/sessions", json={}).json()["session_id"]

    with runtime.turn_coordinator.hold(sid):
        responses = [
            client.patch(f"/v1/sessions/{sid}", json={"archived": True}),
            client.delete(f"/v1/sessions/{sid}"),
            client.post(f"/v1/sessions/{sid}/persona", json={"persona": "default"}),
            client.post(f"/v1/sessions/{sid}/channel", json={"channel": "voice"}),
        ]

    assert [response.status_code for response in responses] == [409, 409, 409, 409]
    assert all(response.json()["error"]["code"] == "session_busy" for response in responses)
    assert runtime.persistent_session_manager.open(sid).current_channel == "text"


@pytest.mark.parametrize(
    "old_model",
    [
        "deepseek/deepseek-v4-flash",
        "deepseek/deepseek-v4-flash-vision-exp",
    ],
)
def test_removed_model_history_run_error_and_manual_switch_recovery(
    client: TestClient,
    runtime: BridgeRuntime,
    old_model: str,
) -> None:
    from llm_providers import build_provider_spec

    def factory(config: ModelRuntimeConfig) -> LanguageModel:
        # Real route admission, with a fake generator: no external requests.
        build_provider_spec(provider_id="deepseek", api_key="fixture", runtime_config=config)
        return _RouteLLM()

    runtime.persistent_session_manager._llm_client_factory = factory
    from dataclasses import replace

    runtime = replace(runtime, llm_client_factory=factory, default_model=old_model)
    client = TestClient(create_app_with_runtime(runtime))
    created = client.post("/v1/sessions", json={})
    assert created.status_code == 200
    sid = created.json()["session_id"]
    assert created.json()["model"] == old_model
    detail = client.get(f"/v1/sessions/{sid}")
    assert detail.status_code == 200
    assert detail.json()["model"] == old_model

    def run(run_id: str) -> Any:
        return client.post(
            "/ag-ui/run",
            json={
                "thread_id": sid,
                "run_id": run_id,
                "messages": [{"id": run_id, "role": "user", "content": "hello"}],
                "tools": [],
                "context": [],
                "forwarded_props": {},
                "state": {},
            },
            headers={"accept": "text/event-stream"},
        )

    failed = run("removed-model-run")
    assert "model_route_unavailable" in failed.text
    assert not _RouteLLM.seen_messages
    assert runtime.persistent_session_manager.open(sid).current_model == old_model
    switched = client.patch(
        f"/v1/sessions/{sid}/runtime-config",
        json={
            "model": "deepseek/deepseek-flash",
            "reasoningPreset": "off",
        },
    )
    assert switched.status_code == 200
    assert "new answer" in run("new-model-run").text
    assert runtime.persistent_session_manager.open(sid).initial_model == old_model
