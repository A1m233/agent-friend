from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from voice_bridge.assembly import VoiceBridgeRuntime
from voice_bridge.calls import CallBinding, CallRegistry, CallState
from voice_bridge.calls import registry as call_registry
from voice_bridge.lifecycle import VoiceLifecycleController, register_lifecycle_routes


def make_client(registry: CallRegistry, shutdown: list[str]) -> TestClient:
    app = FastAPI()
    runtime = cast(VoiceBridgeRuntime, SimpleNamespace(call_registry=registry))
    controller = VoiceLifecycleController(
        runtime,
        token="secret-token",
        shutdown_callback=lambda: shutdown.append("called"),
    )
    register_lifecycle_routes(app, controller)
    return TestClient(app)


def binding(call_id: str, state: CallState) -> CallBinding:
    item = CallBinding(
        call_id=call_id,
        session_id="session",
        state="active",
        started_at=CallRegistry.now(),
        room_id="room",
        bot_user_id="bot",
        target_user_id="user",
    )
    return replace(item, state=state)


def test_voice_lifecycle_requires_token() -> None:
    client = make_client(CallRegistry(), [])
    assert client.get("/internal/lifecycle/readiness").status_code == 401


def test_pending_and_active_calls_block_shutdown() -> None:
    for state in ("pending", "active"):
        registry = CallRegistry()
        registry.bind(binding(state, state))
        shutdown: list[str] = []
        client = make_client(registry, shutdown)
        response = client.post(
            "/internal/lifecycle/shutdown",
            headers={"X-Agent-Friend-Lifecycle-Token": "secret-token"},
        )
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "voice_activity_blocked"
        assert shutdown == []


def test_inactive_calls_allow_shutdown() -> None:
    registry = CallRegistry()
    registry.bind(binding("stopped", "stopped"))
    registry.bind(binding("error", "error"))
    shutdown: list[str] = []
    client = make_client(registry, shutdown)
    response = client.post(
        "/internal/lifecycle/shutdown",
        headers={"X-Agent-Friend-Lifecycle-Token": "secret-token"},
    )
    assert response.status_code == 200
    assert shutdown == ["called"]


def test_voice_startup_identity_and_stop_before_dial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_FRIEND_BRIDGE_SUPERVISOR_GENERATION", "5")
    registry = CallRegistry()
    client = make_client(registry, [])
    headers = {"X-Agent-Friend-Lifecycle-Token": "secret-token"}
    url = "/internal/lifecycle/readiness"
    ready = client.get(url, headers=headers).json()
    assert ready["supervisorGeneration"] == 5
    assert ready["voiceInstanceId"] and ready["supportsTargetedCalls"] is True
    assert client.post("/internal/lifecycle/quiesce", headers=headers).status_code == 200
    later = client.get(url, headers=headers).json()
    assert later["voiceInstanceId"] == ready["voiceInstanceId"]
    assert later["accepting"] is False
    assert not registry.reserve_dial("after-stop")


@pytest.fixture
def update_client(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[CallRegistry, TestClient, dict[str, object]]:
    monkeypatch.setenv("AGENT_FRIEND_BRIDGE_SUPERVISOR_GENERATION", "3")
    registry = CallRegistry()
    client = make_client(registry, [])
    client.headers["X-Agent-Friend-Lifecycle-Token"] = "secret-token"
    return (
        registry,
        client,
        {
            "instanceId": registry.instance_id,
            "bootGeneration": 3,
            "attemptId": "a1",
            "automatic": True,
        },
    )


UPDATE = "/internal/lifecycle/update"


def test_update_control_requires_owner_and_current_instance(
    update_client: tuple[CallRegistry, TestClient, dict[str, object]],
) -> None:
    registry, client, body = update_client
    url = f"{UPDATE}/prepare"
    bad = {"X-Agent-Friend-Lifecycle-Token": "wrong"}
    assert client.post(url, json=body, headers=bad).status_code == 401
    for stale in ({"instanceId": "previous"}, {"bootGeneration": 2}):
        assert client.post(url, json=body | stale).status_code == 409
    for invalid in ({"attemptId": " "}, {"automatic": 0}, {"bootGeneration": "3"}, {"extra": 1}):
        assert client.post(url, json=body | invalid).status_code == 422
    assert client.post(f"{UPDATE}/probe", json=body).json() == {"ready": True, "reason": None}
    assert registry.reserve_dial("still-open")


def test_update_blocks_during_dial_pending_active_and_hangup(
    update_client: tuple[CallRegistry, TestClient, dict[str, object]],
) -> None:
    registry, client, body = update_client

    def assert_busy() -> None:
        for action in ("probe", "prepare"):
            assert client.post(f"{UPDATE}/{action}", json=body).json() == {
                "ready": False,
                "reason": "voice_activity_blocked",
            }

    assert registry.reserve_dial("call")
    assert_busy()
    registry.bind(binding("call", "pending"))
    assert_busy()
    registry.update_state("call", "active")
    assert_busy()
    registry.begin_stop("call")
    assert_busy()
    registry.update_state("call", "stopped")
    assert client.post(f"{UPDATE}/prepare", json=body).json()["ready"]


def test_update_recheck_invalidated_by_dial_then_allows_new_calls(
    update_client: tuple[CallRegistry, TestClient, dict[str, object]],
) -> None:
    registry, client, body = update_client
    assert client.post(f"{UPDATE}/prepare", json=body).json()["ready"]
    assert not registry.reserve_dial("in-preparation")
    assert not client.post(f"{UPDATE}/recheck", json=body).json()["ready"]
    assert client.post(f"{UPDATE}/prepare", json=body).status_code == 409
    assert registry.reserve_dial("after-abort")


def test_update_release_only_by_current_attempt_and_cannot_reverse_shutdown(
    update_client: tuple[CallRegistry, TestClient, dict[str, object]],
) -> None:
    registry, client, body = update_client
    assert client.post(f"{UPDATE}/prepare", json=body).json()["ready"]
    for wrong in ({"attemptId": "other"}, {"automatic": False}):
        assert client.post(f"{UPDATE}/release", json=body | wrong).status_code == 409
    assert client.post(f"{UPDATE}/recheck", json=body).json()["ready"]
    assert client.post(f"{UPDATE}/release", json=body).json()["ready"]
    assert registry.reserve_dial("after-release")
    registry.release_dial("after-release")
    other = body | {"attemptId": "a2", "automatic": False}
    assert client.post(f"{UPDATE}/prepare", json=other).json()["ready"]
    assert client.post(f"{UPDATE}/release", json=body).status_code == 409
    assert client.post("/internal/lifecycle/quiesce").is_success
    assert client.post(f"{UPDATE}/release", json=other).status_code == 409
    assert not registry.reserve_dial("still-closed")


def test_update_reservation_expires_without_renewal_or_cleanup_callback(
    update_client: tuple[CallRegistry, TestClient, dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, client, body = update_client
    now = 100.0
    monkeypatch.setattr(call_registry, "monotonic", lambda: now)
    assert client.post(f"{UPDATE}/prepare", json=body).json()["ready"]
    now += 29
    assert client.post(f"{UPDATE}/prepare", json=body).json()["ready"]
    assert client.post(f"{UPDATE}/recheck", json=body).json()["ready"]
    now += 1
    assert registry.reserve_dial("expiry")
    registry.release_dial("expiry")
    for action in ("recheck", "release", "prepare"):
        assert client.post(f"{UPDATE}/{action}", json=body).status_code == 409
