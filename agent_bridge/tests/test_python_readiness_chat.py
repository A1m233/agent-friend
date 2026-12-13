"""Desktop sends can reach the model while independent startup work is outstanding."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agent.execution_environment import EnvironmentStatus, ProviderHealth, PythonEnvironmentProvider
from agent.runtime import RunOutcome, RunSnapshot
from agent.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore
from agent.scheduling import OnceSchedule
from agent_bridge.app import create_app_with_runtime
from agent_bridge.assembly import build_runtime
from agent_bridge.runtime_config import BridgeRuntimeConfig
from agent_bridge.settings import BridgeSettings
from fastapi.testclient import TestClient

from agent import BUILTIN_DEFAULT_PERSONA_ID, JsonlSessionStore, Session
from llm_providers import LLMStreamEvent, LLMTextDelta, LLMTurnDone, ModelRequest, ModelResponse
from runtime_config import DesktopSettingsReader, ToolCredentials


def _send(client: TestClient, session_id: str, message: str) -> str:
    response = client.post(
        "/ag-ui/input",
        json={
            "thread_id": session_id,
            "run_id": f"run-{message}",
            "messages": [{"id": f"user-{message}", "role": "user", "content": message}],
            "context": [],
            "tools": [],
            "state": {},
            "forwarded_props": {},
        },
    )
    assert response.status_code == 200, response.text
    return str(response.json()["ownerRunId"])


@pytest.mark.parametrize(
    "blocked_phase", ["validation", "maintenance", "scheduled_recovery", "notification_recovery"]
)
def test_old_new_and_scheduled_chats_finish_while_python_is_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked_phase: str
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    settings = BridgeSettings(
        memory_enabled=False, im_enabled=False, scheduled_tasks_db=tmp_path / "tasks.db"
    )
    model_id = "deepseek/deepseek-chat"
    existing_store = JsonlSessionStore(settings.sessions_dir)
    old, overdue = [
        Session.new(title, "default", model_id, persona_id=BUILTIN_DEFAULT_PERSONA_ID)
        for title in ("restored", "overdue")
    ]
    for session in (old, overdue):
        existing_store.create(session)
    now = datetime.now(UTC)
    tasks = ScheduledTaskService(
        ScheduledTaskStore(tmp_path / "tasks.db"), clock=lambda: now - timedelta(minutes=2)
    )
    tasks.create(
        name="resume on startup",
        instruction="scheduled-check",
        schedule=OnceSchedule((now - timedelta(minutes=1)).replace(tzinfo=None), "UTC"),
        persona_name="default",
        model_id=model_id,
        target_session_id=overdue.session_id,
    )

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def block_phase() -> None:
        entered.set()
        try:
            assert release.wait(30), "test did not release the startup worker"
        finally:
            finished.set()

    def validation(provider: PythonEnvironmentProvider) -> ProviderHealth:
        if blocked_phase == "validation":
            block_phase()
        return ProviderHealth(provider.identity, EnvironmentStatus.READY)

    def maintenance(
        provider: PythonEnvironmentProvider, *, active_session_keys: frozenset[str]
    ) -> dict[str, int]:
        if blocked_phase == "maintenance":
            block_phase()
        return {}

    monkeypatch.setattr(PythonEnvironmentProvider, "prepare_global", validation)
    monkeypatch.setattr(PythonEnvironmentProvider, "gc", maintenance)
    created_overlay = threading.Event()

    def unexpected_overlay(*args: object, **kwargs: object) -> None:
        created_overlay.set()
        raise AssertionError("chat requested a writable Python environment")

    monkeypatch.setattr(PythonEnvironmentProvider, "prepare_session", unexpected_overlay)
    first_sends = ("restored-check", "new-check")
    markers = (*first_sends, "scheduled-check", "switch-back-check")
    first_samples = threading.Barrier(3, timeout=10)

    class ChatModel:
        context_window = 128_000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            text = next(m["content"] for m in reversed(request.messages) if m["role"] == "user")
            marker = next(marker for marker in markers if marker in str(text))
            if marker in first_sends:
                assert "skill_id=builtin/agent-friend-guide" in str(request.messages)
                assert "skill_read" in [tool["function"]["name"] for tool in request.tools or []]
                first_samples.wait()
            yield LLMTextDelta(f"reply to {marker}")
            yield LLMTurnDone(stop_reason="end_turn")

        def generate(self, request: ModelRequest) -> ModelResponse:
            raise AssertionError("unexpected non-streaming call")

    runtime = build_runtime(
        settings,
        runtime_config=BridgeRuntimeConfig(
            default_model=model_id,
            llm_client_factory=lambda _config: ChatModel(),
            memory_model=model_id,
            memory_client_factory=ChatModel,
            tool_credentials=ToolCredentials(),
        ),
        desktop_settings_reader=DesktopSettingsReader(tmp_path / "settings.json"),
    )
    assert runtime.first_party_skill_updater is not None
    monkeypatch.setattr(runtime.first_party_skill_updater, "start", lambda: None)
    if blocked_phase in {"scheduled_recovery", "notification_recovery"}:
        worker = (
            runtime.scheduled_run_tracker
            if blocked_phase == "scheduled_recovery"
            else runtime.notification_service
        )
        assert worker is not None
        start_worker = worker.start

        def slow_start() -> None:
            block_phase()
            start_worker()

        monkeypatch.setattr(worker, "start", slow_start)
    terminals: dict[str, RunSnapshot] = {}
    changed = threading.Condition()

    def on_finished(snapshot: RunSnapshot) -> None:
        with changed:
            terminals[snapshot.session_id] = snapshot
            changed.notify_all()

    assert runtime.agent_runtime is not None
    runtime.agent_runtime.add_terminal_observer(on_finished)
    with TestClient(create_app_with_runtime(runtime)) as client:
        try:
            assert entered.wait(5), f"{blocked_phase} never started"
            assert client.post(f"/v1/sessions/{old.session_id}/prepare").status_code == 200
            restored_run = _send(client, old.session_id, "restored-check")
            result = client.post("/v1/sessions", json={"title": "new"})
            assert result.status_code == 200, result.text
            new_id = result.json()["session_id"]
            _send(client, new_id, "new-check")
            # Neither foreground sample can return until both sessions reach the model.
            first_samples.wait()
            assert not finished.is_set()
            if blocked_phase == "scheduled_recovery":
                assert overdue.session_id not in terminals
                release.set()

            expected = {old.session_id, new_id, overdue.session_id}
            with changed:
                assert changed.wait_for(lambda: expected <= terminals.keys(), timeout=10), terminals
            assert all(snapshot.outcome is RunOutcome.COMPLETED for snapshot in terminals.values())
            assert terminals[old.session_id].run_id == restored_run

            assert client.post(f"/v1/sessions/{old.session_id}/prepare").status_code == 200
            switch_run = _send(client, old.session_id, "switch-back-check")
            assert switch_run != restored_run
            with changed:
                assert changed.wait_for(
                    lambda: terminals[old.session_id].run_id == switch_run, timeout=10
                ), terminals
            # Check the desktop history for each session, including the overdue task
            # dispatched by the scheduler on startup and the second run in the old session.
            for session_id, expected_replies in (
                (old.session_id, ["reply to restored-check", "reply to switch-back-check"]),
                (new_id, ["reply to new-check"]),
                (overdue.session_id, ["reply to scheduled-check"]),
            ):
                assert terminals[session_id].outcome is RunOutcome.COMPLETED, terminals[session_id]
                response = client.get(f"/v1/sessions/{session_id}/history")
                assert response.status_code == 200, response.text
                assert [
                    e["payload"]["content"]
                    for e in response.json()["active_events"]
                    if e["type"] == "assistant_message"
                ] == expected_replies
            if blocked_phase != "scheduled_recovery":
                assert not finished.is_set()
        finally:
            first_samples.abort()
            release.set()
    assert not created_overlay.is_set()
