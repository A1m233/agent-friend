"""Workspace guarantees at the public command invocation and approval boundaries."""

from __future__ import annotations

import errno
import json
import logging
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from functools import partial
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest
from agent.approvals import ApprovalBroker
from agent.command_runtime import (
    CommandApprovalDecision,
    CommandRuntime,
    ExecCommandTool,
    HostProcessStartTool,
    tools,
)
from agent.command_runtime.exec_server import (
    ExecServerClient,
    ExecServerError,
    ExecServerRequest,
    ExecServerResponse,
)
from agent.command_runtime.models import CommandProcessSnapshot
from agent.command_runtime.tools import (
    COMMAND_RUN_CONTEXT_ARG,
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_SKILL_SNAPSHOT_ARG,
    COMMAND_SURFACE_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
)
from agent.session_workspaces import manager, usage
from agent.session_workspaces.coordination import WorkspaceConflict
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.session_workspaces.usage import scan_usage
from agent.tool_runtime import ToolRunContext
from agent.tools import ToolResult

from .test_command_runtime import _activation, _turn_snapshot

SERVER = Path(__file__).parent / "fixtures" / "fake_exec_server.py"
SESSION = "session-a"


class _Harness:
    def __init__(
        self, tmp: Path, monkeypatch: pytest.MonkeyPatch, *, bad_state: bool = False
    ) -> None:
        state = tmp / "private-state"
        if bad_state:
            state.touch()
        self.workspaces = WorkspaceManager(tmp / "workspaces", state)
        self.runtime = CommandRuntime(
            None,
            codex_home=tmp / "codex-home",
            execution_root=tmp / "execution",
            lifecycle_dir=tmp / "lifecycle",
            exec_server_command=[sys.executable, str(SERVER)],
        )
        self.recovery = WorkspaceRecoveryService(self.workspaces, self.runtime)
        self.broker = ApprovalBroker()
        self.approve = True
        self.before_decision: Callable[[], None] = lambda: None
        self.before_start: Callable[[], None] = lambda: None
        self.approvals: list[str] = []
        self.starts: list[Path] = []
        self.errors: list[BaseException] = []
        self.contexts: list[ToolRunContext] = []
        start = self.runtime.start_process

        def observed_start(**kwargs: Any) -> CommandProcessSnapshot:
            self.starts.append(kwargs["workdir"])
            self.before_start()
            return start(**kwargs)

        monkeypatch.setattr(self.runtime, "start_process", observed_start)

        def decide(event: dict[str, object]) -> None:
            if event["status"] != "pending":
                return
            request_id = str(event["request_id"])
            self.approvals.append(request_id)
            try:
                self.before_decision()
            except BaseException as exc:
                # Listeners log-and-continue on exceptions; always resolve the
                # actual pending request and propagate assertion errors to pytest.
                self.errors.append(exc)
            self.broker.decide(
                request_id, CommandApprovalDecision(allow=self.approve and not self.errors)
            )

        self.broker.add_listener(decide)

    def invoke(self, *, host: bool = False, call_id: str = "call", **kwargs: Any) -> ToolResult:
        tool = (HostProcessStartTool if host else ExecCommandTool)(
            self.runtime,
            self.broker,
            workspace_manager=self.workspaces,
            workspace_recovery=self.recovery,
        )
        context = ToolRunContext.create("")
        self.contexts.append(context)
        args: dict[str, Any] = {
            "argv": [sys.executable, "fake:buffered"],
            "reason": "workspace qualification",
            COMMAND_SESSION_ID_ARG: SESSION,
            COMMAND_RUN_ID_ARG: "run-" + call_id,
            COMMAND_TOOL_CALL_ID_ARG: call_id,
            COMMAND_RUN_CONTEXT_ARG: context,
            COMMAND_SURFACE_ARG: "desktop_chat",
        }
        if not host:
            args["access"] = {"filesystem": "read_write", "network": "disabled"}
        result = tool.invoke({**args, **kwargs})
        if self.errors:
            raise self.errors[0]
        return result

    def close(self) -> None:
        for context in self.contexts:
            context.close_commands()
        self.runtime.close()
        self.recovery.close()


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Harness]:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    h = _Harness(tmp_path, monkeypatch)
    try:
        yield h
    finally:
        h.close()


