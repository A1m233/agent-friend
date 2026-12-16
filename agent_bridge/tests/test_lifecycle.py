from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest
from agent.runtime import RunOutcome, RuntimeInstanceIdentity, RuntimeStartReason
from agent.runtime.scheduler import RuntimeActivitySnapshot, RuntimeDrainReport
from agent_bridge.app import _start_recovering_service, create_app_with_runtime
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.lifecycle import BridgeLifecycleController, register_lifecycle_routes
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_human_input import make_runtime

from llm_providers import LanguageModel, LLMStreamEvent, LLMTextDelta, LLMTurnDone, ModelRequest

OWNER = {"X-Agent-Friend-Lifecycle-Token": "secret-token"}
CONTROL = "/internal/lifecycle"


async def test_shutdown_during_recovery_never_starts_the_dispatcher() -> None:
    stopping = asyncio.Event()
    entered, release = threading.Event(), threading.Event()
    dispatching = threading.Event()

    def recover() -> None:
        entered.set()
        assert release.wait(5)

    task = asyncio.create_task(
        _start_recovering_service("test", recover, stopping, on_ready=dispatching.set)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        stopping.set()
    finally:
        release.set()
        await asyncio.wait_for(task, 5)
    assert not dispatching.is_set()


async def test_transient_startup_failure_completes_recovery_before_dispatch() -> None:
    calls: list[str] = []

    def recover() -> None:
        calls.append("recover")
        if len(calls) == 1:
            raise sqlite3.OperationalError("busy")

    await asyncio.wait_for(
        _start_recovering_service(
            "test", recover, asyncio.Event(), on_ready=lambda: calls.append("dispatch")
        ),
        timeout=5,
    )
    assert calls == ["recover", "recover", "dispatch"]


@dataclass
class FakeAgentRuntime:
    accepting: bool = True
    timed_out: bool = False
    queued: int = 0
    running: int = 0
    can_resume: bool = True

    def activity_snapshot(self) -> RuntimeActivitySnapshot:
        return RuntimeActivitySnapshot(self.accepting, self.queued, self.running)

    def quiesce(self) -> RuntimeActivitySnapshot:
        self.accepting = False
        return self.activity_snapshot()

    def drain(self, *, grace_timeout: float, cancel_timeout: float) -> RuntimeDrainReport:
        self.accepting = False
        return RuntimeDrainReport(1, 1, 0, 1, int(self.timed_out), self.timed_out)

    def resume_after_drain(self) -> bool:
        self.accepting = self.can_resume
        return self.accepting


def make_client(
    runtime: FakeAgentRuntime,
    shutdown: list[str],
    *,
    im_active: bool = False,
    im_binding_count: int = 0,
    coordinator: Mock | None = None,
) -> TestClient:
    app = FastAPI()
    im_runtime = SimpleNamespace(
        desired_online_snapshot=lambda: SimpleNamespace(
            active=im_active,
            binding_count=im_binding_count,
        )
    )
    bridge_runtime = cast(
        BridgeRuntime,
        SimpleNamespace(
            agent_runtime=runtime,
            im_runtime=im_runtime,
            schedule_coordinator=coordinator,
            runtime_identity=RuntimeInstanceIdentity.create(
                supervisor_generation=7,
                start_reason=RuntimeStartReason.DEFAULT_MODEL_CHANGED,
            ),
        ),
    )
    controller = BridgeLifecycleController(
        bridge_runtime,
        token="secret-token",
        shutdown_callback=lambda: shutdown.append("called"),
    )
    app.state.lifecycle_controller = controller
    register_lifecycle_routes(app, controller)
    return TestClient(app)


def test_lifecycle_routes_require_token_without_echoing_it() -> None:
    client = make_client(FakeAgentRuntime(), [])
    assert client.get("/internal/lifecycle/readiness").status_code == 401
    response = client.get(
        "/internal/lifecycle/readiness",
        headers={"X-Agent-Friend-Lifecycle-Token": "wrong-secret"},
    )
    assert response.status_code == 401
    assert "wrong-secret" not in response.text


def test_readiness_and_quiesce_are_distinct() -> None:
    runtime = FakeAgentRuntime()
    client = make_client(runtime, [])
    headers = {"X-Agent-Friend-Lifecycle-Token": "secret-token"}
    readiness = client.get("/internal/lifecycle/readiness", headers=headers).json()
    assert readiness["status"] == "ready"
    assert readiness["runtime"]["supervisorGeneration"] == 7
    assert readiness["runtime"]["startReason"] == "default_model_changed"
    assert readiness["runtime"]["bridgeInstanceId"]
    assert client.post("/internal/lifecycle/quiesce", headers=headers).json()["accepting"] is False
    assert (
        client.get("/internal/lifecycle/readiness", headers=headers).json()["status"] == "not_ready"
    )


def test_background_demand_projects_agent_and_im_authorities() -> None:
    runtime = FakeAgentRuntime(queued=2, running=1)
    client = make_client(runtime, [], im_active=True, im_binding_count=3)
    headers = {"X-Agent-Friend-Lifecycle-Token": "secret-token"}

    response = client.get("/internal/lifecycle/background-demand", headers=headers)

    assert response.status_code == 200
    assert response.json() == {
        "agentTask": {"active": True, "queued": 2, "running": 1},
        "imOnline": {"active": True, "bindingCount": 3},
    }


def test_background_demand_requires_owner_token() -> None:
    client = make_client(FakeAgentRuntime(), [])
    assert client.get("/internal/lifecycle/background-demand").status_code == 401


def test_shutdown_calls_callback_only_after_successful_drain() -> None:
    shutdown: list[str] = []
    runtime = FakeAgentRuntime()
    client = make_client(runtime, shutdown)
    headers = {"X-Agent-Friend-Lifecycle-Token": "secret-token"}
    response = client.post(
        "/internal/lifecycle/shutdown",
        headers=headers,
        json={"grace_timeout": 0, "cancel_timeout": 0},
    )
    assert response.status_code == 200
    assert shutdown == ["called"]

    shutdown.clear()
    runtime.timed_out = True
    client = make_client(runtime, shutdown)
    response = client.post(
        "/internal/lifecycle/shutdown",
        headers=headers,
        json={"grace_timeout": 0, "cancel_timeout": 0},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "drain_timeout"
    assert shutdown == []


def operation(
    client: TestClient, generation: int, purpose: str = "config_restart"
) -> dict[str, object]:
    identity = client.get(f"{CONTROL}/readiness", headers=OWNER).json()["runtime"]
    return {
        "purpose": purpose,
        "bridgeInstanceId": identity["bridgeInstanceId"],
        "supervisorGeneration": identity["supervisorGeneration"],
        "operationGeneration": generation,
    }


def test_config_timeout_resumes_same_instance_and_other_session_can_actually_run(
    tmp_path: Path,
) -> None:
    started, release, completed = threading.Event(), threading.Event(), threading.Event()

    class Model:
        context_window = 128_000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            if not started.is_set():
                started.set()
                assert release.wait(10)
            else:
                completed.set()
            yield LLMTextDelta(text="ok")
            yield LLMTurnDone(stop_reason="end_turn")

    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, Model()))
    manager.create("default", runtime.default_model, session_id="old")
    manager.create("default", runtime.default_model, session_id="other")
    runtime = replace(
        runtime, runtime_identity=RuntimeInstanceIdentity.create(supervisor_generation=7)
    )
    runtime = replace(runtime, session_request_service=SessionRequestService(runtime))
    shutdown = threading.Event()
    app = create_app_with_runtime(
        runtime, lifecycle_token="secret-token", shutdown_callback=shutdown.set
    )

    def send(client: TestClient, sid: str) -> str:
        response = client.post(
            "/ag-ui/input",
            json={
                "thread_id": sid,
                "run_id": f"run-{sid}",
                "messages": [{"id": f"msg-{sid}", "role": "user", "content": "hello"}],
                "tools": [],
                "context": [],
                "state": {},
                "forwarded_props": {},
            },
        )
        assert response.status_code == 200, response.text
        return str(response.json()["ownerRunId"])

    with TestClient(app) as client:
        try:
            old_id = send(client, "old")
            assert started.wait(5)
            stop = operation(client, 8)
            response = client.post(
                f"{CONTROL}/shutdown",
                headers=OWNER,
                json={**stop, "grace_timeout": 0, "cancel_timeout": 0},
            )
            assert response.status_code == 409
            detail = response.json()["detail"]
            assert detail["code"] == "drain_timeout" and detail["still_running"] == 1
            assert not shutdown.is_set()
            assert not engine.activity_snapshot().accepting
            resumed = client.post(f"{CONTROL}/resume", headers=OWNER, json=stop)
            assert resumed.status_code == 200 and resumed.json()["accepting"] is True
            assert engine.activity_snapshot().running == 1
            other_id = send(client, "other")
            assert completed.wait(5)
        finally:
            release.set()
        retry = client.post(f"{CONTROL}/shutdown", headers=OWNER, json=operation(client, 9))
        assert retry.status_code == 200 and shutdown.is_set()
        assert engine.activity_snapshot() == RuntimeActivitySnapshot(False, 0, 0)
        old = engine.get_run_snapshot(old_id)
        other = engine.get_run_snapshot(other_id)
        assert old and old.outcome is RunOutcome.CANCELLED
        assert other and other.outcome is RunOutcome.COMPLETED
        assert client.post(f"{CONTROL}/resume", headers=OWNER, json=stop).status_code == 409


