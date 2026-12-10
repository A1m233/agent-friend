"""Qualified installer-smoke only. Exercise shared preparation with a real private venv."""

from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

from agent.approvals import ApprovalBroker
from agent.command_runtime import CommandApprovalDecision, ExecCommandTool
from agent.command_runtime.tools import (
    COMMAND_RUN_CONTEXT_ARG,
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_SURFACE_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
)
from agent.execution_environment import (
    EnvironmentStatus,
    ExecutionEnvironmentManager,
    PythonEnvironmentProvider,
    session_key_for,
)
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.tool_runtime import ToolRunContext
from agent.tool_runtime.control import (
    TOOL_INVOCATION_CONTROL_ARG,
    ToolInvocationCancelled,
    ToolInvocationControl,
)
from lifecycle_probe.host import ProbeFailure, _wait, require

from .failure_commands import _artifact
from .probe import _child_env

SESSION = "managed-recovery"
KEY = session_key_for(SESSION)
COUNTER = "managed-count.bin"
ARGV = (
    "python",
    "-I",
    "-B",
    "-c",
    "import os, sys, pypdf\n"
    "assert sys.prefix != sys.base_prefix\n"
    f"with os.fdopen(os.open('{COUNTER}', os.O_WRONLY | os.O_APPEND), 'ab') as out:\n"
    "    out.write(b'OK\\n')\n"
    "print('PRIVATE_OK')",
)


