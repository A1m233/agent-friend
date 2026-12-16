"""Isolated Windows host tool qualification, with an outer Job used only for cleanup."""

from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from .windows_job import ObservedProcess

ISOLATION_CASES = ("host-isolation-control", "host-isolation-descendant")
NORMAL_COMMANDS = 12
HOST_CASES = (
    "host-zero",
    "host-nonzero",
    "host-cancel",
    "host-timeout",
    "host-server-loss",
    "host-descendant",
    *ISOLATION_CASES,
)
SESSION = "host-probe"
FIELDS = ("status", "phase", "execution_result", "exit_code", "resource_state", "resource_evidence")


class ProbeFailure(Exception):
    pass


def require(value: object, code: str) -> None:
    if not value:
        raise ProbeFailure(code)


def check_result(case: str, tool: dict, final: dict) -> None:
    """The business outcome must survive both tool projection and resource retirement."""
    status = {
        "host-cancel": "cancelled",
        "host-timeout": "timed_out",
        "host-server-loss": "runtime_lost",
    }.get(case, "exited")
    execution = "unknown" if case == "host-server-loss" else "exited"
    for item in (tool, final):
        require(
            item["status"] == status and item["execution_result"] == execution, "business_status"
        )
        require(item["phase"] == "finished", "not_finished")
        if status == "exited":
            require(item["exit_code"] == (7 if case == "host-nonzero" else 0), "exit_code")
        elif status == "runtime_lost":
            require(item["exit_code"] is None, "invented_exit_code")
    require(tool["exit_code"] == final["exit_code"], "changed_exit_code")
    require(tool["process_status"] == status and tool["sandbox_type"] == "none", "tool_status")
    require(tool["is_error"] == (status != "exited" or tool["exit_code"] != 0), "tool_success")
    require(final["resource_state"] == "closed", "not_closed")
    expected = (
        "owned_scope_closed" if case == "host-server-loss" else "observed_exit_owned_scope_empty"
    )
    require(final["resource_evidence"] == expected, "closure_evidence")
    require(not final["host"] and not final["scope"], "reservation_not_released")


def check_live(row: dict, *, descendant: bool) -> None:
    require(row["alive"] and row["inner_job"] and not row["idle"], "native_lifetime")
    require(row["host"] and row["scope"], "premature_release")
    require(row["resource_state"] in {"active", "unverified"}, "premature_closure")
    if descendant:
        require(
            row["status"] == "exited"
            and row["exit_code"] == 0
            and row["resource_state"] == "unverified"
            and row["resource_evidence"] == "root_closed",
            "missing_live_descendant_window",
        )


def check_independent_results(targets: list[dict]) -> None:
    """Evaluate both observations only after collecting evidence of eventual recovery."""
    require(
        [step["case"] for step in targets] == ["host-healthy"] * NORMAL_COMMANDS + ["host-timeout"],
        "missing_isolation_targets",
    )
    require(
        len({step["tool"]["process_id"] for step in targets}) == len(targets),
        "duplicate_process",
    )
    for step in targets:
        for phase in ("before_release", "final"):
            try:
                check_result(step["case"], step["tool"], step[phase])
            except ProbeFailure as exc:
                step["failure"] = f"{phase}:{exc}"
                step["status"] = "failed"
                break
        else:
            step["status"] = "passed"
    require(all(step["status"] == "passed" for step in targets), "command_isolation_failed")


def _wait(predicate: Any, code: str, seconds: float = 8) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(0.025)
    raise ProbeFailure(code)


