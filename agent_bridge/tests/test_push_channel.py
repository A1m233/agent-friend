"""014 单测：``/push/subscribe`` 长 SSE 通道结构性验证 + 边界。

覆盖 docs/requirements/014-engine-main-loop-and-bridge-push/design.md §8.4 +
requirement.md AC-7（结构层 + 边界）：bridge push 端点路由正确挂载、按 kind
过滤、agent_runtime=None 时 503、kinds=空 时 400、Content-Type 是
``text/event-stream``。

退出回归使用本机临时端口和真实 Uvicorn，保留读端连接直到服务自行退出。
"""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
import uvicorn
from agent.runtime import AgentRuntime
from agent_bridge.app import create_app_with_runtime
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.lifecycle import BridgeLifecycleController, register_lifecycle_routes
from agent_bridge.push import register_routes as register_push
from agent_bridge.routes.runs import register_routes as register_runs
from agent_bridge.settings import BridgeSettings
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent import (
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    SessionManager,
    make_default_registry,
)

if TYPE_CHECKING:
    from llm_providers import LLMClient, ModelRuntimeConfig


# ----- fixtures -----


def _build_runtime(tmp_path: Path, *, with_agent_runtime: bool) -> BridgeRuntime:
    settings = BridgeSettings(
        sessions_dir=tmp_path / "sessions",
        memory_enabled=False,
    )
    persistent_store = JsonlSessionStore(settings.sessions_dir)
    catalog = PersonaCatalog()
    tool_registry = make_default_registry()

    def _llm_factory(model: ModelRuntimeConfig) -> LLMClient:
        from llm_providers import LLMClient, ProviderSpec

        return LLMClient(ProviderSpec(model=model.model_id, api_key="sk-test"))

    def _prompt_factory(persona_id: str) -> MarkdownPromptBuilder:
        return MarkdownPromptBuilder(persona_id=persona_id)

    persistent_session_manager = SessionManager(
        store=persistent_store,
        llm_client_factory=_llm_factory,
        prompt_builder_factory=_prompt_factory,
        context_manager_factory=NaiveContextManager,
        tool_registry=tool_registry,
    )

    agent_runtime: AgentRuntime | None = None
    if with_agent_runtime:
        agent_runtime = AgentRuntime(
            conversation_factory=lambda sid: cast(Conversation, None),
        )

    return BridgeRuntime(
        settings=settings,
        persistent_store=persistent_store,
        transient_store=persistent_store,
        persistent_session_manager=persistent_session_manager,
        catalog=catalog,
        tool_registry=tool_registry,
        prompt_builder_factory=_prompt_factory,
        default_persona=catalog.find_by_name("default").name,
        default_model="deepseek/deepseek-chat",
        agent_runtime=agent_runtime,
    )


@pytest.fixture
def runtime(tmp_path: Path) -> BridgeRuntime:
    return _build_runtime(tmp_path, with_agent_runtime=True)