class _DelayedPython(PythonEnvironmentProvider):
    """Only hold the target session. The manager and the eventual rebuild are unmodified."""

    def arm(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def prepare_session(self, session_key: str, health: Any) -> Any:
        if session_key == KEY:
            self.calls += 1
            self.started.set()
            require(self.release.wait(30), "preparation_barrier_expired")
        return super().prepare_session(session_key, health)


def _invalidate_private_overlay(provider: Any, data: Path) -> Path:
    health = provider.prepare_global()
    require(health.status is EnvironmentStatus.READY, "managed_payload_unavailable")
    prepared = provider.prepare_session(KEY, health)
    if not prepared.writable_roots:
        prepared = provider.prepare_writable_session(prepared)
    (overlay,) = prepared.writable_roots
    require(
        overlay.resolve().is_relative_to(data.resolve())
        and overlay == overlay.resolve()
        and prepared.session_key == KEY,
        "unexpected_overlay",
    )
    manifest = overlay / "manifest.json"
    require(
        manifest.resolve() == manifest and manifest.stat().st_nlink == 1,
        "unexpected_overlay_manifest",
    )
    raw = json.loads(manifest.read_bytes())
    require(raw["providerIdentity"] == provider.identity.identity, "wrong_overlay_provider")
    raw["invalidReason"] = "synthetic-rebuild"
    manifest.write_text(json.dumps(raw), encoding="utf-8")
    return overlay


def _invoke(tool: Any, run_id: str, call: str, control: ToolInvocationControl | None = None) -> Any:
    context = ToolRunContext.create("")
    try:
        return tool.invoke(
            {
                "argv": list(ARGV),
                "access": {"filesystem": "read_write", "network": "disabled"},
                "mode": "buffered",
                "timeout_seconds": 30,
                "reason": "Verify private Python after interrupted preparation",
                COMMAND_SESSION_ID_ARG: SESSION,
                COMMAND_RUN_ID_ARG: run_id,
                COMMAND_TOOL_CALL_ID_ARG: call,
                COMMAND_SURFACE_ARG: "desktop_chat",
                COMMAND_RUN_CONTEXT_ARG: context,
                TOOL_INVOCATION_CONTROL_ARG: control or ToolInvocationControl(),
            }
        )
    finally:
        context.close_commands()


def _interrupt(tool: Any, provider: Any) -> None:
    control = ToolInvocationControl()
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            cancelled = executor.submit(_invoke, tool, "interrupt", "cancel", control)
            require(provider.started.wait(5), "preparation_not_observed")
            control.cancel("synthetic cancellation")
            try:
                cancelled.result(timeout=3)
            except ToolInvocationCancelled:
                pass
            else:
                raise ProbeFailure("managed_cancellation_ignored")
        timed_out = _invoke(tool, "retry", "timeout")
        error = json.loads(timed_out.text)
        require(
            timed_out.is_error
            and error.get("error") == "managed_environment_prepare_timeout"
            and error.get("executed") is False
            and error.get("process_status") == "not_started"
            and provider.calls == 1,
            "unexpected_prepare_outcome",
        )
    finally:
        provider.release.set()


def _approvable(request: Any, executable: Path, workdir: Path) -> bool:
    details = request.details
    managed = details.managed_command
    return (
        request.session_id == SESSION
        and (request.run_id, request.tool_call_id) in {("retry", "retry"), ("next", "healthy")}
        and details.execution == "sandboxed"
        and details.cwd_source == "session_managed"
        and Path(details.workdir) == workdir
        and details.launch_workdir == str(workdir)
        and details.network_access == "disabled"
        and details.filesystem_access == "read_write"
        and not details.additional_roots
        and not details.host_derived_roots
        and details.argv == ARGV
        and details.launch_argv == (str(executable), *ARGV[1:])
        and managed is not None
        and managed.provider.session_key == KEY
        and not managed.package_operation
        and not managed.writable_roots
    )


def _verify_result(payload: dict[str, Any], identity: str, revision: int) -> None:
    environment = payload.get("execution_environment") or {}
    require(
        payload.get("execution_result") == payload.get("status") == "exited"
        and type(payload.get("exit_code")) is int
        and payload["exit_code"] == 0
        and payload.get("sandbox_type") == "windowsRestrictedToken"
        and payload.get("execution") == "sandboxed"
        and payload.get("stdout", "").strip() == "PRIVATE_OK"
        and environment.get("provider") == "python"
        and environment.get("identity") == identity[:16]
        and type(environment.get("environment_revision")) is int
        and environment["environment_revision"] == revision
        and environment.get("package_operation") is False,
        "managed_command_failed",
    )


def run(
    runtime: Any, root: Path, environment_root: Path, guard: Any, report: dict[str, Any]
) -> None:
    """Called only after the lifecycle entry binds the installed payload and live identity guard."""
    require(guard.is_running() and runtime.windows_sandbox_ready, "inactive_guard")
    data = root / "env"
    data.mkdir()
    facts: dict[str, Any] = {"commands": [], "approvals": [], "requests": [], "dispatches": []}
    report["managed_recovery"] = facts
    original = PythonEnvironmentProvider.from_runtime(
        data_root=data, environment_root=environment_root
    )
    overlay = _invalidate_private_overlay(original, data)
    old_identity = overlay.stat()
    provider = _DelayedPython.from_runtime(data_root=data, environment_root=environment_root)
    require(isinstance(provider, _DelayedPython), "unexpected_provider")
    provider.arm()
    manager = ExecutionEnvironmentManager((provider,), prepare_timeout_seconds=2)
    workspaces = WorkspaceManager(root / "workspaces", root / "workspace-state")
    scope = workspaces.ensure(workspaces.plan(SESSION))
    counter = scope.path / COUNTER
    recovery = WorkspaceRecoveryService(workspaces, runtime)
    broker = ApprovalBroker()
    approved: str | None = None
    executable = overlay / "venv" / "Scripts" / "python.exe"

    def authorize(event: dict[str, Any]) -> None:
        if event.get("status") != "pending":
            return
        (request,) = broker.pending(kind="command")
        call = request.tool_call_id
        facts["requests"].append(call)
        allow = (
            approved == call
            and call not in facts["approvals"]
            and guard.is_running()
            and _approvable(request, executable, scope.path)
        )
        if allow and call == "retry":
            # First authorized command. Interruptions must have left the counter absent.
            counter.touch(exist_ok=False)
        if (
            broker.decide(
                request.request_id,
                CommandApprovalDecision(allow),
                session_id=request.session_id,
                run_id=request.run_id,
                expected_kind="command",
                expected_version=request.version,
            )
            and allow
        ):
            facts["approvals"].append(call)

    broker.add_listener(authorize)
    try:
        warm = manager.snapshot_for_tool("warmup", "warmup", timeout_seconds=300).provider("python")
        require(warm and warm.status is EnvironmentStatus.READY, "managed_warmup_failed")
        manager.release_run("warmup", "warmup")
        env = _child_env(root)
        env["AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT"] = str(environment_root)
        tool = ExecCommandTool(
            runtime,
            broker,
            base_env=env,
            execution_environment_manager=manager,
            personal_skills_root=root / "skills",
            workspace_manager=workspaces,
            workspace_recovery=recovery,
        )
        require(guard.is_running(), "inactive_guard")
        client = runtime._ensure_client()
        write = client._write

        def record_dispatch(frame: dict[str, Any]) -> None:
            if frame.get("method") == "process/start":
                params = frame["params"]
                require(
                    approved in {"retry", "healthy"}
                    and guard.is_running()
                    and facts["approvals"][-1:] == [approved]
                    and len(facts["dispatches"]) < len(facts["approvals"])
                    and params["argv"] == [str(executable), *ARGV[1:]],
                    "unexpected_managed_launch",
                )
                facts["dispatches"].append(params["processId"])
            write(frame)

        client._write = record_dispatch
        _interrupt(tool, provider)
        require(
            not facts["requests"]
            and not facts["dispatches"]
            and not runtime.snapshots(session_id=SESSION)
            and not os.path.lexists(counter),
            "interrupted_command_started",
        )
        facts.update(cancelled=True, timed_out=True, early_approvals=0, early_starts=0)
        restored = manager.snapshot_for_tool(SESSION, "retry", timeout_seconds=180).provider(
            "python"
        )
        require(
            restored
            and restored.status is EnvironmentStatus.READY
            and restored.writable_roots == (overlay,)
            and restored.executable_aliases["python"] == executable
            and not os.path.samestat(old_identity, overlay.stat())
            and provider.calls == 1,
            "private_environment_not_rebuilt",
        )
        manager.release_run(SESSION, "interrupt")
        facts.update(
            rebuilt=True, shared_preparations=provider.calls, identity=provider.identity.identity
        )
        for index, (run_id, call) in enumerate((("retry", "retry"), ("next", "healthy")), 1):
            require(guard.is_running(), "inactive_guard")
            approved = call
            result = _invoke(tool, run_id, call)
            approved = None
            payload = json.loads(result.text)
            _verify_result(payload, provider.identity.identity, restored.revision)
            require(not result.is_error and facts["approvals"].count(call) == 1, "approval_count")
            process_id = payload["process_id"]

            def closed(call: str = call, process_id: str = process_id, run_id: str = run_id) -> Any:
                matches = [
                    item
                    for item in runtime.snapshots(session_id=SESSION)
                    if item.tool_name == tool.name and item.tool_call_id == call
                ]
                require(
                    len(matches) == 1
                    and matches[0].process_id == process_id
                    and matches[0].run_id == run_id,
                    "managed_start_count",
                )
                return matches[0] if matches[0].resource_state == "closed" else None

            settled = _wait(closed, "managed_close", 45)
            measured = _wait(partial(_artifact, workspaces, scope, process_id), "managed_usage", 45)
            require(
                measured["usage_status"] == "compliant"
                and (measured["files"], measured["bytes"]) == (1, 3 * index)
                and len(facts["dispatches"]) == index
                and facts["dispatches"][-1] == process_id
                and not workspaces.store.snapshot(scope.key, scope.binding).uses
                and counter.read_bytes() == b"OK\n" * index
                and guard.is_running(),
                "managed_count_or_usage",
            )
            facts["commands"].append(
                {
                    "call": call,
                    "process_id": process_id,
                    "resource_evidence": settled.resource_evidence,
                    "starts": 1,
                    "counter": index,
                    "revision": restored.revision,
                    "exit_code": payload["exit_code"],
                    "sandbox_type": payload["sandbox_type"],
                    "usage": measured["usage_status"],
                }
            )
            manager.release_run(SESSION, run_id)
        require(facts["requests"] == facts["approvals"] == ["retry", "healthy"], "extra_approval")
    finally:
        provider.release.set()
        manager.close()
        recovery.close()
