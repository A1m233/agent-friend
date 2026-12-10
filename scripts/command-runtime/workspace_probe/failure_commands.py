"""Real, bounded public-tool invocations with a single client-side lost-ACK fault."""

from __future__ import annotations

import json
import re
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import Any

from lifecycle_probe.host import FIELDS, ProbeFailure, _wait, require
from lifecycle_probe.windows_job import ObservedProcess

from .probe import _child_env

CASES = (
    "host-lost-ack",
    "sandbox-lost-ack",
    "sandbox-nonzero",
    "sandbox-cancel",
    "sandbox-timeout",
    "sandbox-server-loss",
    "sandbox-descendant",
)
SESSION = "af191-failure"


class _Wire:
    """Observe one real request. Drop only its success frame, never an error or notification."""

    def __init__(self, client: Any, argv: list[str], drop: bool, guard: Any):
        self.argv = argv
        self.guard = guard
        self.drop = drop
        self.starts = 0
        self.request_id = self.process_id = None
        self.ack = threading.Event()
        self.sandbox_type = None
        self._write, self._dispatch, self._request = client._write, client._dispatch, client.request
        client._write, client._dispatch, client.request = self.write, self.dispatch, self.request

    def request(self, method: str, params: dict, **kwargs: Any) -> Any:
        if self.drop and method == "process/start":
            kwargs["timeout_seconds"] = 8
        return self._request(method, params, **kwargs)

    def write(self, frame: dict) -> None:
        if frame.get("method") == "process/start":
            self.starts += 1
            require(self.guard.is_running(), "guard_ended")
            require(
                self.starts == 1 and frame["params"]["argv"] == self.argv, "unexpected_dispatch"
            )
            self.request_id = frame["id"]
            self.process_id = frame["params"]["processId"]
        self._write(frame)

    def dispatch(self, frame: dict) -> None:
        if (
            type(frame.get("id")) is int
            and frame["id"] == self.request_id
            and "method" not in frame
            and "error" not in frame
            and isinstance(frame.get("result"), dict)
            and frame["result"].get("sandboxType") in ("none", "windowsRestrictedToken")
        ):
            self.sandbox_type = frame["result"]["sandboxType"]
            self.ack.set()
            if self.drop:
                return
        self._dispatch(frame)


def _live(row: dict, host: bool, descendant: bool) -> None:
    require(row["alive"] and row["inner_job"] and not row["idle"], "unconfirmed_native_lifetime")
    require(row["host"] == host and row["scope"] and not row["artifact"], "premature_maintenance")
    require(row["resource_state"] in {"active", "unverified"}, "premature_closure")
    if descendant:
        require(
            row["status"] == "exited"
            and row["exit_code"] == 0
            and row["resource_evidence"] == "root_closed",
            "no_live_descendant_window",
        )


def _check(case: str, result: dict, final: dict) -> None:
    lost = case.endswith("lost-ack")
    status = {
        "sandbox-timeout": "timed_out",
        "sandbox-cancel": "cancelled",
        "sandbox-server-loss": "runtime_lost",
    }.get(case, "exited")
    execution = "unknown" if status == "runtime_lost" else "exited"
    require(
        final["phase"] == "finished"
        and final["status"] == status
        and final["execution_result"] == execution
        and final["resource_state"] == "closed"
        and final["resource_evidence"]
        == ("owned_scope_closed" if execution == "unknown" else "observed_exit_owned_scope_empty")
        and not final["scope"]
        and not final["host"]
        and final["artifact"],
        "closure_or_business_mismatch",
    )
    if status == "exited":
        require(final["exit_code"] == (7 if case == "sandbox-nonzero" else 0), "exit_code")
    elif status == "runtime_lost":
        require(final["exit_code"] is None, "invented_exit_code")
    if lost:
        require(
            result["is_error"]
            and result["process_status"] == "unknown"
            and result["error"] == "process_start_outcome_unknown"
            and result["retryable"] is False,
            "lost_ack_replayable",
        )
    else:
        require(
            result["status"] == result["process_status"] == status
            and result["execution_result"] == execution
            and result["exit_code"] == final["exit_code"]
            and result["sandbox_type"]
            == ("none" if case.startswith("host-") else "windowsRestrictedToken")
            and result["is_error"] == (status != "exited" or final["exit_code"] != 0),
            "tool_outcome_mismatch",
        )


def _artifact(manager: Any, scope: Any, pid: str) -> dict | None:
    for path in manager.store.directory.glob("workspace-artifacts-*.json"):
        record = json.loads(path.read_bytes())
        if record.get("business_process_id") == pid:
            require(record["binding"] == asdict(scope.binding), "wrong_artifact_binding")
            return record
    return None


def _ready_pid(directory: Path) -> int | None:
    """Read the atomic directory entry. Its file contents belong to the fixture identity."""
    markers = [path for path in directory.iterdir() if path.name.startswith("ready-")]
    if not markers:
        return None
    if len(markers) != 1 or not (
        match := re.fullmatch(r"ready-([1-9][0-9]{0,9})", markers[0].name)
    ):
        raise ProbeFailure("invalid_ready_marker")
    pid = int(match[1])
    info = markers[0].lstat()
    require(
        pid <= 0xFFFFFFFF and stat.S_ISREG(info.st_mode) and info.st_size == len(match[1]),
        "invalid_ready_marker",
    )
    return pid


