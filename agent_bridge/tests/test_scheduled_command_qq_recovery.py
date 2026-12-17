"""Real session and scheduling paths with scripted model, approvals, IM and process transport."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from agent.command_runtime import CommandApprovalDecision, CommandRuntime
from agent.command_runtime.vendor import verify_codex_executable
from agent.runtime import AgentRuntime
from agent.scheduled_tasks import (
    ScheduledOccurrence,
    ScheduledOccurrenceOutcome,
    ScheduledOccurrenceState,
    ScheduledTaskDriver,
    ScheduledTaskService,
    ScheduledTaskStore,
)
from agent.scheduling import RecurringSchedule
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.protocols.im.credentials import CredentialStore
from agent_bridge.protocols.im.router import IMRouter
from agent_bridge.protocols.im.runtime import IMRuntime
from agent_bridge.scheduled_tasks import ScheduledRunTracker, ScheduledTaskRunOrchestrator
from agent_bridge.session_bridge import SessionBridge
from agent_bridge.session_requests import SessionRequestService
from agent_bridge.settings import BridgeSettings
from test_im_approvals import Harness

from agent import (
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
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
    ModelResponse,
)

_MODEL = "deepseek/deepseek-chat"
_FIRST = datetime(2026, 12, 14, 6, tzinfo=UTC)
_SERVER = Path(__file__).parents[2] / "agent/tests/fixtures/fake_exec_server.py"

# A separate process owns the simulated device and both accounts' checkpoints.
# A second launch is observable even if its first action is refused.
_DAILY_WORKER = r"""
import sys, time
from pathlib import Path

root = Path(__file__).parent

def perform(action, cwd):
    with (root / "starts").open("a", encoding="utf8") as calls:
        calls.write(action + "\n")
    (root / (action + "-cwd")).write_text(cwd, encoding="utf8")
    def complete(step):
        with (root / step).open("xb") as marker:
            marker.write(b"done")
    if action == "daily":
        complete("A-partial")
        (root / "device").write_bytes(b"busy")
    elif action == "inspect":
        state = (root / "device").read_bytes()
        step = (root / "A-partial").read_bytes()
        inspection = state + b":" + step
        (root / "inspection").write_bytes(inspection)
        return inspection.decode("ascii")
    elif action == "resume":
        if (root / "device").read_bytes() != b"idle":
            raise RuntimeError("device not free")
        if (root / "A-partial").read_bytes() != b"done":
            raise RuntimeError("missing earlier checkpoint")
        complete("A-rest")
        complete("B")
    elif action == "next":
        complete("next-A")
        complete("next-B")
    else:
        raise RuntimeError("unexpected action")

if __name__ == "__main__":
    inspection = perform(sys.argv[1], Path.cwd().resolve().as_uri())
    if inspection:
        print(inspection)
    if sys.argv[1] == "daily":
        time.sleep(45)
"""

# The default transport simulates the wire protocol, including termination. Use
# the identical worker and actual host execution in the opt-in native run.
_RECORD_STEPS = """
import json, runpy, sys
stream = sys.stdin
perform = runpy.run_path(sys.argv[2])["perform"]
def requests():
    for line in stream:
        request = json.loads(line)
        if request.get("method") == "process/start":
            perform(request["params"]["argv"][-2], request["params"]["cwd"])
        yield line