@pytest.mark.parametrize("blocked_service", ["execution", "tracker"])
def test_direct_exit_does_not_close_shared_stores_under_a_live_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked_service: str
) -> None:
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    closed = Mock()
    stop = Mock(return_value=False)
    try:
        with monkeypatch.context() as blocked:
            if blocked_service == "execution":
                blocked.setattr(engine, "stop", stop)
            else:
                runtime = replace(
                    runtime, scheduled_run_tracker=Mock(notifications=None, stop=stop)
                )
            blocked.setattr(manager, "close", closed)
            app = create_app_with_runtime(runtime, lifecycle_token="secret-token")
            with TestClient(app):
                assert engine.activity_snapshot().accepting
            closed.assert_not_called()
            stop.assert_called_once()
            assert not engine.activity_snapshot().accepting
    finally:
        engine.stop()
        manager.close()


@pytest.mark.parametrize("purpose", ["migration", "stop", "exit", None])
def test_other_shutdown_purposes_or_legacy_owner_cannot_reopen(purpose: str | None) -> None:
    runtime = FakeAgentRuntime(timed_out=True)
    client = make_client(runtime, [])
    stop = operation(client, 8, purpose) if purpose else {}
    response = client.post(f"{CONTROL}/shutdown", headers=OWNER, json=stop)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "drain_timeout"
    resume = client.post(f"{CONTROL}/resume", headers=OWNER, json=operation(client, 8))
    assert resume.status_code == 409 and not runtime.accepting
    assert client.get(f"{CONTROL}/readiness", headers=OWNER).json()["status"] == "not_ready"