@pytest.mark.parametrize("open_views", [0, 2])
async def test_uvicorn_exits_with_a_push_client_that_never_disconnects(
    runtime: BridgeRuntime, open_views: int
) -> None:
    app = FastAPI()
    server = uvicorn.Server(
        uvicorn.Config(app, log_config=None, access_log=False, lifespan="off", ws="none")
    )
    controller = BridgeLifecycleController(
        runtime, token="fixture", shutdown_callback=lambda: setattr(server, "should_exit", True)
    )
    app.state.lifecycle_controller = controller
    register_lifecycle_routes(app, controller)
    register_push(app, runtime)
    register_runs(app, runtime)
    engine = runtime.agent_runtime
    assert engine is not None
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        host, port = sock.getsockname()
        clients: list[asyncio.StreamWriter] = []
        engine.start()
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("server stopped before startup")
                    await asyncio.sleep(0.01)
                push, writer = await asyncio.open_connection(host, port)
                clients.append(writer)
                writer.write(b"GET /push/subscribe HTTP/1.1\r\nHost: localhost\r\n\r\n")
                await writer.drain()
                await push.readuntil(b"heartbeat")
                views = []
                for _ in range(open_views):
                    view, pin = await asyncio.open_connection(host, port)
                    clients.append(pin)
                    pin.write(b"GET /v1/sessions/room/usage HTTP/1.1\r\nHost: localhost\r\n\r\n")
                    await pin.drain()
                    await view.readuntil(b"data: ready\n\n")
                    views.append(view)
                assert len(runtime.session_residency._users.get("room", ())) == open_views
                reply, control = await asyncio.open_connection(host, port)
                clients.append(control)
                control.write(
                    b"POST /internal/lifecycle/shutdown HTTP/1.1\r\nHost: localhost\r\n"
                    b"X-Agent-Friend-Lifecycle-Token: fixture\r\nContent-Type: application/json\r\n"
                    b"Connection: close\r\nContent-Length: 2\r\n\r\n{}"
                )
                await control.drain()
                response = await reply.read()
                assert b"200 OK" in response and b"shutting_down" in response
                # Leave the stream open and unread while the server finishes.
                await asyncio.shield(task)
                assert engine.listeners.subscriber_count() == 0
                assert "room" not in runtime.session_residency._users
                for view in views:
                    assert (await view.read()).endswith(b"0\r\n\r\n")
                assert (await push.read()).endswith(b"0\r\n\r\n")
        finally:
            for client in clients:
                client.close()
            server.should_exit = True
            await asyncio.wait_for(task, 3)
            engine.stop()
            runtime.persistent_session_manager.close()


# ===== 边界：no agent_runtime / 空 kinds =====


def test_push_subscribe_503_when_no_agent_runtime(tmp_path: Path) -> None:
    """agent_runtime=None → 503（bridge 当前不接受 push 订阅）。"""
    rt = _build_runtime(tmp_path, with_agent_runtime=False)
    app = create_app_with_runtime(rt)
    client = TestClient(app)
    resp = client.get("/push/subscribe?kinds=agent_turn")
    assert resp.status_code == 503


def test_push_subscribe_400_when_kinds_empty(runtime: BridgeRuntime) -> None:
    """kinds=空字符串 → 400（订阅必须至少一种 envelope kind）。"""
    app = create_app_with_runtime(runtime)
    client = TestClient(app)
    resp = client.get("/push/subscribe?kinds=")
    assert resp.status_code == 400


# ===== Encoder：encode_envelope_sse 输出格式正确 =====


async def test_directory_progress_is_opt_in_and_separate_from_details(
    runtime: BridgeRuntime,
) -> None:
    import json

    from agent.runtime import Subscriber
    from agent.sessions.changes import SessionChange
    from agent_bridge.push.protocol import encode_envelope_sse

    engine = runtime.agent_runtime
    assert engine is not None
    registry = engine.listeners
    loop = asyncio.get_running_loop()
    old = Subscriber(loop=loop, accept_kinds=frozenset({"session_changed"}))
    modern = Subscriber(loop=loop, accept_kinds=old.accept_kinds | {"session_directory_changed"})
    registry.register(old)
    registry.register(modern)
    try:
        await asyncio.to_thread(registry.publish_session_directory_changed, "epoch:97")
        registry.publish_session_change(SessionChange("target", 42, "content"))
        hint = await asyncio.wait_for(modern.queue.get(), timeout=1)
        sent = json.loads(encode_envelope_sse(hint).split(b"data: ", 1)[1])
        assert sent["kind"] == "session_directory_changed"
        assert sent["seq"] == 1
        assert sent["runtime_instance_id"] == engine.runtime_identity.bridge_instance_id
        assert sent["watermark"] == "epoch:97"
        assert sent["session_id"] == "" and sent["events"] == []
        assert sent["revision"] is None
        for subscriber, seq in ((old, 1), (modern, 2)):
            detail = await asyncio.wait_for(subscriber.queue.get(), timeout=1)
            assert detail.kind == "session_changed"
            assert detail.seq == seq
            assert detail.session_id == "target" and detail.revision == 42
            assert b'"watermark"' not in encode_envelope_sse(detail)
            assert subscriber.queue.empty()
    finally:
        registry.unregister(old.id)
        registry.unregister(modern.id)


