"""Desktop update reservations use real admission owners and never call a model."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar
from unittest.mock import Mock

import pytest
from agent.command_runtime import CommandRuntime
from agent.runtime import RuntimeInstanceIdentity, SessionBusyError
from agent.runtime.steering import InputNotConfirmed
from agent.scheduling import ScheduleCoordinator
from agent.session_workspaces.manager import WorkspaceManager
from agent_bridge.app_updates import guard
from agent_bridge.companionship import CompanionshipService
from agent_bridge.lifecycle import BridgeLifecycleController, register_lifecycle_routes
from agent_bridge.presence import DesktopPresenceSnapshot, PresenceRegistry
from agent_bridge.protocols.ag_ui.routes import register_routes
from agent_bridge.session_delivery import SessionDeliveryService
from agent_bridge.session_requests import SessionRequestService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_human_input import make_runtime

NOW = datetime(2026, 12, 26, tzinfo=UTC)
BASE = "/internal/lifecycle/update/"
OWNER = {"X-Agent-Friend-Lifecycle-Token": "owner"}
ATTEMPT = {"attemptId": "first", "instanceId": "bridge", "bootGeneration": 4, "automatic": False}


@dataclass
class Driver:
    name: ClassVar[str] = "reminder"
    due: datetime | None = None

    def next_wakeup_at(self) -> datetime | None:
        return self.due

    def run_due(self, now: datetime) -> int:
        self.due = None
        return 1


@dataclass
class Setup:
    client: TestClient
    controller: BridgeLifecycleController
    driver: Driver
    im: Mock
    elapsed: float = 0

    def reason(self, phase: str = "probe", **changes: object) -> str | None:
        result = self.client.post(BASE + phase, headers=OWNER, json={**ATTEMPT, **changes})
        assert result.status_code == 200, result.text
        reason: str | None = result.json()["reason"]
        assert result.json()["ready"] is (reason is None)
        return reason


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[Setup]:
    base, manager, engine = make_runtime(tmp_path, Mock(side_effect=AssertionError))
    driver = Driver()
    coordinator = ScheduleCoordinator((driver,), clock=lambda: NOW)
    commands = CommandRuntime(None, codex_home=tmp_path / "codex", execution_root=tmp_path / "run")
    im = Mock()
    im.update_blocker.return_value = None
    im.reserve_update.return_value = True
    runtime = replace(
        base,
        runtime_identity=RuntimeInstanceIdentity("bridge", 4),
        command_runtime=commands,
        workspace_manager=WorkspaceManager(tmp_path / "workspace", tmp_path / "state"),
        approval_broker=Mock(pending=Mock(return_value=())),
        presence_registry=PresenceRegistry(),
        im_runtime=im,
        schedule_coordinator=coordinator,
        scheduled_run_tracker=Mock(update_idle=Mock(return_value=True)),
        session_request_service=SessionRequestService(base),
        session_delivery=SessionDeliveryService(base),
        companionship=CompanionshipService(base, Mock(), Mock()),
    )
    app = FastAPI()
    controller = BridgeLifecycleController(runtime, token="owner")
    register_lifecycle_routes(app, controller)
    register_routes(app, runtime)
    engine.start()
    controller.scheduled_recovery_completed()
    try:
        with TestClient(app) as client:
            case = Setup(client, controller, driver, im)
            controller.update_guard = guard.BridgeUpdateGuard(
                runtime, controller._can_update, monotonic=lambda: case.elapsed, now=lambda: NOW
            )
            yield case
    finally:
        coordinator.stop()
        engine.stop()
        commands.close()
        manager.close()


def test_owner_identity_and_replay_are_bound_to_this_attempt(setup: Setup) -> None:
    client = setup.client
    assert client.post(BASE + "prepare", json=ATTEMPT).status_code == 401
    for field in ({"instanceId": "old"}, {"bootGeneration": 3}):
        response = client.post(BASE + "prepare", headers=OWNER, json={**ATTEMPT, **field})
        assert response.status_code == 409
    late = {**ATTEMPT, "attemptId": "cancelled"}
    for phase in ("release", "prepare"):
        assert client.post(BASE + phase, headers=OWNER, json=late).status_code == 409
    assert setup.reason() is None
    setup.im.reserve_update.assert_not_called()
    assert setup.reason("prepare") is None
    assert setup.reason("prepare") is None
    setup.im.reserve_update.assert_called_once_with("first")
    for conflict in ({"attemptId": "other"}, {"automatic": True}):
        response = client.post(BASE + "release", headers=OWNER, json={**ATTEMPT, **conflict})
        assert response.status_code == 409
    assert setup.reason("recheck") is None
    assert setup.reason("release") is None
    setup.im.release_update.assert_called_once_with("first")
    for phase in ("prepare", "recheck", "release"):
        assert client.post(BASE + phase, headers=OWNER, json=ATTEMPT).status_code == 409


def test_automatic_history_and_schedule_boundaries_preserve_locked_input(setup: Setup) -> None:
    presence = setup.controller.runtime.presence_registry
    assert presence is not None
    setup.elapsed = 599
    assert setup.reason(automatic=True) == "activity_unknown"
    setup.elapsed = 600
    setup.driver.due = NOW + timedelta(minutes=10)
    assert setup.reason(automatic=True) == "tasks_due"
    assert setup.reason() is None
    setup.driver.due += timedelta(microseconds=1)
    assert setup.reason(automatic=True) is None
    desk = DesktopPresenceSnapshot(
        NOW, None, True, True, False, 600000, "active", NOW - timedelta(minutes=10)
    )
    presence.update_desktop(desk)
    assert setup.reason(automatic=True) is None
    presence.update_desktop(replace(desk, last_desktop_interaction_at=NOW, os_idle_ms=0))
    presence.update_desktop(
        replace(desk, session_state="locked", os_idle_ms=None, last_desktop_interaction_at=None)
    )
    assert presence.last_desktop_interaction(now=NOW) is None
    assert setup.reason(automatic=True) == "recent_interaction"
    assert setup.reason("prepare") is None
    assert setup.reason("release") is None


def test_delivery_command_approval_and_owner_failures_fail_closed(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = setup.controller.runtime
    assert runtime.session_delivery and runtime.command_runtime and runtime.approval_broker
    with monkeypatch.context() as patch:
        patch.setattr(runtime.approval_broker, "pending", lambda: (object(),))
        assert setup.reason("prepare") == "approval_pending"
    with monkeypatch.context() as patch:
        patch.setattr(guard, "resource_blockers", Mock(side_effect=OSError("sensitive")))
        assert setup.reason("prepare") == "activity_unknown"
    store = runtime.session_delivery.store
    row = store.submit("key", {"destination_id": "owner"})
    assert setup.reason("prepare") == "delivery_pending"
    store.update(row["delivery_id"], conversation_state="committed", im_state="sending")
    assert setup.reason() == "delivery_pending"
    store.update(row["delivery_id"], im_state="delivered")
    assert setup.reason() is None
    runtime.command_runtime._lifecycle.begin("unsettled", scope="host")
    assert setup.reason("prepare") == "command_active"
    setup.im.reserve_update.assert_not_called()


def test_pending_receipt_or_mutation_and_failed_reservation_leave_everything_open(
    setup: Setup,
) -> None:
    runtime = setup.controller.runtime
    assert runtime.session_request_service and runtime.agent_runtime and runtime.companionship
    admission = runtime.session_request_service.input_admission
    with admission.submitting(("room", "input")):
        assert setup.reason("prepare") == "input_pending"
    with runtime.agent_runtime.try_reserve_session_mutation("room"):
        assert setup.reason("prepare") == "task_active"
    with runtime.companionship._submission_lock:
        assert setup.reason("prepare") == "task_active"
    setup.im.reserve_update.return_value = False
    assert setup.reason("prepare") == "input_pending"
    setup.im.reserve_update.return_value = True
    assert setup.reason("prepare", attemptId="next") is None
    assert runtime.companionship.tick() is None
    with pytest.raises(InputNotConfirmed), admission.submitting(("room", "new")):
        pytest.fail("input should remain unconfirmed")
    assert setup.reason("recheck", attemptId="next") == "input_pending"
    with admission.submitting(("room", "new")):
        admission.record_new_input()
    setup.elapsed = 900
    assert setup.reason(automatic=True) == "recent_interaction"
    assert setup.reason() is None


def test_recheck_observes_new_work_and_never_undoes_shutdown(setup: Setup) -> None:
    runtime = setup.controller.runtime
    assert runtime.schedule_coordinator and runtime.agent_runtime
    setup.elapsed = 600
    assert setup.reason("prepare", automatic=True) is None
    setup.driver.due = NOW
    assert runtime.schedule_coordinator.run_once() == 0
    # Keep the new deadline inside the protected window, but not runnable by
    # the real dispatch thread the instant the failed recheck wakes it.
    setup.driver.due = NOW + timedelta(minutes=1)
    assert setup.reason("recheck", automatic=True) == "tasks_due"
    setup.im.release_update.assert_called_once_with("first")
    setup.driver.due = None
    assert setup.reason("prepare", attemptId="second") is None
    with pytest.raises(SessionBusyError), runtime.agent_runtime.try_reserve_session_mutation("x"):
        pytest.fail("new session mutation while prepared")
    assert setup.reason("recheck", attemptId="second") == "task_active"
    assert setup.reason("prepare", attemptId="third") is None
    setup.controller.quiesce()
    assert setup.reason("recheck", attemptId="third") == "service_unavailable"
    assert not runtime.agent_runtime.activity_snapshot().accepting
    assert not runtime.schedule_coordinator.update_idle()


@pytest.mark.parametrize("path", ["/ag-ui/input", "/ag-ui/run"])
def test_prepared_input_is_retryable_without_writing_a_rejection(setup: Setup, path: str) -> None:
    assert setup.reason("prepare") is None
    response = setup.client.post(
        path,
        json={
            "thread_id": "room",
            "run_id": "new-run",
            "messages": [{"id": "input", "role": "user", "content": "hello"}],
            "tools": [],
            "context": [],
            "state": {},
            "forwarded_props": {},
        },
    )
    assert response.status_code == 503
    service = setup.controller.runtime.session_request_service
    assert service and service.store.get("new-run") is None
    assert setup.reason("recheck") == "input_pending"
    assert setup.reason(attemptId="next") is None


def test_deadline_is_not_renewed_and_abandoned_owner_releases_without_polling(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert setup.reason("prepare") is None
    setup.elapsed = 29
    assert setup.reason("recheck") is None
    setup.elapsed = 30
    result = setup.client.post(BASE + "recheck", headers=OWNER, json=ATTEMPT)
    assert result.status_code == 409
    released = threading.Event()
    setup.im.release_update.side_effect = lambda _: released.set()
    monkeypatch.setattr(guard, "_LEASE_SECONDS", 0.15)
    assert setup.reason("prepare", attemptId="orphan") is None
    assert released.wait(3)
    assert setup.reason(attemptId="next") is None
