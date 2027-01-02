"""Real input receipts and terminal journal, fake model and native updater."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import httpx
import pytest
from agent.product_info import ProductInfoService
from agent.product_info.releases import REPOSITORY_URL, GitHubProductReleases
from agent.runtime import RunOutcome
from agent.runtime.listeners import Subscriber
from agent.session_requests.user_input import UserInput
from agent.sessions.errors import SessionHistoryChanged
from agent.sessions.reading import SessionRead
from agent.sessions.steering import received_user_input
from agent.tools import ToolRegistry
from agent.tools.builtin.product_info import GetProductInfoTool
from agent_bridge.app_updates.protocol import Completion, Snapshot
from agent_bridge.app_updates.relay import AppUpdateRelay
from agent_bridge.app_updates.routes import register_routes
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.lifecycle import BridgeLifecycleController
from agent_bridge.protocols.im.event import InboundEvent
from agent_bridge.protocols.im.router import IMRouter
from agent_bridge.protocols.im.state import IMBindingKey, IMStateStore
from agent_bridge.session_bridge import PersistentBootstrap, SessionBridge
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_human_input import make_runtime
from test_im_reply_recovery import _bridge, _delta, _join, _provider, _start

from agent import make_default_registry
from llm_providers import (
    LanguageModel,
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
)

OWNER = {"X-Agent-Friend-Lifecycle-Token": "native"}
ROOT = "/internal/app-updates"
ARGS: dict[str, Any] = {
    "action": "install",
    "__agent_friend_current_session_id": "room",
    "__agent_friend_run_id": "run",
    "__agent_friend_tool_call_id": "call",
    "__agent_friend_user_event_id": "message",
    "__agent_friend_interaction_surface": "desktop_chat",
    "__agent_friend_user_initiated": True,
}


def snapshot(revision: int = 1, **fields: Any) -> Snapshot:
    return Snapshot.model_validate(
        {
            "revision": revision,
            "currentVersion": "1.0.0",
            "supported": True,
            "phase": "available",
            "targetVersion": "1.1.0",
            "downloaded": 0,
            "notes": "Ready",
            "autoUpdate": False,
            "notify": True,
            "events": [{"kind": "available", "version": "1.1.0", "notes": "Ready"}],
            **fields,
        }
    )


def active(
    revision: int = 2, *, task_id: str = "a" * 32, state: str = "awaiting_reply", **fields: Any
) -> Snapshot:
    return snapshot(
        revision,
        manualPending=True,
        manualRequest={"id": task_id, "version": "1.1.0", "state": state},
        **fields,
    )


@pytest.fixture
def running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[BridgeRuntime, threading.Event, threading.Event, threading.Event]]:
    started, finish, terminal, notified = (threading.Event() for _ in range(4))

    class Model:
        context_window = 128_000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            started.set()
            assert finish.wait(10)
            yield LLMTextDelta(text="ok")
            yield LLMTurnDone(stop_reason="end_turn")

    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, Model()))
    runtime = replace(runtime, runtime_identity=engine.runtime_identity)
    manager.create("default", runtime.default_model, session_id="room")
    service = SessionRequestService(runtime)
    service.add_terminal_listener(lambda *_: terminal.set())
    monkeypatch.setattr(engine.listeners, "publish_app_update_request", notified.set)
    engine.start()
    try:
        service.receive_human(
            boot=PersistentBootstrap(
                thread_id="room",
                new_user_input="update",
                default_persona="default",
                default_model=runtime.default_model,
            ),
            run_id="run",
            user_event_id="message",
        )
        assert started.wait(5)
        yield runtime, finish, terminal, notified
    finally:
        finish.set()
        engine.stop()
        manager.close()


Running = tuple[BridgeRuntime, threading.Event, threading.Event, threading.Event]


def test_installed_notes_are_local_identity_only_and_share_the_product_cache(
    running: Running, tmp_path: Path
) -> None:
    runtime, *_ = running
    current = {
        "profile_id": "production",
        "distribution": "ordinary",
        "build_mode": "formal",
        "dirty": False,
        "version": "0.5.0",
        "build_id": "current",
    }
    facts = {
        "history_status": "known",
        "previous": {**current, "version": "0.4.7", "build_id": "old"},
        "current": current,
    }
    requests = []

    def network(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.extensions["timeout"]["read"] <= 5
        return httpx.Response(
            200,
            json=[
                {
                    "id": index,
                    "tag_name": f"v{version}",
                    "draft": False,
                    "prerelease": False,
                    "html_url": f"{REPOSITORY_URL}/releases/tag/v{version}",
                    "body": body,
                }
                for index, (version, body) in enumerate(
                    [
                        ("0.4.7", "上次发布"),
                        (
                            "0.5.0",
                            "<!-- af:users:start -->\r\n## 从 0.4.7 升级到 0.5.0\r\n\r\n"
                            "可以在设置里更新。\r\n\r\n- 详细操作。\r\n<!-- af:users:end -->"
                            "\r\n<details>安装包校验与技术信息</details>",
                        ),
                        ("0.5.1", "尚未安装"),
                    ],
                    1,
                )
            ],
        )

    service = ProductInfoService(
        cache_path=tmp_path / "releases.json",
        facts=lambda: facts,
        client=GitHubProductReleases(transport=httpx.MockTransport(network)),
    )
    runtime = replace(runtime, tool_registry=ToolRegistry([GetProductInfoTool(service)]))
    app = FastAPI()
    register_routes(app, BridgeLifecycleController(runtime, token="native"))
    route = ROOT + "/installed-notes"
    identity = {"instanceId": runtime.runtime_identity.bridge_instance_id}
    with TestClient(app) as client:
        assert client.post(route, json=identity).status_code == 401
        assert client.post(route, headers=OWNER, json={"instanceId": "old"}).status_code == 409
        assert (
            client.post(route, headers=OWNER, json={**identity, "version": "0.5.1"}).status_code
            == 422
        )
        assert not requests
        assert client.post(route, headers=OWNER, json=identity).json() == {
            "result": {
                "fromVersion": "0.4.7",
                "version": "0.5.0",
                "buildId": "current",
                "notes": "可以在设置里更新。",
                "complete": True,
            }
        }
        assert service.query("changes")["changelog"]["source"] == "cache"
        facts["history_status"] = "unknown"
        assert client.post(route, headers=OWNER, json=identity).json() == {"result": None}
        assert len(requests) == 1


def test_internal_routes_authenticate_instance_revision_and_snapshot_shape(
    running: Running,
) -> None:
    runtime, *_ = running
    delivery = Mock()
    runtime = replace(runtime, session_delivery=delivery)
    app = FastAPI()
    controller = BridgeLifecycleController(runtime, token="native")
    register_routes(app, controller)
    identity = {"instanceId": runtime.runtime_identity.bridge_instance_id}
    with TestClient(app) as client:
        claim = ROOT + "/claim"
        assert client.post(claim, json=identity).status_code == 401
        assert client.post(claim, headers=OWNER, json={"instanceId": "old"}).status_code == 409
        assert client.post(claim, headers=OWNER, json=identity).json() == {"request": None}
        assert (
            client.post(
                ROOT + "/complete",
                headers=OWNER,
                json={**identity, "id": "fake", "snapshot": snapshot().model_dump()},
            ).status_code
            == 409
        )
        body = snapshot().model_dump()
        for invalid in ({"urlOverride": "fake"}, {"notify": 1}, {"phase": "invalid"}):
            assert (
                client.post(
                    ROOT + "/snapshot",
                    headers=OWNER,
                    json={**identity, "snapshot": {**body, **invalid}},
                ).status_code
                == 422
            )
        for update in (snapshot(2), snapshot(1), snapshot(2), snapshot(3, notify=False, events=[])):
            assert client.post(
                ROOT + "/snapshot",
                headers=OWNER,
                json={**identity, "snapshot": update.model_dump()},
            ).json() == {"ok": True}
        assert [c.args[0]["revision"] for c in delivery.sync_update_events.call_args_list] == [2, 3]
        assert delivery.sync_update_events.call_args.args[0]["notify"] is False


def test_install_requires_durable_reply_and_single_claim(running: Running) -> None:
    runtime, finish, terminal, notified = running
    relay = AppUpdateRelay(runtime)
    relay.sync(snapshot())
    with ThreadPoolExecutor() as pool:
        result = pool.submit(relay.invoke, ARGS)
        assert notified.wait(2)
        command = relay.claim()
        assert command is not None
        key = command["id"]
        assert command == {"id": key, "action": "install", "targetVersion": "1.1.0"}
        assert relay.claim() is None
        assert relay.install_status(key) == {"status": "waiting"}
        ack = Completion(
            instanceId=runtime.runtime_identity.bridge_instance_id, id=key, snapshot=active()
        )
        assert relay.complete(ack) and relay.complete(ack)
        assert result.result(timeout=2)["status"] == "accepted"
        assert relay.install_status(key) == {"status": "waiting"}
        notified.clear()
        duplicate = pool.submit(relay.invoke, {**ARGS, "__agent_friend_tool_call_id": "another"})
        assert notified.wait(2)
        status = relay.claim()
        assert status and status["action"] == "status"
        assert status["id"] != key
        assert relay.complete(ack.model_copy(update={"id": status["id"]}))
        assert duplicate.result(timeout=2)["snapshot"]["manualPending"]
        finish.set()
        assert terminal.wait(5)
        assert relay.install_status(key)["status"] == "ready"
        relay.sync(snapshot(3, targetVersion="1.2.0"))
        assert relay.install_status(key) == {"status": "cancelled"}
        relay.sync(snapshot(4))
        assert relay.install_status(key) == {"status": "cancelled"}
        replacement = AppUpdateRelay(runtime)
        replacement.sync(snapshot(5, phase="ready"))
        assert replacement.install_status(key) == {"status": "cancelled"}


def test_late_reply_cannot_start_a_new_install_window(
    running: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, finish, terminal, notified = running
    relay = AppUpdateRelay(runtime)
    relay.sync(snapshot())
    now = 0.0
    monkeypatch.setattr("agent_bridge.app_updates.relay.monotonic", lambda: now)
    with ThreadPoolExecutor() as pool:
        result = pool.submit(relay.invoke, ARGS)
        assert notified.wait(2)
        command = relay.claim()
        assert command is not None
        key = command["id"]
        ack = Completion(instanceId="host", id=key, snapshot=active())
        assert relay.complete(ack)
        assert result.result(timeout=2)["status"] == "accepted"
        now = 59.0
        assert relay.install_status(key) == {"status": "waiting"}
        now = 60.0
        finish.set()
        assert terminal.wait(5)
        assert relay.complete(ack)
        assert relay.install_status(key) == {"status": "cancelled", "reason": "reply_timeout"}


def test_transient_read_retries_do_not_replay_or_renew(
    running: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, finish, terminal, notified = running
    relay = AppUpdateRelay(runtime)
    relay.sync(snapshot())
    now = 100.0
    monkeypatch.setattr("agent_bridge.app_updates.relay.monotonic", lambda: now)
    reader = runtime.persistent_session_manager.reader
    original = reader.snapshot
    attempts = 0

    @contextmanager
    def contended(session_id: str) -> Iterator[SessionRead]:
        nonlocal attempts
        with original(session_id) as read:
            yield read
        attempts += 1
        # Advance immediately after reading, like a concurrent tool result append.
        if attempts in (1, 3, 5, 7):
            raise SessionHistoryChanged()

    with ThreadPoolExecutor() as pool:
        with monkeypatch.context() as patch:
            patch.setattr(reader, "snapshot", contended)
            result = pool.submit(relay.invoke, ARGS)
            assert notified.wait(2)
            command = relay.claim()
            assert command and attempts == 4
            key = command["id"]
            assert relay.complete(Completion(instanceId="host", id=key, snapshot=active()))
            assert result.result(timeout=2)["status"] == "accepted"
            assert relay.install_status(key) == {"status": "waiting"}
            assert attempts == 4
        finish.set()
        assert terminal.wait(5)
        monkeypatch.setattr(reader, "snapshot", contended)
        assert relay.install_status(key) == {"status": "waiting"}
        assert relay.install_status(key) == {"status": "ready", "remainingMs": 1_800_000}
        now += 80.0
        assert relay.install_status(key) == {"status": "waiting"}
        assert relay.install_status(key) == {"status": "ready", "remainingMs": 1_720_000}
        assert relay.claim() is None


@pytest.mark.parametrize("action", ["resume", "cancel"])
def test_control_cannot_target_a_replacement_even_with_the_same_version(
    running: Running, action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _, _, notified = running
    relay = AppUpdateRelay(runtime)
    args = {**ARGS, "action": action}
    relay.sync(snapshot())
    with pytest.raises(ValueError, match="app_update_stale_request"):
        relay.invoke(args)
    relay.sync(active(2, state="paused"))
    reader = runtime.persistent_session_manager.reader
    original = reader.snapshot

    @contextmanager
    def replaced_while_checking(session_id: str) -> Iterator[SessionRead]:
        with original(session_id) as read:
            yield read
        relay.sync(active(3, state="paused", task_id="b" * 32))

    with monkeypatch.context() as patch:
        patch.setattr(reader, "snapshot", replaced_while_checking)
        with pytest.raises(ValueError, match="app_update_stale_request"):
            relay.invoke(args)
        assert not notified.is_set()
    with ThreadPoolExecutor() as pool:
        result = pool.submit(relay.invoke, args)
        assert notified.wait(2)
        relay.sync(active(4, state="paused", task_id="c" * 32))
        assert relay.claim() is None
        with pytest.raises(ValueError, match="app_update_stale_request"):
            result.result(timeout=2)


def test_resume_waits_for_its_own_response_and_uses_host_task_identity(running: Running) -> None:
    runtime, finish, terminal, notified = running
    relay = AppUpdateRelay(runtime)
    args = {**ARGS, "action": "resume"}
    relay.sync(active(1, state="preparing"))
    with pytest.raises(ValueError, match="app_update_stale_request"):
        relay.invoke(args)
    relay.sync(active(2, state="paused"))
    with ThreadPoolExecutor() as pool:
        result = pool.submit(relay.invoke, args)
        assert notified.wait(2)
        command = relay.claim()
        assert command is not None
        key = command["id"]
        assert command == {
            "action": "resume",
            "id": key,
            "targetVersion": "1.1.0",
            "requestId": "a" * 32,
        }
        assert relay.complete(Completion(instanceId="host", id=key, snapshot=active(3)))
        response = result.result(timeout=2)
        assert response["status"] == "accepted"
        assert response["snapshot"]["manualRequest"] == {
            "state": "awaiting_reply",
            "reason": None,
            "version": "1.1.0",
        }
        assert relay.install_status(key) == {"status": "waiting"}
        finish.set()
        assert terminal.wait(5)
        assert relay.install_status(key)["status"] == "ready"
        relay.sync(active(4, task_id="f" * 32))
        assert relay.install_status(key) == {"status": "cancelled"}


def test_manual_install_prefetch_binds_newly_checked_target(running: Running) -> None:
    runtime, _, _, notified = running
    relay = AppUpdateRelay(runtime)
    relay.sync(snapshot(1, targetVersion=None, phase="idle"))
    with ThreadPoolExecutor() as pool:
        result = pool.submit(relay.invoke, ARGS)
        assert notified.wait(2)
        notified.clear()
        check = relay.claim()
        assert check and check["action"] == "check" and "targetVersion" not in check
        assert relay.complete(
            Completion(
                instanceId="host",
                id=check["id"],
                snapshot=snapshot(2, phase="checking", targetVersion=None),
            )
        )
        assert not notified.is_set()
        relay.sync(snapshot(3))
        assert notified.wait(2)
        command = relay.claim()
        assert command and command["targetVersion"] == "1.1.0"
        relay.cancel_run("room", "run")
        assert not relay.complete(
            Completion(instanceId="host", id=command["id"], snapshot=snapshot())
        )
        assert relay.install_status(command["id"]) == {"status": "cancelled"}
        with pytest.raises(ValueError, match="stale_request"):
            result.result(timeout=2)


def test_invalid_or_stale_source_never_reaches_host(running: Running) -> None:
    runtime, _, _, notified = running
    relay = AppUpdateRelay(runtime)
    relay.sync(snapshot())
    for extra in (
        {"__agent_friend_user_initiated": False},
        {"__agent_friend_user_event_id": "old"},
        {"__agent_friend_run_id": "fake"},
        {"__agent_friend_interaction_surface": "im:qq"},
        {"action": "set_notify", "enabled": 1},
        {"action": "install", "enabled": False},
        {"targetVersion": "2.0.0"},
        {"action": "other"},
    ):
        with pytest.raises(ValueError, match="app_update_"):
            relay.invoke({**ARGS, **extra})
    assert not notified.is_set()
    assert relay.claim() is None
    relay.close()
    with pytest.raises(ValueError, match="unavailable"):
        relay.invoke(ARGS)


@pytest.mark.parametrize("claimed", [False, True])
def test_lost_notification_or_receipt_never_replays(
    running: Running, monkeypatch: pytest.MonkeyPatch, claimed: bool
) -> None:
    runtime, _, _, notified = running
    relay = AppUpdateRelay(runtime)
    relay.sync(snapshot())
    now = 0.0
    monkeypatch.setattr("agent_bridge.app_updates.relay.monotonic", lambda: now)
    args = {**ARGS, "action": "set_notify", "enabled": False}
    with ThreadPoolExecutor() as pool:
        result = pool.submit(relay.invoke, args)
        assert notified.wait(2)
        if claimed:
            command = relay.claim()
            assert command and command["enabled"] is False
        now = 21
        relay.sync(snapshot(2))
        with pytest.raises(ValueError, match="result_unknown" if claimed else "timeout"):
            result.result(timeout=2)
        assert relay.claim() is None
        with pytest.raises(ValueError, match="stale_request"):
            relay.invoke(args)


def test_unresolved_input_pauses_an_acknowledged_install(running: Running) -> None:
    runtime, finish, terminal, notified = running
    relay = AppUpdateRelay(runtime)
    relay.sync(snapshot())
    with ThreadPoolExecutor() as pool:
        result = pool.submit(relay.invoke, ARGS)
        assert notified.wait(2)
        command = relay.claim()
        assert command
        key = command["id"]
        assert relay.complete(Completion(instanceId="host", id=key, snapshot=active()))
        assert result.result(timeout=2)["status"] == "accepted"
        assert relay.install_status(key) == {"status": "waiting"}
        finish.set()
        assert terminal.wait(5)
        assert relay.install_status(key)["status"] == "ready"
        runtime.persistent_session_manager.append_received_input(
            "room", received_user_input(UserInput("later", "wait"), "later-run")
        )
        pending = relay.install_status(key)
        assert pending["status"] == "paused" and pending["reason"] == "input_changed"
        assert 0 < int(pending["remainingMs"]) <= 1_800_000


async def test_qq_guard_covers_terminal_until_ledger_confirms_text(tmp_path: Path) -> None:
    store = IMStateStore(tmp_path / "bindings.json")
    binding = store.set_binding(IMBindingKey("qq", "bot", "c2c", "chat"), "room")
    router = IMRouter(_bridge(binding), "persona", "model", reply_db=tmp_path / "reply.db")
    _start(router, _provider(), binding)
    assert router.update_binding("room", "input", "qq|bot|c2c|chat|room") == binding
    assert router.update_binding("room", "input", "other") is None
    _delta(router, "ok")
    assert router.pending_for_update()
    router.on_runtime_terminal("room", "run", RunOutcome.COMPLETED)
    assert router.pending_for_update()
    await _join(router)
    await asyncio.sleep(0)
    assert not router.pending_for_update()
    assert router.update_reply_confirmed(binding, "run", "input", "segment")
    assert not router.update_reply_confirmed(binding, "run", "input", "other")
    assert router.update_binding("room", "input", "qq|bot|c2c|chat|room") is None


@pytest.mark.parametrize("via_qq", [True, False])
async def test_real_tool_to_native_round_trip(
    tmp_path: Path, via_qq: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    monkeypatch.setattr("agent_bridge.app_updates.relay.monotonic", lambda: now)
    calls: list[ModelRequest] = []
    response_started = threading.Event()
    allow_response = threading.Event()

    class Model:
        context_window = 128000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            calls.append(request)
            if len(calls) in (1, 3):
                yield LLMToolCallDelta(
                    index=0,
                    tool_call_id=f"native-{len(calls)}",
                    tool_name="manage_app_update",
                    args_json_delta='{"action":"install"}'
                    if len(calls) == 1
                    else '{"action":"status"}',
                )
                yield LLMTurnDone(stop_reason="tool_use")
            else:
                if len(calls) == 2:
                    response_started.set()
                    assert allow_response.wait(10)
                yield LLMTextDelta(text="ok")
                yield LLMTurnDone(stop_reason="end_turn")

    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, Model()))
    registry = make_default_registry(runtime.persistent_store)
    manager._tool_registry = registry
    runtime = replace(runtime, tool_registry=registry, runtime_identity=engine.runtime_identity)
    manager.create("default", runtime.default_model, session_id="room")
    service = SessionRequestService(runtime)
    router = IMRouter(
        SessionBridge(runtime),
        "default",
        runtime.default_model,
        request_service=service,
        reply_db=tmp_path / "replies.db",
    )
    service.add_output_listener(router.on_runtime_event)
    service.add_terminal_listener(router.on_runtime_terminal)
    terminal = threading.Event()
    service.add_terminal_listener(lambda *_: terminal.set())
    state = IMStateStore(tmp_path / "bindings.json", session_created_at=manager.reader.created_at)
    binding = state.set_binding(IMBindingKey("qq", "bot", "c2c", "chat"), "room")
    im = Mock(router=router, is_current=state.matches_binding)
    runtime = replace(runtime, im_runtime=im)
    app = FastAPI()
    controller = BridgeLifecycleController(runtime, token="native")
    register_routes(app, controller)
    subscriber = Subscriber(
        loop=asyncio.get_running_loop(), accept_kinds=frozenset({"app_update_requested"})
    )
    engine.listeners.register(subscriber)
    owner = runtime.runtime_identity.bridge_instance_id
    engine.start()
    try:
        with TestClient(app) as client:

            def post(path: str, **fields: Any) -> Any:
                reply = client.post(
                    f"{ROOT}/{path}", headers=OWNER, json={"instanceId": owner, **fields}
                )
                assert reply.status_code == 200, reply.text
                return reply.json()

            post("snapshot", snapshot=snapshot().model_dump())
            if via_qq:
                await router.handle_inbound(
                    "qq",
                    InboundEvent(
                        event_type="C2C_MESSAGE_CREATE",
                        chat_id="chat",
                        chat_scope="c2c",
                        user_id="chat",
                        message_id="incoming",
                        timestamp=datetime.now(UTC).isoformat(),
                        message_type=0,
                        content="update",
                    ),
                    _provider(),
                    session_id="room",
                    binding=binding,
                    binding_current=lambda: state.matches_binding(binding),
                    durable=True,
                )
            else:
                await asyncio.to_thread(
                    service.receive_human,
                    boot=PersistentBootstrap(
                        thread_id="room",
                        new_user_input="update",
                        default_persona="default",
                        default_model=runtime.default_model,
                    ),
                    run_id="run",
                    user_event_id="message",
                )
            hint = await asyncio.wait_for(subscriber.queue.get(), 5)
            assert hint.runtime_instance_id == owner
            assert hint.events == [] and hint.session_id == "" and hint.run_id is None
            command = post("claim")["request"]
            assert command and command["action"] == "install"
            key = command["id"]
            assert post("claim")["request"] is None
            ack = active(phase="waiting" if via_qq else "downloading").model_dump()
            post("complete", id=key, snapshot=ack)
            assert await asyncio.to_thread(response_started.wait, 5)
            # Poll while appending the first result. A running round is never proof
            # of delivery and must not contend for a changing journal snapshot.
            reader = manager.reader
            with monkeypatch.context() as patch:
                busy = Mock(side_effect=SessionHistoryChanged())
                patch.setattr(reader, "snapshot", busy)
                assert post("install-status", id=key) == {"status": "waiting"}
                busy.assert_not_called()
            allow_response.set()
            assert await asyncio.to_thread(terminal.wait, 5)
            await _join(router)
            await asyncio.sleep(0)
            with monkeypatch.context() as patch:
                patch.setattr(reader, "snapshot", Mock(side_effect=SessionHistoryChanged()))
                assert post("install-status", id=key) == {"status": "waiting"}
            if via_qq:
                with monkeypatch.context() as patch:
                    patch.setattr(router, "update_reply_confirmed", lambda *_: False)
                    assert post("install-status", id=key) == {"status": "waiting"}
                # Another conversation is still sending. Only this reply matters here.
                monkeypatch.setattr(router, "pending_for_update", lambda: True)
            now = 45.0
            if not via_qq:
                assert post("install-status", id=key) == {
                    "status": "ready",
                    "remainingMs": 1_800_000,
                }
                now += 8.0
            terminal.clear()
            await asyncio.to_thread(
                service.receive_human,
                boot=PersistentBootstrap(
                    thread_id="room",
                    new_user_input="progress?",
                    default_persona="default",
                    default_model=runtime.default_model,
                ),
                run_id="inquiry",
                user_event_id="progress",
            )
            await asyncio.wait_for(subscriber.queue.get(), 5)
            query = post("claim")["request"]
            assert query and query["action"] == "status"
            # For QQ, this is the first confirmation of the original delivery.
            # A new question can hold the restart past t=60, not reset its clock.
            assert post("install-status", id=key) == {
                "status": "waiting",
                "reason": "input_pending",
                "remainingMs": 1_800_000 if via_qq else 1_792_000,
            }
            # Pass the original 60 s reply limit, but keep the new 20 s call
            # alive. This delivery is part of the original 30 minute window.
            now = 63.0
            entered, release = threading.Event(), threading.Event()
            original = reader.snapshot

            @contextmanager
            def delayed(session_id: str) -> Iterator[SessionRead]:
                if not entered.is_set():
                    entered.set()
                    assert release.wait(10)
                with original(session_id) as read:
                    yield read

            with monkeypatch.context() as patch:
                patch.setattr(reader, "snapshot", delayed)
                poll = asyncio.create_task(asyncio.to_thread(post, "install-status", id=key))
                try:
                    assert await asyncio.to_thread(entered.wait, 5)
                    post(
                        "complete", id=query["id"], snapshot=active(3, state="waiting").model_dump()
                    )
                    assert await asyncio.to_thread(terminal.wait, 5)
                finally:
                    release.set()
                assert await poll == {
                    "status": "waiting",
                    "reason": "input_pending",
                    "remainingMs": 1_782_000,
                }
            assert post("install-status", id=key) == {"status": "ready", "remainingMs": 1_782_000}
            now = 1844.5
            post("complete", id=key, snapshot=ack)
            waiting = active(4, state="waiting", phase="waiting", reason="download_retry")
            post("snapshot", snapshot=waiting.model_dump())
            assert post("install-status", id=key) == {"status": "ready", "remainingMs": 500}
            post("snapshot", snapshot=active(5, state="preparing", phase="ready").model_dump())
            if via_qq:
                im.is_current = lambda _: False
                assert post("install-status", id=key) == {"status": "cancelled"}
            else:
                now += 0.5
                assert post("install-status", id=key) == {
                    "status": "cancelled",
                    "reason": "install_expired",
                }
            assert post("claim")["request"] is None
    finally:
        allow_response.set()
        controller.begin_exit()
        engine.stop()
        manager.close()