def test_resume_requires_same_owner_instance_boot_and_operation_and_is_single_use() -> None:
    runtime = FakeAgentRuntime(timed_out=True)
    client = make_client(runtime, [])
    payload = operation(client, 8)
    for invalid in [
        {"purpose": "config_restart"},
        {**payload, "bridgeInstanceId": "not-this-instance"},
        {**payload, "supervisorGeneration": 8},
        {**payload, "operationGeneration": 7},
    ]:
        assert client.post(f"{CONTROL}/shutdown", headers=OWNER, json=invalid).status_code == 409
        assert runtime.accepting
    assert client.post(f"{CONTROL}/shutdown", headers=OWNER, json=payload).status_code == 409
    assert client.post(f"{CONTROL}/resume", json=payload).status_code == 401
    for invalid in [
        {},
        {**payload, "bridgeInstanceId": "other"},
        {**payload, "supervisorGeneration": 8},
        {**payload, "operationGeneration": 7},
        {**payload, "purpose": "exit"},
    ]:
        assert client.post(f"{CONTROL}/resume", headers=OWNER, json=invalid).status_code == 409
        assert not runtime.accepting
    assert client.post(f"{CONTROL}/resume", headers=OWNER, json=payload).status_code == 200
    assert client.post(f"{CONTROL}/resume", headers=OWNER, json=payload).status_code == 409
    assert client.post(f"{CONTROL}/quiesce", headers=OWNER, json=payload).status_code == 409
    assert runtime.accepting