def run_step(
    runtime: Any, root: Path, case: str, guard: Any, job: str, report: dict, stack: ExitStack
) -> None:
    from agent.approvals import ApprovalBroker
    from agent.command_runtime import CommandApprovalDecision, ExecCommandTool, HostProcessStartTool
    from agent.command_runtime.tools import (
        COMMAND_RUN_CONTEXT_ARG,
        COMMAND_RUN_ID_ARG,
        COMMAND_SESSION_ID_ARG,
        COMMAND_SURFACE_ARG,
        COMMAND_TOOL_CALL_ID_ARG,
    )
    from agent.session_workspaces.coordination import WorkspaceConflict
    from agent.session_workspaces.manager import WorkspaceManager
    from agent.session_workspaces.recovery import WorkspaceRecoveryService
    from agent.tool_runtime import ToolRunContext

    require(case in (*CASES, "host-healthy", "sandbox-healthy"), "unexpected_case")
    domain, mode = case.split("-", 1)
    host, lost, descendant = domain == "host", mode == "lost-ack", mode == "descendant"
    manager = WorkspaceManager(root / "command-workspaces", root / "state")
    scope = manager.ensure(manager.plan(SESSION))
    service = WorkspaceRecoveryService(manager, runtime)
    stack.callback(service._executor.shutdown, wait=True)
    stack.callback(service.close)
    stack.callback(runtime.close)
    require(service.available and guard.is_running(), "service_or_guard_unavailable")
    if mode == "healthy":
        (prior,) = runtime.prior_command_records()
        require(
            prior.operation_id == report["primary"]["processId"]
            and prior.resource_state == "closed"
            and prior.execution_result == report["primary"]["final"]["execution_result"]
            and not runtime.snapshots()
            and not manager.store.snapshot(scope.key, scope.binding).uses
            and not manager.store.unbounded_host_uses(),
            "reopen_mismatch",
        )
        report["reopened"] = True
    step: dict[str, Any] = {"approvals": 0, "live": []}
    report["healthy" if mode == "healthy" else "primary"] = step
    broker = ApprovalBroker()
    context = ToolRunContext.create("Fixed offline isolated workspace fixture")
    stack.callback(context.close_commands)
    source = root / "source" / "failure_fixture.py"
    action = mode if mode in {"healthy", "nonzero", "descendant"} else "wait"
    python = (Path(sys.base_prefix) / "python.exe").resolve(strict=True)
    argv = [str(python), "-I", "-B", str(source), action]
    client = runtime._ensure_host_client() if host else runtime._ensure_client()
    wire = _Wire(client, argv, lost, guard)
    roots = [] if host else [{"path": str(source.parent), "access": "read_only"}]

    def approve(event: dict) -> None:
        if event["status"] != "pending":
            return
        d = event["details"]
        allow = (
            guard.is_running()
            and not step["approvals"]
            and (event["kind"], event["session_id"], event["run_id"], event["tool_call_id"])
            == ("command", SESSION, case, case)
            and d["execution"] == ("host_user" if host else "sandboxed")
            and d["argv"] == argv
            and Path(d["workdir"]) == scope.path
            and d["additional_roots"] == roots
            and (
                host
                or (d["network_access"] == "disabled" and d["filesystem_access"] == "read_write")
            )
        )
        if (
            broker.decide(
                event["request_id"],
                CommandApprovalDecision(allow),
                session_id=SESSION,
                run_id=case,
                expected_kind="command",
                expected_version=event["version"],
            )
            and allow
        ):
            step["approvals"] += 1

    broker.add_listener(approve)
    tool = (HostProcessStartTool if host else ExecCommandTool)(
        runtime,
        broker,
        base_env=_child_env(root),
        workspace_manager=manager,
        workspace_recovery=service,
        personal_skills_root=root / "skills",
    )
    args = {
        "argv": argv,
        "mode": "buffered",
        "timeout_seconds": 4 if mode == "timeout" else 18,
        "reason": "Fixed offline failure qualification",
        COMMAND_SESSION_ID_ARG: SESSION,
        COMMAND_RUN_ID_ARG: case,
        COMMAND_TOOL_CALL_ID_ARG: case,
        COMMAND_RUN_CONTEXT_ARG: context,
        COMMAND_SURFACE_ARG: "desktop_chat",
    }
    if not host:
        args["access"] = {
            "filesystem": "read_write",
            "network": "disabled",
            "additional_roots": roots,
        }
    # The runner owns the counter so it can verify the child's exact append under either identity.
    (scope.path / ("healthy" if mode == "healthy" else "starts")).touch(exist_ok=False)
    pool = stack.enter_context(ThreadPoolExecutor(max_workers=1))
    future = pool.submit(tool.invoke, args)
    release = scope.path / "release"
    if mode != "healthy":
        stack.callback(release.touch, exist_ok=True)

    def outcome() -> dict:
        raw = future.result(timeout=30)
        payload = json.loads(raw.text)
        keys = (*FIELDS, "error", "process_status", "sandbox_type", "retryable")
        step["tool"] = {k: payload.get(k) for k in keys} | {"is_error": raw.is_error}
        return step["tool"]

    def facts() -> dict:
        (p,) = runtime.snapshots(session_id=SESSION)
        require(p.tool_call_id == case and p.process_id == wire.process_id, "wrong_operation")
        row = {k: getattr(p, k) for k in FIELDS}
        row["host"] = any(
            r.operation_id == p.process_id for r in manager.store.unbounded_host_uses()
        )
        row["scope"] = any(
            r.operation_id == p.process_id and r.domain == domain
            for r in manager.store.snapshot(scope.key, scope.binding).uses
        )
        row["artifact"] = _artifact(manager, scope, p.process_id) is not None
        return row

    if mode != "healthy":
        _wait(lambda: _ready_pid(scope.path) or future.done(), "ready_timeout", 18)
        pid = _ready_pid(scope.path)
        if pid is None:
            outcome()
            raise ProbeFailure("fixture_not_started")
        require(wire.ack.wait(5), "no_real_ack")
        require((scope.path / "starts").read_bytes() == b"1", "missing_live_side_effect")
        step["startsWhileLive"] = 1
        observed = ObservedProcess(pid, job)
        stack.callback(observed.close)
        owner = client._process
        require(owner and owner.job, "missing_job")
        if lost:
            outcome()
            record = runtime.command_resource_record(wire.process_id)
            require(
                record.start_disposition == "may_have_started"
                and record.execution_result == "unknown"
                and record.dispatch_sealed
                and record.reconciliation_required,
                "missing_unknown_dispatch",
            )
            step["droppedAck"] = True
            step["beforeExit"] = {
                "execution": record.execution_result,
                "dispatch": record.start_disposition,
                "sealed": record.dispatch_sealed,
            }
        elif descendant:
            outcome()
        else:
            _wait(lambda: facts()["status"] == "running", "missing_running")
        start = time.monotonic()
        while True:
            row = facts()
            row.update(
                alive=observed.alive(),
                inner_job=observed.belongs_to(owner.job),
                idle=client.owned_scope_idle(),
                elapsed_ms=round((time.monotonic() - start) * 1000),
            )
            step["live"].append(row)
            _live(row, host, descendant)
            if not descendant or row["elapsed_ms"] >= 3250:
                break
            time.sleep(0.2)
        try:
            manager.begin_cleanup(scope, "premature-cleanup")
        except WorkspaceConflict as exc:
            step["blocked"] = exc.code
            require(
                exc.code == ("workspace_unbounded_host_in_use" if host else "workspace_in_use"),
                "unexpected_cleanup_blocker",
            )
        else:
            raise ProbeFailure("premature_cleanup")
        if mode == "cancel":
            context.close_commands("cancelled")
        elif mode == "server-loss":
            owner.kill()  # Only the already identified executor handle in this disposable Job.
            owner.wait(timeout=5)
            outcome()
            pending = step["disconnected"] = facts()
            require(
                pending["scope"]
                and not pending["artifact"]
                and pending["resource_state"] == "unverified",
                "early_disconnect_release",
            )
            runtime.close()
            require(client.resources_closed, "executor_job_still_live")
        elif mode != "timeout":
            release.touch(exist_ok=False)
        _wait(lambda: not observed.alive(), "live_after_stop", 15)
    result = outcome()
    require(wire.ack.is_set(), "missing_ack")
    step.update(processId=wire.process_id, sandboxType=wire.sandbox_type, dispatches=wire.starts)
    require(wire.sandbox_type == ("none" if host else "windowsRestrictedToken"), "wrong_identity")
    _wait(lambda: facts()["artifact"], "missing_post_exit", 20)
    final = step["final"] = facts()
    _check(case, result, final)
    artifact = _artifact(manager, scope, wire.process_id)
    usage = manager.inspect(scope)
    pid = _ready_pid(scope.path)
    require(pid is not None, "missing_final_ready_marker")
    # Primary leaves its one-byte start and private PID marker. Cleanup also signals release
    # before the healthy rerun; cancel, timeout and server loss settle without that signal.
    expected_files = (
        2 + int(mode not in {"cancel", "timeout", "server-loss"}) + int(mode == "healthy")
    )
    expected_bytes = 1 + len(str(pid)) + int(mode == "healthy")
    require(
        artifact is not None
        and artifact["usage_status"] == usage.status == "compliant"
        and (artifact["files"], artifact["bytes"]) == (usage.files, usage.bytes)
        and (usage.files, usage.bytes) == (expected_files, expected_bytes),
        "artifact_count_mismatch",
    )
    step["usage"] = {"files": usage.files, "bytes": usage.bytes}
    require(
        step["approvals"] == wire.starts == 1
        and (scope.path / "starts").read_bytes() == b"1"
        and (
            (scope.path / "healthy").read_bytes() == b"1"
            if mode == "healthy"
            else not (scope.path / "healthy").exists()
        ),
        "replay_or_missing_business",
    )
    step["verified"] = True