sys.stdin = requests()
runpy.run_path(sys.argv[1])
"""


class _CommandModel:
    context_window = 128_000
    now = _FIRST - timedelta(minutes=1)

    def __init__(self, worker: Path) -> None:
        self.worker = worker

    def generate(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("unexpected secondary model")

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        last = request.messages[-1]
        if last["role"] == "tool":
            result = json.loads(last["content"])
            yield LLMTextDelta("command: " + result["process_status"])
            yield LLMTurnDone(stop_reason="end_turn")
            return
        assert last["role"] == "user"
        instruction = last["content"]
        if instruction.endswith("Run both daily tasks"):
            action = "daily" if self.now == _FIRST else "next"
        elif instruction == "Check the interrupted work":
            action = "inspect"
        else:
            assert instruction in {
                "Continue only the remaining work",
                "Resume in the approved task folder",
            }
            action = "resume"
        hang = action == "daily"
        args = {
            "argv": [
                sys.executable,
                "-I",
                "-B",
                str(self.worker),
                action,
                "fake:streaming" if hang else "fake:buffered",
            ],
            "timeout_seconds": 1 if hang else 10,
            "reason": "Run isolated fixture",
        }
        if instruction == "Resume in the approved task folder":
            args["workdir"] = str(self.worker.parent)
        yield LLMToolCallDelta(0, "call-" + action, "host_process_start", json.dumps(args))
        yield LLMTurnDone(stop_reason="tool_use")


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_target", ["original-workspace", "explicit-task-folder", "refused"])
async def test_interrupted_daily_qq_recovery_and_next_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume_target: str
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    h = Harness(tmp_path)
    approvals: list[str] = []
    targets: list[dict[str, Any]] = []
    allow = True

    def approve(event: dict[str, object]) -> None:
        if event["status"] == "pending":
            approvals.append(str(event["run_id"]))
            targets.append(cast(dict[str, Any], event["details"]))
            h.broker.decide(str(event["request_id"]), CommandApprovalDecision(allow=allow))

    h.broker.add_listener(approve)
    scenario = tmp_path / "daily-fixture"
    scenario.mkdir()
    script = scenario / "worker.py"
    script.write_text(_DAILY_WORKER, encoding="utf8")
    native = os.getenv("AGENT_FRIEND_TEST_HOST_EXECUTABLE")
    executable = verify_codex_executable(Path(native)) if native else None
    if executable:
        assert os.name == "nt"
        for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "CODEX_HOME", "TEMP", "TMP"):
            folder = tmp_path / key
            folder.mkdir()
            monkeypatch.setenv(key, str(folder))

    def effects() -> list[str]:
        return (scenario / "starts").read_text(encoding="utf8").splitlines()

    def completed() -> set[str]:
        return {p.name for p in scenario.iterdir() if p.read_bytes() == b"done"}

    with ExitStack() as stack:
        commands = CommandRuntime(
            executable,
            codex_home=tmp_path / "codex-home",
            execution_root=tmp_path / "execution",
            lifecycle_dir=tmp_path / "lifecycle",
            exec_server_command=None
            if executable
            else [
                sys.executable,
                "-I",
                "-B",
                "-c",
                _RECORD_STEPS,
                str(_SERVER),
                str(script),
            ],
        )

        def forbidden(*args: Any, **kwargs: Any) -> None:
            pytest.fail("unexpected sandbox or elevation")

        for method in (
            "_setup_windows_sandbox",
            "_perform_windows_sandbox_setup",
            "_run_elevated_helper",
            "_ensure_client",
        ):
            monkeypatch.setattr(commands, method, forbidden)
        workspaces = WorkspaceManager(tmp_path / "workspaces", tmp_path / "state")
        recovery = WorkspaceRecoveryService(workspaces, commands)
        stack.callback(recovery.close)
        stack.callback(commands.close)
        registry = make_default_registry(
            command_runtime=commands,
            approval_broker=h.broker,
            workspace_manager=workspaces,
            workspace_recovery=recovery,
            stderr_warn=False,
        )
        settings = BridgeSettings(sessions_dir=tmp_path / "sessions", memory_enabled=False)
        store = JsonlSessionStore(settings.sessions_dir)
        model = _CommandModel(script)
        manager = SessionManager(
            store=store,
            llm_client_factory=lambda _: cast(LanguageModel, model),
            prompt_builder_factory=lambda p: MarkdownPromptBuilder(persona_id=p),
            context_manager_factory=NaiveContextManager,
            tool_registry=registry,
        )
        stack.callback(manager.close)
        manager.create(persona="default", model=_MODEL, session_id="daily")
        # The QQ harness already selected this specific creation before the first input.
        manager.create(
            persona="default", model=_MODEL, session_id="session", created_at=h.created_at
        )
        worker = AgentRuntime(conversation_factory=lambda _: cast(Conversation, None))
        runtime = BridgeRuntime(
            settings=settings,
            persistent_store=store,
            transient_store=store,
            persistent_session_manager=manager,
            catalog=PersonaCatalog(),
            tool_registry=registry,
            prompt_builder_factory=lambda p: MarkdownPromptBuilder(persona_id=p),
            default_persona="default",
            default_model=_MODEL,
            agent_runtime=worker,
            command_runtime=commands,
            workspace_manager=workspaces,
            workspace_recovery=recovery,
            approval_broker=h.broker,
        )
        service = SessionRequestService(runtime)
        router = IMRouter(
            SessionBridge(runtime), "default", _MODEL, request_service=service, approvals=h.service
        )
        service.add_output_listener(router.on_runtime_event)
        service.add_terminal_listener(router.on_runtime_terminal)
        im = IMRuntime(
            router=router,
            credentials=CredentialStore(base_dir=tmp_path / "credentials"),
            resume_base_dir=tmp_path / "resume",
            state_store=h.state,
            session_exists=manager.exists,
            approvals=h.service,
            lookup_input_source=service.lookup_human_source,
        )
        im._providers[(h.provider.type, h.provider.bind_id)] = h.typed_provider
        inbound = im._make_inbound_cb(h.typed_provider)
        stack.callback(h.service.deactivate, h.typed_provider)

        db = ScheduledTaskStore(tmp_path / "tasks.db")
        tasks = ScheduledTaskService(db, clock=lambda: model.now)
        tasks.target_validator = service.validate_target
        task = tasks.create(
            name="Daily",
            instruction="Run both daily tasks",
            target_session_id="daily",
            schedule=RecurringSchedule("daily", 1, time(14), "Asia/Shanghai", _FIRST.date()),
            persona_name="default",
            model_id=_MODEL,
        )
        tracker = ScheduledRunTracker(
            db, clock=lambda: model.now, poll_seconds=0.01, terminal_lookup=service.terminal_receipt
        )
        runner = ScheduledTaskRunOrchestrator(
            store=db,
            sessions=manager,
            agent_runtime=worker,
            request_service=service,
            tracker=tracker,
            skill_service=None,
            clock=lambda: model.now,
        )
        driver = ScheduledTaskDriver(db, runner.dispatch_batch)
        worker.start()
        stack.callback(worker.stop)
        tracker.start()
        stack.callback(tracker.stop)

        async def fire(at: datetime) -> ScheduledOccurrence:
            model.now = at
            assert driver.run_due(at) == 1
            item = db.list_occurrences(task.id)[0]
            async with asyncio.timeout(15):
                while item.state is not ScheduledOccurrenceState.TERMINAL:
                    await asyncio.sleep(0.02)
                    item = db.get_occurrence(item.id)
            assert item.scheduled_at_utc == at
            assert item.outcome is ScheduledOccurrenceOutcome.COMPLETED
            assert item.reason_code == "end_turn"
            assert driver.run_due(at) == 0
            return item

        async def wait_reply(message_id: str) -> str:
            async with asyncio.timeout(10):
                while True:
                    for sent in h.provider.sent:
                        if sent.reply_to_message_id == message_id and sent.text.startswith(
                            "command:"
                        ):
                            return sent.text
                    await asyncio.sleep(0.02)

        scope = workspaces.ensure(workspaces.plan("session"))
        old = scope.path / "old" / "deps"
        denied = {old / f"package-{n}" / "__pycache__" for n in range(20)}
        for directory in denied:
            directory.mkdir(parents=True)
            (directory / "keep").write_bytes(b"unrelated asset")
        scandir = os.scandir
        attempted: list[Path] = []

        def deny_old(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
            if not isinstance(path, int) and Path(os.fsdecode(path)) in denied:
                attempted.append(Path(path))
                raise PermissionError(13, "fixture cannot enumerate this directory")
            return scandir(path)

        def assert_history_untouched() -> None:
            assert not attempted
            assert workspaces.plan("session").existing_binding == scope.binding
            assert all((d / "keep").read_bytes() == b"unrelated asset" for d in denied)

        monkeypatch.setattr(os, "scandir", deny_old)
        with pytest.raises(PermissionError), os.scandir(next(iter(denied))):
            pytest.fail("fixture must deny enumeration")
        attempted.clear()
        first = await fire(_FIRST)
        assert approvals == [first.run_id]
        (first_result,) = [
            e.payload for e in store.load("daily").events if e.type == "tool_call_result"
        ]
        failure = json.loads(first_result["content"])
        assert first_result["executed"] is True and first_result["is_error"]
        assert failure["process_status"] == "timed_out" and failure["error"] == "timeout"
        assert failure["semantic_status"] == "unknown"
        assert effects() == ["daily"] and completed() == {"A-partial"}
        (stopped,) = commands.snapshots(session_id="daily")
        assert stopped.process_id == failure["process_id"]
        assert stopped.status == "timed_out"
        if os.name == "nt":
            assert stopped.resource_state == "closed"
        # Even a confirmed stop cannot stand in for an external device check.
        device = scenario / "device"
        assert device.read_bytes() == b"busy"

        check = replace(h.event, message_id="check", content="Check the interrupted work")
        await inbound(check)
        await inbound(check)
        assert "exited" in await wait_reply(check.message_id)
        (inspection,) = [
            e.payload for e in store.load("session").events if e.type == "tool_call_result"
        ]
        assert inspection["executed"] and not inspection["is_error"]
        inspected = json.loads(inspection["content"])
        assert inspected["exit_code"] == 0
        assert (scenario / "inspection").read_bytes() == b"busy:done"
        if executable:
            assert inspected["stdout"].strip() == "busy:done"
        assert targets[1]["execution"] == "host_user"
        assert targets[1]["cwd_source"] == "session_managed"
        assert Path(targets[1]["workdir"]).samefile(scope.path)
        inspected_cwd = (scenario / "inspect-cwd").read_text(encoding="utf8")
        assert inspected_cwd == scope.path.resolve().as_uri()
        assert_history_untouched()
        await inbound(check)
        assert effects() == ["daily", "inspect"] and len(approvals) == 2
        assert device.read_bytes() == b"busy"
        assert completed() == {"A-partial"}
        # Explicit external release. It must not itself resume anything.
        device.write_bytes(b"idle")

        explicit = resume_target == "explicit-task-folder"
        allow = resume_target != "refused"
        resume = replace(
            h.event,
            message_id="resume",
            content="Resume in the approved task folder"
            if explicit
            else "Continue only the remaining work",
        )
        await inbound(resume)
        await inbound(resume)
        reply = await wait_reply(resume.message_id)
        await inbound(resume)
        assert len(approvals) == 3
        assert targets[2]["execution"] == "host_user"
        assert targets[2]["cwd_source"] == ("explicit" if explicit else "session_managed")
        expected = scenario if explicit else scope.path
        assert Path(targets[2]["workdir"]).samefile(expected)
        assert_history_untouched()
        if not allow:
            assert "not_started" in reply
            _, blocked = [
                e.payload for e in store.load("session").events if e.type == "tool_call_result"
            ]
            assert blocked["authorization_requested"] and not blocked["executed"]
            assert blocked["is_error"]
            assert json.loads(blocked["content"])["error"] == "approval_denied"
            assert effects() == ["daily", "inspect"] and completed() == {"A-partial"}
            return
        assert "exited" in reply
        assert (scenario / "resume-cwd").read_text(encoding="utf8") == expected.resolve().as_uri()
        assert effects() == ["daily", "inspect", "resume"]
        assert completed() == {"A-partial", "A-rest", "B"}

        second = await fire(_FIRST + timedelta(days=1))
        assert first.id != second.id and first.run_id != second.run_id
        assert len(db.list_occurrences(task.id)) == 2
        daily = store.load("daily").events
        replies = store.load("session").events
        assert [
            e.payload["request_source"]["occurrence_id"] for e in daily if e.type == "user_message"
        ] == [first.id, second.id]
        received = [e for e in replies if e.type == "user_input_received"]
        applied = [e.payload for e in replies if e.type == "input_applied"]
        assert [e.payload["content"] for e in received] == [check.content, resume.content]
        assert [a["message_ids"] for a in applied] == [[e.uuid] for e in received]
        qq_runs = [a["run_id"] for a in applied]
        assert len({first.run_id, *qq_runs, second.run_id}) == 4
        for kind in ("run_started", "run_terminal"):
            assert [e.payload["run_id"] for e in replies if e.type == kind] == qq_runs
            assert [e.payload["run_id"] for e in daily if e.type == kind] == [
                first.run_id,
                second.run_id,
            ]
        assert approvals == [first.run_id, *qq_runs, second.run_id]
        assert [
            m.reply_to_message_id for m in h.provider.sent if m.text.startswith("command:")
        ] == ["check", "resume"]
        _, resumed = [e.payload for e in replies if e.type == "tool_call_result"]
        _, next_daily = [e.payload for e in daily if e.type == "tool_call_result"]
        for result in (resumed, next_daily):
            assert result["executed"] is True and not result["is_error"]
            assert json.loads(result["content"])["exit_code"] == 0
        assert (
            len(
                {
                    failure["process_id"],
                    inspected["process_id"],
                    json.loads(resumed["content"])["process_id"],
                    json.loads(next_daily["content"])["process_id"],
                }
            )
            == 4
        )
        assert effects() == ["daily", "inspect", "resume", "next"]
        assert completed() == {"A-partial", "A-rest", "B", "next-A", "next-B"}
        assert_history_untouched()
