"""007 voice-call 集成测试：mock 火山 OpenAPI + mock agent_bridge，覆盖 AC-1 ~ AC-7。

AC-8 / AC-9 / AC-10 由其他途径覆盖（既有测试不退化 / 文件系统断言 / 脚本就位检查）。

详见 docs/requirements/007-voice-call/requirement.md §6。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from starlette.types import Message
from voice_bridge.app import create_app_with_runtime
from voice_bridge.assembly import VoiceBridgeRuntime
from voice_bridge.calls import CallBinding, CallRegistry, VoiceCallEventHub
from voice_bridge.clients import AgentBridgeClient
from voice_bridge.network import create_http_client
from voice_bridge.routes import llm_proxy as llm_proxy_module
from voice_bridge.rtc import VolcRtcClient
from voice_bridge.settings import VoiceBridgeSettings

# ----------------------------------------------------------------------------
# Fixtures
# ----------------------------------------------------------------------------


@pytest.fixture
def settings() -> VoiceBridgeSettings:
    return VoiceBridgeSettings(
        host="127.0.0.1",
        port=18900,
        public_url="https://test.example.com",
        agent_bridge_url="http://test-agent-bridge",
        volc_access_key="AKLT-test",
        volc_secret_key="test-secret",
        volc_rtc_app_id="rtc-app-id",
        volc_rtc_app_key="rtc-app-key",
        volc_speech_app_id="speech-app-id",
        volc_speech_access_token="speech-token",
        voice_type="zh_female_test_bigtts",
        welcome_message="嗨呀",
    )


@pytest.fixture
def runtime(settings: VoiceBridgeSettings) -> VoiceBridgeRuntime:
    return VoiceBridgeRuntime(
        settings=settings,
        rtc_client=VolcRtcClient(
            access_key=settings.volc_access_key,
            secret_key=settings.volc_secret_key,
        ),
        call_registry=CallRegistry(),
        call_events=VoiceCallEventHub(),
        agent_bridge=AgentBridgeClient(settings.agent_bridge_url),
    )


@pytest.fixture
def client(runtime: VoiceBridgeRuntime) -> TestClient:
    app = create_app_with_runtime(runtime)
    return TestClient(app)


async def test_dial_reservation_precedes_session_creation(
    runtime: VoiceBridgeRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voice_bridge.clients.agent_bridge import CreateSessionResult
    from voice_bridge.errors import AgentBridgeUnreachableError

    started, release = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def create(**kwargs: object) -> CreateSessionResult:
        nonlocal attempts
        attempts += 1
        started.set()
        await release.wait()
        raise AgentBridgeUnreachableError(detail="fixture")

    monkeypatch.setattr(runtime.agent_bridge, "create_session", create)
    headers = {"X-Agent-Friend-Lifecycle-Token": "secret"}
    app = create_app_with_runtime(runtime, lifecycle_token="secret")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://voice.test"
    ) as http:
        dial = asyncio.create_task(http.post("/voice/calls", json={"defer_start": True}))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            blocked = await http.post("/internal/lifecycle/quiesce", headers=headers)
            assert blocked.status_code == 409
            assert len(blocked.json()["detail"]["pendingCallIds"]) == 1
        finally:
            release.set()
            response = await dial
        assert response.status_code == 502
        assert (await http.post("/internal/lifecycle/quiesce", headers=headers)).is_success
        for path in ("/voice/calls", "/voice/calls/targeted"):
            assert (await http.post(path, json={"defer_start": True})).status_code == 503
        assert attempts == 1


@respx.mock
def test_targeted_call_does_not_fall_back_to_unguarded_bridge(
    client: TestClient, respx_mock: respx.MockRouter
) -> None:
    url = "/voice/calls/targeted"
    assert client.post(url, json={"session_id": "existing"}).status_code == 422
    assert client.post(url, json={"expected_voice_instance_id": "former"}).status_code == 409
    assert not respx_mock.calls
    binding = respx_mock.post("http://test-agent-bridge/v1/voice/sessions/bind").mock(
        return_value=httpx.Response(404)
    )
    legacy = _mock_agent_bridge_create_session(respx_mock)
    assert client.post(url, json={"defer_start": True}).status_code == 502
    assert binding.called and not legacy.called


async def test_hangup_during_start_stops_the_same_task_once(
    runtime: VoiceBridgeRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voice_bridge.clients.agent_bridge import CreateSessionResult

    started, release = asyncio.Event(), asyncio.Event()
    actions: list[str] = []

    async def bind(*args: object) -> CreateSessionResult:
        return CreateSessionResult("test", "voice", session_created_at="2026-01-02T00:00:00+00:00")

    async def check(sid: str, created_at: str, call_id: str, *, release: bool = False) -> None:
        actions.append("release" if release else "check")

    async def start(body: dict[str, Any]) -> None:
        actions.append(f"start-{body['TaskId']}")
        started.set()
        await release.wait()

    async def stop(**kwargs: str) -> None:
        actions.append(f"stop-{kwargs['task_id']}")

    monkeypatch.setattr(runtime.agent_bridge, "bind_call", bind)
    monkeypatch.setattr(runtime.agent_bridge, "check_call", check)
    monkeypatch.setattr(runtime.rtc_client, "start_voice_chat", start)
    monkeypatch.setattr(runtime.rtc_client, "stop_voice_chat", stop)
    app = create_app_with_runtime(runtime)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://voice.test"
    ) as http:
        response = await http.post(
            "/voice/calls/targeted",
            json={
                "defer_start": True,
                "expected_voice_instance_id": runtime.call_registry.instance_id,
            },
        )
        call_id = response.json()["call_id"]
        base = f"/voice/calls/{call_id}"
        first = asyncio.create_task(http.post(base + "/start-agent"))
        await asyncio.wait_for(started.wait(), timeout=3)
        ends = [asyncio.create_task(http.post(base + "/stop")) for _ in range(2)]
        await asyncio.sleep(0)
        assert runtime.call_registry.activity_snapshot().blocks_restart
        release.set()
        results = await asyncio.gather(first, *ends)
        assert all(r.is_success for r in results)
        assert (await http.get(base)).json()["state"] == "stopped"
        assert not runtime.call_registry.activity_snapshot().blocks_restart
        assert actions == ["check", f"start-{call_id}", f"stop-{call_id}", "release"]
        late = await http.post(f"/voice/llm/{call_id}/v1/chat/completions", json={})
        assert late.status_code == 404


# ----------------------------------------------------------------------------
# Mock helpers
# ----------------------------------------------------------------------------


def _mock_volc_start_voice_chat_success(respx_mock: respx.MockRouter) -> Any:
    return respx_mock.post(
        "https://rtc.volcengineapi.com/?Action=StartVoiceChat&Version=2024-12-01"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                "ResponseMetadata": {"Action": "StartVoiceChat"},
                "Result": "ok",
            },
        )
    )


def _mock_volc_stop_voice_chat_success(respx_mock: respx.MockRouter) -> Any:
    return respx_mock.post(
        "https://rtc.volcengineapi.com/?Action=StopVoiceChat&Version=2024-12-01"
    ).mock(
        return_value=httpx.Response(
            200,
            json={"ResponseMetadata": {"Action": "StopVoiceChat"}, "Result": "ok"},
        )
    )


def _mock_agent_bridge_create_session(
    respx_mock: respx.MockRouter, session_id: str = "sess-test-1", *, supports_cleanup: bool = True
) -> Any:
    return respx_mock.post("http://test-agent-bridge/v1/sessions").mock(
        return_value=httpx.Response(
            200,
            json={
                "session_id": session_id,
                "persona": "default",
                "model": "deepseek/deepseek-chat",
                "channel": "voice",
                **(
                    {"creation_identity": "295a3ea6-dee8-4588-8eca-4c6946cbda48"}
                    if supports_cleanup
                    else {}
                ),
            },
        )
    )


def _mock_agent_bridge_switch_channel(respx_mock: respx.MockRouter, session_id: str) -> Any:
    return respx_mock.post(f"http://test-agent-bridge/v1/sessions/{session_id}/channel").mock(
        return_value=httpx.Response(
            200,
            json={"session_id": session_id, "channel": "voice"},
        )
    )


def _mock_dialog_status(
    respx_mock: respx.MockRouter,
    session_id: str,
    *,
    has_dialog: bool = False,
) -> Any:
    return respx_mock.get(f"http://test-agent-bridge/v1/sessions/{session_id}/dialog-status").mock(
        return_value=httpx.Response(200, json={"has_dialog": has_dialog})
    )


def _mock_voice_cleanup(respx_mock: respx.MockRouter, session_id: str) -> Any:
    def receipt(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "session_id": session_id,
                "deleted": True,
                "operation_id": json.loads(request.content)["operation_id"],
            },
        )

    return respx_mock.post(
        f"http://test-agent-bridge/v1/sessions/{session_id}/cleanup-empty-voice"
    ).mock(side_effect=receipt)


# ----------------------------------------------------------------------------
# AC-1: 控制平面拨打通话
# ----------------------------------------------------------------------------


class TestAC1CallStart:
    @respx.mock
    def test_call_start_returns_call_id_and_rtc_credentials(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        _mock_agent_bridge_create_session(respx_mock)
        _mock_volc_start_voice_chat_success(respx_mock)

        resp = client.post("/voice/calls", json={})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["state"] == "active"
        assert data["call_id"]
        assert data["trace_id"] == data["call_id"]
        assert data["session_id"] == "sess-test-1"
        assert data["rtc_app_id"] == "rtc-app-id"
        assert data["room_id"]
        assert data["user_id"]
        assert data["token"]

    @respx.mock
    def test_call_start_signs_volc_request_with_v4(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        _mock_agent_bridge_create_session(respx_mock)
        volc_route = _mock_volc_start_voice_chat_success(respx_mock)

        client.post("/voice/calls", json={})
        assert volc_route.called
        request = volc_route.calls[0].request
        # V4 必填头
        assert "Authorization" in request.headers
        assert request.headers["Authorization"].startswith("HMAC-SHA256 ")
        assert "X-Date" in request.headers
        assert "X-Content-Sha256" in request.headers

    @respx.mock
    def test_call_start_passes_session_id_when_provided(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        switch_route = _mock_agent_bridge_switch_channel(respx_mock, "user-supplied-session")
        _mock_volc_start_voice_chat_success(respx_mock)

        resp = client.post(
            "/voice/calls",
            json={"session_id": "user-supplied-session"},
        )
        assert resp.status_code == 200, resp.text
        # voice_bridge 调 switch_channel 而不是 create_session
        assert switch_route.called


# ----------------------------------------------------------------------------
# AC-2: 控制平面挂断通话
# ----------------------------------------------------------------------------


class TestAC2CallStop:
    @respx.mock
    def test_call_stop_calls_volc_with_same_task_id(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        _mock_agent_bridge_create_session(respx_mock)
        _mock_volc_start_voice_chat_success(respx_mock)
        stop_route = _mock_volc_stop_voice_chat_success(respx_mock)
        respx_mock.post("http://test-agent-bridge/v1/sessions/sess-test-1/channel").mock(
            return_value=httpx.Response(200, json={})
        )
        _mock_dialog_status(respx_mock, "sess-test-1")
        _mock_voice_cleanup(respx_mock, "sess-test-1")

        start_resp = client.post("/voice/calls", json={}).json()
        call_id = start_resp["call_id"]

        stop_resp = client.post(f"/voice/calls/{call_id}/stop")
        assert stop_resp.status_code == 200
        assert stop_resp.json()["state"] == "stopped"

        # 校验 voice_bridge 发出的 StopVoiceChat 用同一个 TaskId（= call_id）
        assert stop_route.called
        body = json.loads(stop_route.calls[0].request.content)
        assert body["TaskId"] == call_id

    @respx.mock
    def test_stop_is_idempotent(self, client: TestClient, respx_mock: respx.MockRouter) -> None:
        _mock_agent_bridge_create_session(respx_mock)
        _mock_volc_start_voice_chat_success(respx_mock)
        _mock_volc_stop_voice_chat_success(respx_mock)
        respx_mock.post("http://test-agent-bridge/v1/sessions/sess-test-1/channel").mock(
            return_value=httpx.Response(200, json={})
        )
        _mock_dialog_status(respx_mock, "sess-test-1")
        _mock_voice_cleanup(respx_mock, "sess-test-1")

        call_id = client.post("/voice/calls", json={}).json()["call_id"]
        a = client.post(f"/voice/calls/{call_id}/stop").json()
        b = client.post(f"/voice/calls/{call_id}/stop").json()
        assert a["state"] == b["state"] == "stopped"

    def test_stop_unknown_call_is_idempotent(self, client: TestClient) -> None:
        resp = client.post("/voice/calls/nonexistent/stop")
        assert resp.status_code == 200
        assert resp.json()["state"] == "stopped"


# ----------------------------------------------------------------------------
# AC-3: 通话状态机
# ----------------------------------------------------------------------------


class TestAC3StateMachine:
    @respx.mock
    def test_active_after_start(self, client: TestClient, respx_mock: respx.MockRouter) -> None:
        _mock_agent_bridge_create_session(respx_mock)
        _mock_volc_start_voice_chat_success(respx_mock)

        call_id = client.post("/voice/calls", json={"trace_id": "trace-llm-1"}).json()["call_id"]
        get_resp = client.get(f"/voice/calls/{call_id}").json()
        assert get_resp["state"] == "active"

    @respx.mock
    def test_stopped_after_stop(self, client: TestClient, respx_mock: respx.MockRouter) -> None:
        _mock_agent_bridge_create_session(respx_mock)
        _mock_volc_start_voice_chat_success(respx_mock)
        _mock_volc_stop_voice_chat_success(respx_mock)
        respx_mock.post("http://test-agent-bridge/v1/sessions/sess-test-1/channel").mock(
            return_value=httpx.Response(200, json={})
        )
        _mock_dialog_status(respx_mock, "sess-test-1")
        _mock_voice_cleanup(respx_mock, "sess-test-1")

        call_id = client.post("/voice/calls", json={"trace_id": "trace-llm-1"}).json()["call_id"]
        client.post(f"/voice/calls/{call_id}/stop")
        get_resp = client.get(f"/voice/calls/{call_id}").json()
        assert get_resp["state"] == "stopped"

    def test_get_unknown_call_returns_404(self, client: TestClient) -> None:
        resp = client.get("/voice/calls/nonexistent")
        assert resp.status_code == 404
        body = resp.json()
        assert body["detail"]["error"] == "call_not_found"


# ----------------------------------------------------------------------------
# AC-4: LLM 入站代理 session 注入
# ----------------------------------------------------------------------------


class TestAC4LLMProxySessionInject:
    @pytest.mark.parametrize("failure", ["headers", "first_frame", "body", "waiting"])
    async def test_downstream_disconnect_closes_open_upstream_response(
        self, runtime: VoiceBridgeRuntime, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        runtime.call_registry.bind(
            CallBinding("call", "session", "active", datetime.now(UTC), "room", "bot", "user")
        )
        disconnect = asyncio.Event()
        timeline: list[str] = []
        frames = (
            b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"reply"}}]}\n\n',
        )

        class Upstream(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                for index, frame in enumerate(frames):
                    timeline.append(f"read-{index}")
                    yield frame
                disconnect.set()
                await asyncio.Event().wait()

            async def aclose(self) -> None:
                timeline.append("closed")

        def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            timeline.append("open")
            return httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Upstream())),
                trust_env=False,
            )

        monkeypatch.setattr(llm_proxy_module, "create_http_client", client)
        request_received = False

        async def receive() -> Message:
            nonlocal request_received
            if not request_received:
                request_received = True
                return {"type": "http.request", "body": b'{"stream":true}'}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            if message["type"] == "http.response.start":
                assert message["status"] == 200
                if failure == "headers":
                    raise BrokenPipeError
            elif failure == "first_frame" or (failure == "body" and message["body"] == frames[1]):
                raise BrokenPipeError

        app = create_app_with_runtime(runtime)
        scope: Message = {
            "type": "http",
            "method": "POST",
            "path": "/voice/llm/call/v1/chat/completions",
            "headers": [],
            "query_string": b"",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
        }
        async with asyncio.timeout(5):
            if failure == "waiting":
                await app(scope, receive, send)
            else:
                with pytest.raises(BrokenPipeError):
                    await app(scope, receive, send)
        if failure == "headers":
            assert timeline == []
        elif failure == "first_frame":
            assert timeline == ["open", "read-0", "closed"]
        else:
            assert timeline == ["open", "read-0", "read-1", "closed"]

    @respx.mock
    def test_guarded_proxy_uses_the_saved_call_not_forwarded_headers(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        created_at = "2026-01-02T00:00:00+00:00"

        def bind(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "call_id": body["call_id"],
                    "session_id": "stored-session",
                    "session_created_at": created_at,
                },
            )

        respx_mock.post("http://test-agent-bridge/v1/voice/sessions/bind").mock(side_effect=bind)
        forwarded = respx_mock.post("http://test-agent-bridge/v1/voice/chat/completions").mock(
            return_value=httpx.Response(200, content=b"data: [DONE]\n\n")
        )
        call = client.post(
            "/voice/calls/targeted",
            json={
                "session_id": "stored-session",
                "expected_session_created_at": created_at,
                "defer_start": True,
            },
        ).json()
        assert call["session_created_at"] == created_at
        payload = {"messages": [{"role": "user", "content": "hello"}], "stream": True}
        response = client.post(
            f"/voice/llm/{call['call_id']}/v1/chat/completions",
            json=payload,
            headers={
                "X-Agent-Friend-Session-Id": "other",
                "X-Agent-Friend-Voice-Call-Id": "stale",
                "X-Agent-Friend-Session-Created-At": "older",
            },
        )
        assert response.is_success and len(forwarded.calls) == 1
        request = forwarded.calls[0].request
        assert json.loads(request.content) == payload
        assert request.headers["X-Agent-Friend-Session-Id"] == "stored-session"
        assert request.headers["X-Agent-Friend-Voice-Call-Id"] == call["call_id"]
        assert request.headers["X-Agent-Friend-Session-Created-At"] == created_at

    @respx.mock
    def test_proxy_injects_session_header_and_streams(
        self,
        client: TestClient,
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 先拨打一通通话拿 call_id
        _mock_agent_bridge_create_session(respx_mock, session_id="sess-llm-1")
        _mock_volc_start_voice_chat_success(respx_mock)

        call_id = client.post("/voice/calls", json={"trace_id": "trace-llm-1"}).json()["call_id"]

        upstream_client_targets: list[str] = []

        def create_recording_http_client(url: str, **kwargs: Any) -> httpx.AsyncClient:
            upstream_client_targets.append(url)
            return create_http_client(url, **kwargs)

        monkeypatch.setattr(
            llm_proxy_module,
            "create_http_client",
            create_recording_http_client,
        )

        # mock agent_bridge 的 OpenAI 端点
        sse_chunks = [
            'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
            'data: {"choices":[{"delta":{"content":"嗨"}}]}\n\n',
            "data: [DONE]\n\n",
        ]

        agent_route = respx_mock.post("http://test-agent-bridge/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                content="".join(sse_chunks).encode("utf-8"),
                headers={"content-type": "text/event-stream"},
            )
        )

        # 模拟火山 RTC 调过来
        body = {
            "model": "any",
            "messages": [{"role": "user", "content": "你好"}],
            "stream": True,
        }
        resp = client.post(
            f"/voice/llm/{call_id}/v1/chat/completions",
            json=body,
        )
        assert resp.status_code == 200

        # 校验 (a) header 注入
        assert agent_route.called
        upstream_req = agent_route.calls[0].request
        assert upstream_req.headers["x-agent-friend-session-id"] == "sess-llm-1"
        assert upstream_req.headers["x-agent-friend-voice-trace-id"] == "trace-llm-1"
        assert upstream_req.headers["x-agent-friend-voice-call-id"] == call_id
        assert upstream_req.headers["x-agent-friend-voice-round-seq"] == "1"
        assert upstream_client_targets == ["http://test-agent-bridge/v1/chat/completions"]

        # 校验 (b) body 完整透传
        forwarded_body = json.loads(upstream_req.content)
        assert forwarded_body == body

        # 校验 (c) SSE 内容原样回传
        full_text = resp.text
        assert "嗨" in full_text
        assert "[DONE]" in full_text

    def test_proxy_unknown_call_returns_404(self, client: TestClient) -> None:
        resp = client.post(
            "/voice/llm/nonexistent/v1/chat/completions",
            json={"model": "x", "messages": []},
        )
        assert resp.status_code == 404
        assert resp.json()["detail"]["error"] == "call_not_found"


# ----------------------------------------------------------------------------
# AC-5 / AC-6: channel 字段贯穿 + channel 互切
#
# 这两个 AC 涉及 voice_bridge 和 agent_bridge 配合，最直接的覆盖方式是端到端在
# 同一进程内同时启 agent_bridge + voice_bridge。本期作为 voice_bridge 集成测试，
# 我们覆盖 voice_bridge 一侧的契约：
#   - 拨打不带 session_id 时，voice_bridge 调 agent_bridge create_session + channel=voice
#   - 拨打带 session_id 时，voice_bridge 调 agent_bridge switch_channel(voice)
#   - 挂断时，voice_bridge 调 agent_bridge switch_channel(text)
#
# agent_bridge 真的把 channel 落到 session 文件这一段在 agent core 单元测试
# (agent/tests/test_channel.py) 里覆盖。
# ----------------------------------------------------------------------------


class TestAC5ChannelOnNewSession:
    @respx.mock
    def test_create_session_called_with_channel_voice(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        create_route = _mock_agent_bridge_create_session(respx_mock)
        _mock_volc_start_voice_chat_success(respx_mock)

        client.post("/voice/calls", json={})
        assert create_route.called
        body = json.loads(create_route.calls[0].request.content)
        assert body["channel"] == "voice"

    @respx.mock
    def test_persona_and_model_passed_through(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        create_route = _mock_agent_bridge_create_session(respx_mock)
        _mock_volc_start_voice_chat_success(respx_mock)

        client.post(
            "/voice/calls",
            json={"persona": "linus", "model": "deepseek/deepseek-v4-flash"},
        )
        body = json.loads(create_route.calls[0].request.content)
        assert body["persona"] == "linus"
        assert body["model"] == "deepseek/deepseek-v4-flash"


class TestAC6ChannelSwitch:
    @respx.mock
    def test_existing_session_upgrade_calls_switch_channel(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        switch_route = _mock_agent_bridge_switch_channel(respx_mock, "existing-sess-1")
        _mock_volc_start_voice_chat_success(respx_mock)

        client.post("/voice/calls", json={"session_id": "existing-sess-1"})
        assert switch_route.called
        body = json.loads(switch_route.calls[0].request.content)
        assert body["channel"] == "voice"

    @respx.mock
    def test_stop_downgrades_back_to_text(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        _mock_agent_bridge_create_session(respx_mock, session_id="sess-stop-1")
        _mock_volc_start_voice_chat_success(respx_mock)
        _mock_volc_stop_voice_chat_success(respx_mock)
        downgrade_route = respx_mock.post(
            "http://test-agent-bridge/v1/sessions/sess-stop-1/channel"
        ).mock(return_value=httpx.Response(200, json={}))
        _mock_dialog_status(respx_mock, "sess-stop-1")
        _mock_voice_cleanup(respx_mock, "sess-stop-1")

        call_id = client.post("/voice/calls", json={}).json()["call_id"]
        client.post(f"/voice/calls/{call_id}/stop")
        assert downgrade_route.called
        body = json.loads(downgrade_route.calls[0].request.content)
        assert body["channel"] == "text"

    @respx.mock
    def test_stop_deletes_empty_session_created_by_voice_bridge(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        _mock_agent_bridge_create_session(respx_mock, session_id="sess-empty-1")
        _mock_volc_start_voice_chat_success(respx_mock)
        _mock_volc_stop_voice_chat_success(respx_mock)
        respx_mock.post("http://test-agent-bridge/v1/sessions/sess-empty-1/channel").mock(
            return_value=httpx.Response(200, json={})
        )
        _mock_dialog_status(respx_mock, "sess-empty-1")
        delete_route = _mock_voice_cleanup(respx_mock, "sess-empty-1")

        call_id = client.post("/voice/calls", json={}).json()["call_id"]
        resp = client.post(f"/voice/calls/{call_id}/stop")

        assert resp.status_code == 200
        assert delete_route.called
        assert json.loads(delete_route.calls[0].request.content) == {
            "operation_id": call_id,
            "creation_identity": "295a3ea6-dee8-4588-8eca-4c6946cbda48",
        }

    @respx.mock
    def test_stop_keeps_session_from_older_bridge(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        _mock_agent_bridge_create_session(respx_mock, supports_cleanup=False)
        _mock_agent_bridge_switch_channel(respx_mock, "sess-test-1")
        call = client.post("/voice/calls", json={"defer_start": True}).json()
        response = client.post(f"/voice/calls/{call['call_id']}/stop")
        assert response.status_code == 200
        assert [item.request.method for item in respx_mock.calls] == ["POST", "POST"]

    @pytest.mark.parametrize("status_readable", [True, False])
    @respx.mock
    def test_stop_keeps_session_if_cleanup_cannot_be_verified(
        self, client: TestClient, respx_mock: respx.MockRouter, status_readable: bool
    ) -> None:
        _mock_agent_bridge_create_session(respx_mock)
        _mock_agent_bridge_switch_channel(respx_mock, "sess-test-1")
        base = "http://test-agent-bridge/v1/sessions/sess-test-1"
        if status_readable:
            _mock_dialog_status(respx_mock, "sess-test-1")
            # An older Bridge may take over after the call already received its identity.
            respx_mock.post(f"{base}/cleanup-empty-voice").mock(return_value=httpx.Response(404))
        else:
            respx_mock.get(f"{base}/dialog-status").mock(return_value=httpx.Response(503))
        call = client.post("/voice/calls", json={"defer_start": True}).json()
        response = client.post(f"/voice/calls/{call['call_id']}/stop")
        assert response.status_code == 200
        assert all(item.request.method != "DELETE" for item in respx_mock.calls)

    @respx.mock
    def test_stop_keeps_created_session_after_dialog_messages(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        _mock_agent_bridge_create_session(respx_mock, session_id="sess-dialog-1")
        _mock_volc_start_voice_chat_success(respx_mock)
        _mock_volc_stop_voice_chat_success(respx_mock)
        respx_mock.post("http://test-agent-bridge/v1/sessions/sess-dialog-1/channel").mock(
            return_value=httpx.Response(200, json={})
        )
        _mock_dialog_status(respx_mock, "sess-dialog-1", has_dialog=True)

        call_id = client.post("/voice/calls", json={}).json()["call_id"]
        resp = client.post(f"/voice/calls/{call_id}/stop")

        assert resp.status_code == 200

    @respx.mock
    def test_stop_does_not_delete_existing_session(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        switch_route = respx_mock.post(
            "http://test-agent-bridge/v1/sessions/existing-sess-2/channel"
        ).mock(return_value=httpx.Response(200, json={}))
        _mock_volc_start_voice_chat_success(respx_mock)
        _mock_volc_stop_voice_chat_success(respx_mock)

        call_id = client.post("/voice/calls", json={"session_id": "existing-sess-2"}).json()[
            "call_id"
        ]
        resp = client.post(f"/voice/calls/{call_id}/stop")

        assert resp.status_code == 200
        assert switch_route.call_count == 2


# ----------------------------------------------------------------------------
# AC-7: 跨进程错误兜底
# ----------------------------------------------------------------------------


class TestAC7ErrorFallback:
    @respx.mock
    def test_volc_rate_limit_returns_503_with_user_message(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        _mock_agent_bridge_create_session(respx_mock)
        respx_mock.post(
            "https://rtc.volcengineapi.com/?Action=StartVoiceChat&Version=2024-12-01"
        ).mock(
            return_value=httpx.Response(
                429,
                json={"ResponseMetadata": {"Error": {"Code": "Throttled"}}},
            )
        )

        resp = client.post("/voice/calls", json={})
        assert resp.status_code == 503
        body = resp.json()
        assert body["detail"]["error"] == "volc_rate_limited"
        assert "Throttled" not in body["detail"]["message"]
        assert "繁忙" in body["detail"]["message"]

    @respx.mock
    def test_volc_auth_error_returns_502_with_user_message(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        _mock_agent_bridge_create_session(respx_mock)
        respx_mock.post(
            "https://rtc.volcengineapi.com/?Action=StartVoiceChat&Version=2024-12-01"
        ).mock(
            return_value=httpx.Response(
                403,
                json={"ResponseMetadata": {"Error": {"Code": "InvalidSecret"}}},
            )
        )

        resp = client.post("/voice/calls", json={})
        assert resp.status_code == 502
        body = resp.json()
        assert body["detail"]["error"] == "volc_auth_failed"
        # 不暴露技术细节
        assert "InvalidSecret" not in body["detail"]["message"]
        assert "AKLT" not in body["detail"]["message"]

    @respx.mock
    def test_agent_bridge_unreachable_returns_502(
        self, client: TestClient, respx_mock: respx.MockRouter
    ) -> None:
        # 固定连接失败，不依赖测试机器的真实 DNS 或代理。
        respx_mock.post("http://test-agent-bridge/v1/sessions").mock(
            side_effect=httpx.ConnectError("fixture connection failure")
        )
        resp = client.post("/voice/calls", json={})
        assert resp.status_code == 502
        body = resp.json()
        assert body["detail"]["error"] in (
            "agent_bridge_unreachable",
            "session_bind_failed",
        )