@pytest.mark.parametrize("screenshot", [False, True])
def test_pending_then_denied_never_materializes_output(
    harness: _Harness,
    tmp_path: Path,
    screenshot: bool,
) -> None:
    workspace = harness.workspaces.plan(SESSION).path
    seen = []
    harness.before_decision = lambda: seen.append(workspace.exists())
    harness.approve = False
    extra: dict[str, Any] = {}
    if screenshot:
        package = tmp_path / "screenshot"
        entry = "scripts/take_screenshot.ps1"
        (package / "scripts").mkdir(parents=True)
        (package / entry).write_text("# fixture", encoding="utf-8")
        skill = _activation(package, skill_id="builtin/screenshot", source="builtin")
        extra = {
            "argv": [sys.executable, entry],
            "skill": {"entry": entry, "workdir": "."},
            COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(skill),
        }
    denied = harness.invoke(**extra)
    assert json.loads(denied.text)["error"] == "approval_denied"
    assert seen == [False] and not workspace.exists()
    assert not harness.starts


def test_approved_default_workspace_is_reused_across_turns(harness: _Harness) -> None:
    path = harness.workspaces.plan(SESSION).path
    before = []
    harness.before_decision = lambda: before.append(path.exists())
    assert not harness.invoke(call_id="first").is_error
    (path / "preserved").write_text("one", encoding="utf-8")
    identity = harness.workspaces.plan(SESSION).existing_binding
    assert not harness.invoke(call_id="second").is_error
    assert before == [False, True] and harness.starts == [path, path]
    assert identity == harness.workspaces.plan(SESSION).existing_binding
    assert (path / "preserved").read_text(encoding="utf-8") == "one"