def test_encode_envelope_sse_format() -> None:
    """encode_envelope_sse 输出 ``event: push\\ndata: {json}\\n\\n`` 标准 SSE 形态。"""
    import json

    from agent.runtime import PushEnvelope
    from agent_bridge.push.protocol import encode_envelope_sse

    env = PushEnvelope(
        kind="agent_turn",
        session_id="s-1",
        seq=3,
        source_kind="cron:bedtime",
        events=[{"type": "text_delta", "text": "hi"}],
    )
    raw = encode_envelope_sse(env)
    text = raw.decode()
    assert text.startswith("event: push\ndata: ")
    assert text.endswith("\n\n")

    # 提取 data 行 JSON 解析
    data_line = text.split("\n")[1]
    assert data_line.startswith("data: ")
    payload = json.loads(data_line[6:])
    assert payload["kind"] == "agent_turn"
    assert payload["session_id"] == "s-1"
    assert payload["seq"] == 3
    assert payload["source_kind"] == "cron:bedtime"
    assert payload["events"] == [{"type": "text_delta", "text": "hi"}]


def test_encode_envelope_sse_handles_unicode() -> None:
    """中文 / unicode 不被 escape 成 \\uXXXX——ensure_ascii=False。"""
    from agent.runtime import PushEnvelope
    from agent_bridge.push.protocol import encode_envelope_sse

    env = PushEnvelope(
        kind="agent_turn",
        session_id="s",
        seq=1,
        source_kind="cron:bedtime",
        events=[{"type": "text_delta", "text": "该睡了"}],
    )
    raw = encode_envelope_sse(env)
    assert "该睡了".encode() in raw


def test_encode_run_changed_envelope_serializes_snapshot_datetimes() -> None:
    import json
    from datetime import UTC, datetime

    from agent.runtime import PushEnvelope, RunSnapshot, RunStatus
    from agent_bridge.push.protocol import encode_envelope_sse

    snapshot = RunSnapshot(
        run_id="r1",
        session_id="s1",
        status=RunStatus.RUNNING,
        outcome=None,
        reason_code="",
        channel="text",
        origin="ag_ui",
        control_scope="desktop_text",
        created_at=datetime(2026, 7, 25, tzinfo=UTC),
        started_at=datetime(2026, 7, 25, 0, 0, 1, tzinfo=UTC),
        finished_at=None,
        version=2,
    )
    raw = encode_envelope_sse(
        PushEnvelope(
            kind="run_changed",
            session_id="s1",
            seq=1,
            source_kind=None,
            events=[],
            run=snapshot,
        )
    )
    payload = json.loads(raw.decode().splitlines()[1][6:])
    assert payload["run"]["run_id"] == "r1"
    assert payload["run"]["started_at"] == "2026-07-25T00:00:01+00:00"


# ===== 端点已挂载 / health 通 =====


def test_push_subscribe_route_registered(runtime: BridgeRuntime) -> None:
    """``/push/subscribe`` 路由确实挂载到 app（用 OPTIONS 探，避免触发流式逻辑）。"""
    app = create_app_with_runtime(runtime)
    paths = [r.path for r in app.routes if hasattr(r, "path")]
    assert "/push/subscribe" in paths


def test_health_endpoint_still_works(runtime: BridgeRuntime) -> None:
    """sanity：装上 push router 不破坏 health 端点。"""
    app = create_app_with_runtime(runtime)
    client = TestClient(app)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