def run_host(case: str, executable: Path, root: Path, job_name: str) -> dict:
    from agent.approvals import ApprovalBroker
    from agent.command_runtime import CommandApprovalDecision, CommandRuntime, HostProcessStartTool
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

    require(case in HOST_CASES and root.name.startswith("af-host-lifecycle-"), "case_or_root")
    for key in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        "CODEX_HOME",
        "AGENT_FRIEND_DATA_DIR",
        "AGENT_FRIEND_LOG_DIR",
    ):
        require(Path(os.environ[key]).resolve().is_relative_to(root), "profile_not_isolated")
    result: dict[str, Any] = {"status": "failed", "forbidden_calls": [], "steps": []}
    manager = WorkspaceManager(root / "workspaces", root / "state")
    scopes = {SESSION: manager.ensure(manager.plan(SESSION))}
    python = Path(sys.base_prefix) / "python.exe"
    fixture = Path(__file__).with_name("fixture.py").resolve()

    def forbidden(*args: object, **kwargs: object) -> None:
        result["forbidden_calls"].append("sandbox_or_elevation")
        raise ProbeFailure("sandbox_or_elevation")

    def open_runtime(stack: ExitStack) -> tuple[Any, Any]:
        runtime = CommandRuntime(
            executable,
            codex_home=Path(os.environ["CODEX_HOME"]),
            execution_root=root / "execution",
            lifecycle_dir=root / "journal",
            diagnostics_path=root / "diagnostics.json",
        )
        runtime._perform_windows_sandbox_setup = forbidden
        runtime._setup_windows_sandbox = forbidden
        runtime._run_elevated_helper = forbidden
        runtime._ensure_client = forbidden
        service = WorkspaceRecoveryService(manager, runtime)
        stack.callback(service._executor.shutdown, wait=True)
        stack.callback(service.close)
        stack.callback(runtime.close)
        return runtime, service

    def check_launch(data: dict) -> None:
        starts = (root / data["call"] / "starts").read_bytes()
        data["starts"] = starts.count(b"1")
        require(data["approvals"] == 1 and starts == b"1", "replayed_or_missing")

    def check_cleanup_blocked(scope: Any, operation: str) -> str:
        try:
            manager.begin_cleanup(scope, operation)
        except WorkspaceConflict as exc:
            require(exc.code == "workspace_unbounded_host_in_use", "wrong_blocker")
            return exc.code
        raise ProbeFailure("cleanup_admitted")

    def observations(processes: list[Any]) -> dict:
        hosts = {r.operation_id for r in manager.store.unbounded_host_uses()}
        writers = {
            session: {
                r.operation_id
                for r in manager.store.snapshot(scope.key, scope.binding).uses
                if r.domain == "host"
            }
            for session, scope in scopes.items()
        }
        return {
            p.process_id: {
                **{k: getattr(p, k) for k in FIELDS},
                "host": p.process_id in hosts,
                "scope": p.process_id in writers[p.session_id],
            }
            for p in processes
        }

    def step(
        name: str,
        runtime: Any,
        service: Any,
        stack: ExitStack,
        *,
        session: str = SESSION,
        label: str | None = None,
    ) -> tuple[dict, ObservedProcess | None]:
        scope = scopes[session]
        call_id = label or name
        data: dict[str, Any] = {
            "case": name,
            "session": session,
            "call": call_id,
            "approvals": 0,
            "live": [],
        }
        result["steps"].append(data)
        folder = root / call_id
        folder.mkdir()
        argv = [str(python), "-I", "-B", str(fixture), name, str(folder)]
        broker = ApprovalBroker()
        context = ToolRunContext.create("isolated local host fixture")
        stack.callback(context.close_commands)
        run_id = "run-" + call_id

        def approve(event: dict[str, Any]) -> None:
            if event["status"] != "pending":
                return
            details = event["details"]
            allow = (
                event["kind"] == "command"
                and event["session_id"] == session
                and event["run_id"] == run_id
                and event["tool_call_id"] == call_id
                and details["execution"] == "host_user"
                and details["argv"] == argv
                and Path(details["workdir"]) == scope.path
                and data["approvals"] == 0
            )
            if (
                broker.decide(
                    event["request_id"],
                    CommandApprovalDecision(allow),
                    session_id=session,
                    run_id=run_id,
                    expected_kind="command",
                    expected_version=event["version"],
                )
                and allow
            ):
                data["approvals"] += 1

        broker.add_listener(approve)
        tool = HostProcessStartTool(
            runtime,
            broker,
            workspace_manager=manager,
            workspace_recovery=service,
            personal_skills_root=root / "skills",
        )
        args = {
            "argv": argv,
            "mode": "buffered",
            "timeout_seconds": 2 if name == "host-timeout" else 15,
            "reason": "Fixed offline lifecycle probe",
            COMMAND_SESSION_ID_ARG: session,
            COMMAND_RUN_ID_ARG: run_id,
            COMMAND_TOOL_CALL_ID_ARG: call_id,
            COMMAND_RUN_CONTEXT_ARG: context,
            COMMAND_SURFACE_ARG: "desktop_chat",
        }
        started = time.monotonic()
        future = pool.submit(tool.invoke, args)
        stack.callback((folder / "stop").touch)

        def outcome() -> dict:
            raw = future.result(timeout=18)
            payload = json.loads(raw.text)
            data.setdefault("elapsed_ms", round(1000 * (time.monotonic() - started)))
            process = payload.get("process", payload)
            info = {
                k: process.get(k) for k in (*FIELDS, "process_status", "sandbox_type", "process_id")
            }
            info.update(status=payload.get("status"), error=payload.get("error"))
            info["is_error"] = raw.is_error
            data["tool"] = info
            return info

        def snapshot() -> Any:
            rows = [p for p in runtime.snapshots(session_id=session) if p.tool_call_id == call_id]
            require(len(rows) <= 1, "duplicate_operation")
            return rows[0] if rows else None

        def facts() -> dict:
            p = snapshot()
            return observations([p])[p.process_id]

        descendant = name == "host-descendant"
        observed = None
        if name != "host-healthy":
            marker = folder / ("child.json" if descendant else "ready.json")
            _wait(lambda: marker.exists() or future.done(), "not_ready")
            if not marker.exists():
                outcome()
                raise ProbeFailure("fixture_not_started")
            observed = ObservedProcess(
                json.loads(marker.read_text(encoding="utf-8"))["pid"], job_name
            )
            stack.callback(observed.close)
            if descendant:
                outcome()
            else:
                _wait(lambda: snapshot() and snapshot().status == "running", "not_running")
            p = snapshot()
            client = runtime._processes[p.process_id].client
            require(
                client is not None and client.instance_id == p.executor_instance_id, "wrong_job"
            )
            owner = client._process
            require(owner is not None and owner.job, "job_missing")
            start = time.monotonic()
            while True:
                row = facts()
                row.update(
                    inner_job=observed.belongs_to(owner.job),
                    idle=client.owned_scope_idle(),
                    alive=observed.alive(),
                    elapsed_ms=round(1000 * (time.monotonic() - start)),
                )
                data["live"].append(row)
                check_live(row, descendant=descendant)
                if not descendant or case in ISOLATION_CASES or row["elapsed_ms"] >= 3250:
                    break
                time.sleep(0.2)
            data["cleanup_blocker"] = check_cleanup_blocked(scope, "premature-cleanup")
            if name == "host-cancel":
                context.close_commands("cancelled")
            elif name == "host-server-loss":
                # Terminate only the exact executor handle of this isolated Job.
                owner.kill()
                owner.wait(timeout=5)
            elif name != "host-timeout" and not (descendant and case in ISOLATION_CASES):
                (folder / "stop").touch()
        tool_result = outcome()
        require(tool_result["process_id"] == snapshot().process_id, "mismatched_operation")
        data["executor"] = snapshot().executor_instance_id
        check_launch(data)
        if case in ISOLATION_CASES and descendant:
            return data, observed
        if name == "host-server-loss":
            pending = data["disconnected"] = facts()
            pending["alive"] = observed.alive()
            require(
                pending["host"] and pending["scope"] and pending["resource_state"] == "unverified",
                "lost_transport_discharged",
            )
            runtime.close()
            data["client_closed"] = client.resources_closed
            require(client.resources_closed, "job_not_closed")
        if observed:
            _wait(lambda: not observed.alive(), "fixture_still_alive")
            data["native_exit"] = True
        if case in ISOLATION_CASES:
            return data, observed

        def settled() -> bool:
            final = data["final"] = facts()
            return final["resource_state"] == "closed" and not (final["scope"] or final["host"])

        _wait(settled, "not_settled")
        check_result(name, tool_result, data["final"])
        check_launch(data)
        require(
            not manager.store.unbounded_host_uses()
            and not manager.store.snapshot(scope.key, scope.binding).uses,
            "unexpected_reservation",
        )
        data["status"] = "passed"
        return data, observed

    def isolation(runtime: Any, service: Any, stack: ExitStack) -> None:
        peer = None
        child = None
        if case == "host-isolation-descendant":
            other = "host-peer"
            scopes[other] = manager.ensure(manager.plan(other))
            peer, child = step("host-descendant", runtime, service, stack, session=other)
            require(child is not None, "missing_descendant")
        targets = [
            step("host-healthy", runtime, service, stack, label=f"normal-{i}")[0]
            for i in range(NORMAL_COMMANDS)
        ]
        targets.append(step("host-timeout", runtime, service, stack)[0])

        def observe(phase: str) -> bool:
            snapshots = {p.process_id: p for p in runtime.snapshots()}
            rows = observations(list(snapshots.values()))
            for item in result["steps"]:
                p = snapshots[item["tool"]["process_id"]]
                require(
                    (p.session_id, p.run_id, p.tool_call_id, p.executor_instance_id)
                    == (item["session"], "run-" + item["call"], item["call"], item["executor"]),
                    "wrong_operation",
                )
                item[phase] = rows[p.process_id]
            return all(
                item[phase]["resource_state"] == "closed"
                and not item[phase]["host"]
                and not item[phase]["scope"]
                for item in result["steps"]
            )

        # The healthy calls have already had the entire timeout interval to settle.
        # Record failures before stopping the unrelated child, then let it exit normally.
        observe("before_release")
        result["host_uses_before_release"] = len(manager.store.unbounded_host_uses())
        if peer and child:
            client = runtime._processes[peer["tool"]["process_id"]].client
            require(client is not None and client.instance_id == peer["executor"], "wrong_job")
            result["other_session_blocker"] = check_cleanup_blocked(
                scopes[SESSION], "other-session-cleanup"
            )
            live = {
                **peer["before_release"],
                "inner_job": child.belongs_to(client._process.job),
                "idle": client.owned_scope_idle(),
                "alive": child.alive(),
            }
            peer["live"].append(live)
            check_live(live, descendant=True)
        released = time.monotonic()
        if peer and child:
            (root / peer["call"] / "stop").touch()
            _wait(lambda: not child.alive(), "fixture_still_alive")
            peer["native_exit"] = True
        _wait(lambda: observe("final"), "not_settled")
        result["settle_ms"] = round(1000 * (time.monotonic() - released))
        for item in result["steps"]:
            check_launch(item)
        require(
            not manager.store.unbounded_host_uses()
            and all(not manager.store.snapshot(s.key, s.binding).uses for s in scopes.values()),
            "unexpected_reservation",
        )
        if peer:
            check_result(peer["case"], peer["tool"], peer["final"])
            peer["status"] = "passed"
        check_independent_results(targets)

    try:
        with ThreadPoolExecutor(max_workers=1) as pool, ExitStack() as stack:
            runtime, service = open_runtime(stack)
            if case in ISOLATION_CASES:
                isolation(runtime, service, stack)
            else:
                step(case, runtime, service, stack)
                if case == "host-server-loss":
                    stack.close()
                    runtime, service = open_runtime(stack)
                step("host-healthy", runtime, service, stack)
        require(not result["forbidden_calls"], "sandbox_or_elevation")
        result["status"] = "passed"
    except Exception as exc:
        result["failure"] = str(exc) if isinstance(exc, ProbeFailure) else type(exc).__name__
        result["winerror"] = getattr(exc, "winerror", None)
        frame = exc.__traceback__
        result["frames"] = []
        while frame is not None:
            result["frames"].append([Path(frame.tb_frame.f_code.co_filename).name, frame.tb_lineno])
            frame = frame.tb_next
    return result