@pytest.mark.skipif(sys.platform != "win32", reason="writer registration uses a Windows Job")
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("scan_seconds", [3.0, 4.0])
def test_one_scan_budget_spans_approval_and_writer_registration(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, host: bool, scan_seconds: float
) -> None:
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
    elapsed = 0.0
    attempts = []
    scandir = os.scandir

    def slow_scan(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        nonlocal elapsed
        if path == scope.path and not harness.starts:
            elapsed += scan_seconds
            attempts.append(len(harness.approvals))
        return scandir(path)

    def wait_for_user() -> None:
        nonlocal elapsed
        elapsed += 120.0

    harness.before_decision = wait_for_user
    monkeypatch.setattr(usage, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(os, "scandir", slow_scan)
    result = harness.invoke(host=host)
    assert attempts == [0, 1, 1]
    assert len(harness.approvals) == 1
    if scan_seconds == 3.0:
        assert not result.is_error and harness.starts == [scope.path]
    else:
        assert result.is_error and not harness.starts
        assert json.loads(result.text)["error"] == "session_workspace_usage_unavailable"
        assert not harness.workspaces.store.unbounded_host_uses()
        assert not harness.workspaces.store.snapshot(scope.key, scope.binding).uses


@pytest.mark.parametrize("location", ["cwd", "additional"])
def test_explicit_write_checks_other_assets_in_the_same_quota_domain(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, location: str
) -> None:
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
    sub = scope.path / "new-task"
    sub.mkdir()
    (scope.path / "previous").write_bytes(b"over-budget")
    monkeypatch.setattr(
        "agent.session_workspaces.manager.scan_usage", partial(scan_usage, max_bytes=1)
    )
    external = tmp_path / "external"
    external.mkdir()
    kwargs: dict[str, Any] = {"workdir": str(sub)}
    if location == "additional":
        kwargs = {
            "workdir": str(external),
            "access": {
                "filesystem": "read_only",
                "network": "disabled",
                "additional_roots": [{"path": str(sub), "access": "read_write"}],
            },
        }
    denied = harness.invoke(**kwargs)
    assert json.loads(denied.text)["error"] == "session_workspace_quota_exceeded"
    assert not harness.approvals and not harness.starts


@pytest.mark.skipif(sys.platform != "win32", reason="the recovery entry must actually be available")
def test_access_failure_registers_bound_fault_and_returns_confirmed_contract(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
    blocked = scope.path / "fixture/private"
    blocked.mkdir(parents=True)
    scandir = os.scandir

    def limited(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        if path == blocked:
            raise PermissionError(13, "access denied")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", limited)
    assert harness.recovery.available
    call = "call_workspace_fixture_191"
    rejected = harness.invoke(call_id=call)
    # Exact tool result approved for the bound access-denial case in requirement 191.
    fixture = Path(__file__).with_name("fixtures") / "workspace_access_denied_bound.json"
    expected = json.loads(fixture.read_bytes())
    assert rejected.is_error and json.loads(rejected.text) == expected
    assert json.loads(rejected.text)["process_status"] == "not_started"
    journal = json.loads(
        (harness.workspaces.state_directory / "workspace-recoveries.json").read_bytes()
    )
    (fault,) = journal["faults"].values()
    assert fault["scope_key"] == scope.key and fault["binding"]["file_id"] == scope.binding.file_id
    assert (
        fault["first_failure"]["relative_path"] == "fixture/private" and not journal["operations"]
    )
    assert not harness.starts and not harness.approvals


@pytest.mark.skipif(sys.platform != "win32", reason="workspace recovery requires Windows")
@pytest.mark.parametrize(
    ("entry", "fail_scan"),
    [
        ("exec", 1),
        ("exec", 2),
        ("exec", 3),
        ("host", 1),
        ("host", 2),
        ("host", 3),
        ("screenshot", 1),
        ("screenshot", 2),
        ("screenshot", 3),
        ("screenshot", 4),
    ],
)
def test_failed_scan_persists_its_own_bound_observation_before_dispatch(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    entry: str,
    fail_scan: int,
) -> None:
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
    blocked = scope.path / "private"
    blocked.mkdir()
    scandir = os.scandir
    inspections = 0

    def deny_once(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        nonlocal inspections
        if path == blocked:
            inspections += 1
            if inspections == fail_scan:
                raise PermissionError(13, "fixture denied", str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", deny_once)
    extra: dict[str, Any] = {}
    if entry == "screenshot":
        package = tmp_path / "screenshot"
        script = "scripts/take_screenshot.ps1"
        (package / "scripts").mkdir(parents=True)
        (package / script).write_text("# fixture", encoding="utf-8")
        skill = _activation(package, skill_id="builtin/screenshot", source="builtin")
        extra = {
            "argv": [sys.executable, script],
            "skill": {"entry": script, "workdir": "."},
            COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(skill),
        }
    result = harness.invoke(host=entry == "host", **extra)
    assert result.is_error and inspections == fail_scan
    assert len(harness.approvals) == int(fail_scan != 1)
    payload = json.loads(result.text)
    assert payload["process_status"] == "not_started"
    assert payload["semantic_status"] == "not_evaluated"
    assert payload["stage"] == (
        "workspace_preflight"
        if fail_scan == 1
        else "workspace_registration"
        if fail_scan == (4 if entry == "screenshot" else 3)
        else "workspace_recheck"
    )
    assert payload["workspace"] == {
        "reason": "access_denied",
        "relative_path": "private",
        "recovery_state": "requires_confirmation",
    }
    assert not harness.starts
    assert not harness.workspaces.store.unbounded_host_uses()
    assert not harness.workspaces.store.snapshot(scope.key, scope.binding).uses
    (fault,) = harness.recovery.maintenance_failures({SESSION: "desktop"})
    assert fault["session_id"] == SESSION and fault["tool_call_id"] == "call"
    assert fault["source"] == ("screenshot" if entry == "screenshot" else "command")
    assert fault["operation"] is None


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job evidence")
@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize(
    "stage", ["workspace_preflight", "workspace_recheck", "workspace_registration"]
)
def test_denied_root_binding_never_authorizes_repair_or_starts_a_process(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, stage: str, host: bool
) -> None:
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
    original_pin = manager._pin_directory
    original_registration = harness.recovery.track_process
    armed = stage == "workspace_preflight"

    def deny_binding(path: Path, *args: Any, **kwargs: Any) -> Any:
        if armed and path == scope.path:
            raise PermissionError(errno.EACCES, "private binding details", str(path))
        return original_pin(path, *args, **kwargs)

    def arm() -> None:
        nonlocal armed
        armed = True

    def register(*args: Any, **kwargs: Any) -> None:
        arm()
        original_registration(*args, **kwargs)

    monkeypatch.setattr(manager, "_pin_directory", deny_binding)
    if stage == "workspace_recheck":
        harness.before_decision = arm
    elif stage == "workspace_registration":
        monkeypatch.setattr(harness.recovery, "track_process", register)
    result = harness.invoke(host=host)
    assert result.is_error and not harness.starts
    assert len(harness.approvals) == int(stage != "workspace_preflight")
    payload = json.loads(result.text)
    assert payload["process_status"] == "not_started" and payload["stage"] == stage
    assert payload["workspace"] == {"reason": "access_denied"}
    assert "private binding details" not in result.text and scope.key not in result.text
    assert not harness.recovery.maintenance_failures({SESSION: "desktop"})
    assert not harness.workspaces.store.unbounded_host_uses()
    assert not harness.workspaces.store.snapshot(scope.key, scope.binding).uses


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job evidence")
def test_host_without_managed_cwd_still_holds_an_unrestricted_writer_lease(
    harness: _Harness,
    tmp_path: Path,
) -> None:
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
    external = tmp_path / "user-tool"
    external.mkdir()
    at_start = []

    def observe() -> None:
        records = harness.workspaces.store.unbounded_host_uses()
        at_start.append(tuple(r.operation_id for r in records))
        with pytest.raises(WorkspaceConflict, match="workspace_unbounded_host_in_use"):
            harness.workspaces.begin_cleanup(scope, "forbidden-at-launch")

    harness.before_start = observe
    result = harness.invoke(host=True, workdir=str(external))
    assert not result.is_error and at_start == [(json.loads(result.text)["process_id"],)]


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job evidence")
def test_resource_unverified_blocks_maintenance_until_positive_closure(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_empty = Event()
    closed = Event()
    harness.runtime.add_evidence_listener(
        lambda event: closed.set() if event.resource_state == "closed" else None
    )
    monkeypatch.setattr(ExecServerClient, "owned_scope_idle", lambda _client: job_empty.is_set())
    result = harness.invoke()
    assert not result.is_error
    (process,) = harness.runtime.snapshots(session_id=SESSION)
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
    assert process.execution_result == "exited" and process.resource_state == "unverified"
    with pytest.raises(WorkspaceConflict, match="workspace_in_use"):
        harness.workspaces.begin_cleanup(scope, "before-closure")
    # Nothing else runs or queries the Job after the initial fast-observation window.
    time.sleep(2.3)
    assert not closed.is_set()
    assert harness.workspaces.store.snapshot(scope.key, scope.binding).uses
    job_empty.set()
    assert closed.wait(4)
    assert not harness.workspaces.store.snapshot(scope.key, scope.binding).uses
    assert harness.workspaces.begin_cleanup(scope, "after-closure").status == "running"
    assert len(harness.starts) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job evidence")
def test_closing_runtime_wakes_the_waiting_resource_observer(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = Event()
    changed = harness.runtime._resource_changed
    wait = changed.wait

    def observe_wait(timeout: float | None = None) -> bool:
        if timeout is not None and timeout >= 1:
            waiting.set()
            return wait(10)  # Closing must signal this wait, even for a longer interval.
        return wait(timeout)

    monkeypatch.setattr(changed, "wait", observe_wait)
    monkeypatch.setattr(ExecServerClient, "owned_scope_idle", lambda _client: False)
    assert not harness.invoke().is_error
    assert waiting.wait(5)
    harness.runtime.close()
    assert harness.runtime._resource_observer and not harness.runtime._resource_observer.is_alive()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job evidence")
@pytest.mark.parametrize("host", [False, True])
def test_unsubmitted_start_does_not_leave_a_registered_workspace_writer(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, host: bool
) -> None:
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
    request = ExecServerClient.request
    attempts: list[str] = []

    def unsent(client: ExecServerClient, method: str, params: dict[str, Any], **kwargs: Any) -> Any:
        if method == "process/start":
            attempts.append(params["processId"])
            raise ExecServerError("fixture admission timeout", request_sent=False)
        return request(client, method, params, **kwargs)

    monkeypatch.setattr(ExecServerClient, "request", unsent)
    result = harness.invoke(host=host)
    assert result.is_error and len(attempts) == 1
    payload = json.loads(result.text)
    assert payload["process_status"] == "not_started" and payload["stage"] == "dispatch"
    assert payload["error"] == "process_start_failed" and "fixture admission" not in result.text
    record = harness.runtime.command_resource_record(attempts[0])
    assert record is not None and record.start_disposition == "not_submitted"
    assert record.dispatch_sealed and record.execution_result == "not_started"
    assert record.resource_state == "not_created" and not record.reconciliation_required
    assert not harness.workspaces.store.snapshot(scope.key, scope.binding).uses
    assert not harness.workspaces.store.unbounded_host_uses()
    monkeypatch.setattr(ExecServerClient, "request", request)
    assert not harness.invoke(host=host, call_id="next").is_error


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job evidence")
@pytest.mark.parametrize("repair_succeeds", [False, True])
def test_verified_setup_rejection_keeps_writer_until_retry_or_final_failure(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch, repair_succeeds: bool
) -> None:
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
    request = ExecServerClient.request
    attempts: list[str] = []
    submitted: list[str] = []
    held: list[tuple[str, ...]] = []
    rejected = ExecServerRequest(0, "process/start")

    def reservations() -> tuple[str, ...]:
        return tuple(
            use.operation_id
            for use in harness.workspaces.store.snapshot(scope.key, scope.binding).uses
        )

    def reject_first(
        client: ExecServerClient, method: str, params: dict[str, Any], **kwargs: Any
    ) -> Any:
        if method == "process/start":
            attempts.append(params["processId"])
            if len(attempts) == 1:
                kwargs["on_submitted"](rejected)
                rejected.response = ExecServerResponse(
                    error={
                        "code": -32603,
                        "message": "windows sandbox failed: orchestrator_helper_launch_canceled: 1223",
                    },
                )
                raise ExecServerError("setup rejected", response=rejected.response)
            held.append(reservations())
            submitted.append(params["processId"])
            on_submitted = kwargs["on_submitted"]

            def late_rejection(current: ExecServerRequest) -> None:
                on_submitted(current)
                assert rejected.completed is not None
                rejected.completed()
                record = harness.runtime.command_resource_record(params["processId"])
                assert record is not None and record.start_disposition == "may_have_started"
                assert not record.dispatch_sealed and record.resource_state == "unverified"
                assert reservations() == (params["processId"],)

            kwargs["on_submitted"] = late_rejection
        return request(client, method, params, **kwargs)

    def repair(**kwargs: Any) -> None:
        held.append(reservations())
        if not repair_succeeds:
            raise RuntimeError("injected setup failure")

    monkeypatch.setattr(ExecServerClient, "request", reject_first)
    monkeypatch.setattr(harness.runtime, "_setup_windows_sandbox", repair)
    result = harness.invoke()
    assert result.is_error is not repair_succeeds
    operation = attempts[0]
    assert attempts == [operation] * (2 if repair_succeeds else 1)
    assert held == [(operation,)] * len(attempts)
    assert submitted == ([operation] if repair_succeeds else [])
    if not repair_succeeds:
        assert not reservations()
        assert json.loads(result.text)["error"] == "windows_sandbox_recovery_failed"


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job evidence")
def test_lost_start_response_never_releases_or_replays(harness: _Harness) -> None:
    result = harness.invoke(argv=[sys.executable, "fake:disconnect"])
    assert result.is_error and len(harness.starts) == 1
    assert json.loads(result.text)["process_status"] == "unknown"
    (process,) = harness.runtime.snapshots(session_id=SESSION)
    assert process.execution_result == "unknown" and process.resource_state == "unverified"
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
    assert [
        s.operation_id for s in harness.workspaces.store.snapshot(scope.key, scope.binding).uses
    ] == [process.process_id]
    with pytest.raises(WorkspaceConflict, match="workspace_in_use"):
        harness.workspaces.begin_cleanup(scope, "missing-response")


def test_without_owned_job_evidence_commands_leave_materialization_and_cleanup_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(WorkspaceRecoveryService, "_tracks_owned_jobs", False)
    monkeypatch.setattr(ExecServerClient, "owned_scope_idle", lambda _client: False)
    harness = _Harness(tmp_path, monkeypatch)
    try:
        assert not harness.recovery.available
        assert not harness.invoke(call_id="sandbox").is_error
        scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
        external = tmp_path / "external"
        external.mkdir()
        assert not harness.invoke(host=True, call_id="host", workdir=str(external)).is_error
        assert not harness.workspaces.store.unbounded_host_uses()
        assert not harness.workspaces.store.snapshot(scope.key, scope.binding).uses
        assert any(
            s.execution_result == "exited" and s.resource_state == "unverified"
            for s in harness.runtime.snapshots(session_id=SESSION)
        )
        with harness.workspaces.materialization(scope, added_bytes=2, added_files=1):
            (scope.path / "attachment").write_bytes(b"ok")
        assert harness.workspaces.inspect(scope).bytes == 2
        assert harness.workspaces.begin_cleanup(scope, "delete-session").status == "running"
    finally:
        harness.close()


def test_existing_read_only_cwd_stays_usable_when_private_state_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _Harness(tmp_path, monkeypatch, bad_state=True)
    workdir = harness.workspaces.plan(SESSION).path
    workdir.mkdir(parents=True)
    try:
        assert not harness.workspaces.state_available
        result = harness.invoke(access={"filesystem": "read_only", "network": "disabled"})
        assert not result.is_error and harness.starts == [workdir]
        rejected = harness.invoke()
        assert rejected.is_error and len(harness.starts) == 1
    finally:
        harness.close()


def test_replaced_directory_during_approval_never_starts_command(harness: _Harness) -> None:
    scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))

    def substitute() -> None:
        scope.path.rename(scope.path.with_name("original"))
        scope.path.mkdir()
        (scope.path / "preserve").touch()

    harness.before_decision = substitute
    result = harness.invoke()
    assert result.is_error and len(harness.approvals) == 1 and not harness.starts
    assert json.loads(result.text)["process_status"] == "not_started"
    assert str(scope.path) not in json.loads(result.text)["message"]
    assert (scope.path / "preserve").exists()


@pytest.mark.parametrize("site", ["control-root", "ancestor", "alias"])
def test_writable_grant_cannot_include_private_control_records(
    harness: _Harness,
    tmp_path: Path,
    site: str,
) -> None:
    external = tmp_path / "outside"
    external.mkdir()
    control = harness.workspaces.state_directory
    target = control if site == "control-root" else control.parent
    if site == "alias":
        target = external / "alias"
        try:
            target.symlink_to(control, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"symlink unavailable: {exc}")
    result = harness.invoke(
        workdir=str(external),
        access={
            "filesystem": "read_only",
            "network": "disabled",
            "additional_roots": [{"path": str(target), "access": "read_write"}],
        },
    )
    assert result.is_error and not harness.approvals and not harness.starts


@pytest.mark.parametrize(
    ("stage", "host"),
    [
        ("run_temp", False),
        ("run_temp", True),
        ("skill_snapshot", False),
        ("screenshot_output", False),
        ("skill_update_receipt", False),
    ],
)
@pytest.mark.parametrize(
    ("code", "reason"),
    [(errno.EACCES, "access_denied"), (errno.ENOSPC, "disk_full"), (errno.EIO, "io_error")],
)
def test_preparation_io_failure_is_sanitized_and_never_starts(
    harness: _Harness,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    stage: str,
    host: bool,
    code: int,
    reason: str,
) -> None:
    extra: dict[str, Any] = {}
    if stage in {"skill_snapshot", "screenshot_output"}:
        package = tmp_path / "screenshot"
        script = "scripts/take_screenshot.ps1"
        (package / "scripts").mkdir(parents=True)
        (package / script).write_text("# fixture", encoding="utf-8")
        skill = _activation(package, skill_id="builtin/screenshot", source="builtin")
        extra = {
            "argv": [sys.executable, script],
            "skill": {"entry": script, "workdir": "."},
            COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(skill),
        }
    mkdir = Path.mkdir
    private = str(tmp_path / "private-internal-location")

    def fail_receipt(*args: Any, **kwargs: Any) -> None:
        raise OSError(code, "private detail", private)

    def fail_mkdir(path: Path, *args: Any, **kwargs: Any) -> None:
        if (
            (stage == "run_temp" and path.name == "temp")
            or (stage == "skill_snapshot" and path.name.startswith(".staging-"))
            or (stage == "screenshot_output" and path.name.startswith("screenshot-"))
        ):
            raise OSError(code, "private detail", private)
        mkdir(path, *args, **kwargs)

    if stage == "skill_update_receipt":
        monkeypatch.setattr(tools, "prepare_update_receipt", fail_receipt)
    else:
        monkeypatch.setattr(Path, "mkdir", fail_mkdir)
    with caplog.at_level(logging.INFO, logger=tools.__name__):
        result = harness.invoke(host=host, **extra)
    assert result.is_error and result.meta["executed"] is False
    assert not harness.starts
    assert len(harness.approvals) == int(stage in {"screenshot_output", "skill_update_receipt"})
    payload = json.loads(result.text)
    assert payload["error"] == "command_preparation_failed"
    assert (
        payload["process_status"] == "not_started" and payload["semantic_status"] == "not_evaluated"
    )
    assert (payload["stage"], payload["reason"]) == (stage, reason)
    assert "private detail" not in result.text and "private-internal-location" not in result.text
    (fault,) = [
        record.message
        for record in caplog.records
        if record.message.startswith("command_launch_failure ")
    ]
    assert "session_id=session-a run_id=run-call tool_call_id=call" in fault
    assert (
        f"stage={stage} code=command_preparation_failed reason={reason} process_status=not_started"
        in fault
    )
    assert "private detail" not in fault and "private-internal-location" not in fault