@pytest.mark.parametrize("blocker", ["exit", "quiesce", "migration", "worker_unavailable"])
def test_late_resume_cannot_override_new_stop_or_missing_workers(blocker: str) -> None:
    runtime = FakeAgentRuntime(timed_out=True)
    client = make_client(runtime, [])
    payload = operation(client, 8)
    assert client.post(f"{CONTROL}/shutdown", headers=OWNER, json=payload).status_code == 409
    if blocker == "exit":
        cast(FastAPI, client.app).state.lifecycle_controller.begin_exit()
    elif blocker == "quiesce":
        stop = operation(client, 9, "stop")
        assert client.post(f"{CONTROL}/quiesce", headers=OWNER, json=stop).status_code == 200
    elif blocker == "migration":
        stop = operation(client, 9, "migration")
        assert client.post(f"{CONTROL}/shutdown", headers=OWNER, json=stop).status_code == 409
    else:
        runtime.can_resume = False
    assert client.post(f"{CONTROL}/resume", headers=OWNER, json=payload).status_code == 409
    runtime.can_resume = True
    assert client.post(f"{CONTROL}/resume", headers=OWNER, json=payload).status_code == 409
    assert not runtime.accepting


def test_exit_while_drain_in_progress_invalidates_the_late_timeout() -> None:
    entered, release = threading.Event(), threading.Event()

    class Blocked(FakeAgentRuntime):
        def drain(self, *, grace_timeout: float, cancel_timeout: float) -> RuntimeDrainReport:
            entered.set()
            assert release.wait(5)
            return super().drain(grace_timeout=grace_timeout, cancel_timeout=cancel_timeout)

    runtime = Blocked(timed_out=True)
    client = make_client(runtime, [])
    payload = operation(client, 8)
    with ThreadPoolExecutor(max_workers=1) as executor:
        attempt = executor.submit(client.post, f"{CONTROL}/shutdown", headers=OWNER, json=payload)
        try:
            assert entered.wait(5)
            cast(FastAPI, client.app).state.lifecycle_controller.begin_exit()
        finally:
            release.set()
        assert attempt.result(5).json()["detail"]["code"] == "stale_operation"
    assert client.post(f"{CONTROL}/resume", headers=OWNER, json=payload).status_code == 409
    assert not runtime.accepting


def test_failed_dispatch_resume_does_not_leave_runtime_accepting() -> None:
    runtime = FakeAgentRuntime(timed_out=True)
    coordinator = Mock()
    client = make_client(runtime, [], coordinator=coordinator)
    controller = cast(FastAPI, client.app).state.lifecycle_controller
    controller.scheduled_recovery_completed()
    payload = operation(client, 8)
    response = client.post(f"{CONTROL}/shutdown", headers=OWNER, json=payload)
    assert response.json()["detail"]["code"] == "drain_timeout"
    coordinator.resume.side_effect = RuntimeError("failed to restart dispatch")
    with pytest.raises(RuntimeError, match="restart dispatch"):
        client.post(f"{CONTROL}/resume", headers=OWNER, json=payload)
    assert not runtime.accepting
    assert client.get(f"{CONTROL}/readiness", headers=OWNER).json()["status"] == "not_ready"
    assert client.post(f"{CONTROL}/resume", headers=OWNER, json=payload).status_code == 409


@pytest.mark.parametrize("when", ["before_stop", "during_stop", "after_resume"])
def test_dispatch_only_after_recovery_and_admission_regardless_of_order(when: str) -> None:
    coordinator = Mock()
    runtime = FakeAgentRuntime(timed_out=True)
    client = make_client(runtime, [], coordinator=coordinator)
    controller = cast(FastAPI, client.app).state.lifecycle_controller
    if when == "before_stop":
        controller.scheduled_recovery_completed()
        coordinator.start.assert_called_once()
    payload = operation(client, 8)
    assert client.post(f"{CONTROL}/shutdown", headers=OWNER, json=payload).status_code == 409
    if when == "before_stop":
        coordinator.pause.assert_called_once()
    if when == "during_stop":
        controller.scheduled_recovery_completed()
        coordinator.start.assert_not_called()
    assert client.post(f"{CONTROL}/resume", headers=OWNER, json=payload).status_code == 200
    if when == "after_resume":
        coordinator.start.assert_not_called()
        controller.scheduled_recovery_completed()
    if when == "before_stop":
        coordinator.resume.assert_called_once()
    coordinator.start.assert_called_once()
