"""Workspace guarantees at the public command invocation and approval boundaries."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from agent.approvals import ApprovalBroker
from agent.command_runtime import (
    CommandApprovalDecision,
    CommandRuntime,
    ExecCommandTool,
    HostProcessStartTool,
)
from agent.command_runtime.exec_server import ExecServerClient
from agent.command_runtime.models import CommandProcessSnapshot
from agent.command_runtime.tools import (
    COMMAND_RUN_CONTEXT_ARG,
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_SKILL_SNAPSHOT_ARG,
    COMMAND_SURFACE_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
)
from agent.session_workspaces.coordination import WorkspaceConflict
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.session_workspaces.usage import scan_usage
from agent.tool_runtime import ToolRunContext
from agent.tools import ToolResult

from .test_command_runtime import _activation, _turn_snapshot

ROOT = Path(__file__).resolve().parents[2]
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
def test_access_failure_registers_bound_fault_and_returns_confirmed_v1(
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
    call = "call_workspace_fixture_190"
    rejected = harness.invoke(call_id=call)
    approved = (
        ROOT
        / "docs/requirements/190-managed-session-workspace-reliability/artifacts/tool-contract-v1/candidate.json"
    )
    messages = json.loads(approved.read_bytes())[1]["model_request"]["messages"]
    expected = next(
        m["content"] for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == call
    )
    assert rejected.is_error and json.loads(rejected.text) == json.loads(expected)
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
def test_lost_start_response_never_releases_or_replays(harness: _Harness) -> None:
    result = harness.invoke(argv=[sys.executable, "fake:disconnect"])
    assert result.is_error and len(harness.starts) == 1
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
