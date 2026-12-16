"""Qualify command and attachment access while an unrelated directory stays private."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

from . import consumer, production, reliability

HERE = Path(__file__).resolve().parent
REPOSITORY = HERE.parents[2]
AGENT = production.SOURCE.parent
HISTORICAL = "qualification-190-historical"
NEW = "qualification-190-new-output"
STAGING = "qualification-190-consumer-staging"


def sources() -> list[Path]:
    return [
        HERE.parent / "run.py",
        HERE / "probe.py",
        Path(__file__),
        HERE / "production.py",
        HERE / "production_fixture.py",
        *sorted(production.SOURCE.glob("*.py")),
        HERE / "reliability.py",
        REPOSITORY / "agent_bridge/src/agent_bridge/routes/workspace_maintenance.py",
        REPOSITORY / "agent_bridge/src/agent_bridge/routes/workspace_recovery.py",
        *(
            AGENT / "command_runtime" / file
            for file in (
                "tools.py",
                "preparation.py",
                "runtime.py",
                "recovery.py",
                "workspace.py",
                "models.py",
                "exec_server.py",
                "executors.py",
                "network.py",
            )
        ),
        *(
            AGENT / "command_runtime" / "lifecycle" / file
            for file in ("store.py", "process.py", "windows.py", "boot.py")
        ),
        AGENT / "approvals/broker.py",
        AGENT / "paths.py",
        AGENT / "tool_runtime/context.py",
        AGENT / "sessions/session.py",
        AGENT / "sessions/store.py",
        AGENT / "sessions/manager.py",
        HERE / "consumer.py",
        *consumer.sources(AGENT),
    ]


def archive_name(path: Path) -> str:
    return path.relative_to(REPOSITORY).as_posix()


def require(ok: object, code: str) -> None:
    if not ok:
        raise RuntimeError("workspace_workflow_" + code)


def until(label: str, sample: Callable[[], Any], timeout: float = 45) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = sample()
        if value is not None:
            return value
        time.sleep(0.15)
    raise RuntimeError("workspace_workflow_timeout_" + label)


def run(
    runtime: Any, python: Path, root: Path, report: dict[str, Any], env: dict[str, str]
) -> None:
    try:
        _run(runtime, python, root, report, env)
    finally:
        runtime.close()


def _run(
    runtime: Any, python: Path, root: Path, report: dict[str, Any], env: dict[str, str]
) -> None:
    from agent.approvals import ApprovalBroker
    from agent.command_runtime.models import CommandApprovalDecision
    from agent.command_runtime.runtime import managed_network_request, sandbox_context
    from agent.command_runtime.tools import (
        COMMAND_RUN_CONTEXT_ARG,
        COMMAND_RUN_ID_ARG,
        COMMAND_SESSION_ID_ARG,
        COMMAND_SURFACE_ARG,
        COMMAND_TOOL_CALL_ID_ARG,
        ExecCommandTool,
        HostProcessStartTool,
    )
    from agent.session_workspaces.manager import WorkspaceManager
    from agent.session_workspaces.recovery import WorkspaceRecoveryService
    from agent.tool_runtime.context import ToolRunContext

    from agent import JsonlSessionStore, Session

    require(
        root == root.resolve()
        and root.parent == Path(tempfile.gettempdir()).resolve()
        and root.name.startswith("af-workspace-qualification-"),
        "fixture_root",
    )
    require(python.resolve() == (Path(sys.base_prefix) / "python.exe").resolve(), "interpreter")
    require(runtime.windows_sandbox_ready, "sandbox_not_ready")
    hashes = {archive_name(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources()}
    require(report["source_files"] == hashes, "input_hash_changed")
    check_reliability = report["case"] in {"reliability", "reliability-capture"}
    capture = report["case"] in {"workflow", "reliability-capture"}
    facts: dict[str, Any] = {
        "source_sha256": hashes,
        "operations": [],
        "approvals": [],
        "cleanup": {},
        "fault_source": "restricted_identity_private_directory_same_volume_move",
        "desktop_capture": capture,
        "maa_dry_run_requested": not check_reliability,
    }
    report["workflow"] = facts
    counters = root / "workflow-counter"
    counters.mkdir()
    counter = counters / "count.txt"
    counter.write_text("0", encoding="ascii")
    supplies = root / "workflow-fixture-source"
    supplies.mkdir()
    for source in [
        HERE / "production_fixture.py",
        *(production.SOURCE / name for name in production.WORKER_FILES),
    ]:
        target = supplies / source.name
        shutil.copyfile(source, target)
        require(
            hashlib.sha256(target.read_bytes()).hexdigest() == hashes[archive_name(source)],
            "fixture_source_changed",
        )
    fixture_argv = [str(python), "-I", "-B", str(supplies / "production_fixture.py")]
    manager = WorkspaceManager(root / "command-workspaces", root / "workflow-state")
    store = JsonlSessionStore(root / "workflow-sessions")
    allowed: dict[str, tuple[str, str, bool]] = {}
    service: WorkspaceRecoveryService | None = None
    success = False
    broker = ApprovalBroker()

    def authorize(event: dict[str, object]) -> None:
        call = str(event.get("tool_call_id", ""))
        if event.get("status") != "pending" or call not in allowed:
            return
        session_id, run_id, approve = allowed[call]
        if (event.get("session_id"), event.get("run_id"), event.get("kind")) != (
            session_id,
            run_id,
            "command",
        ):
            return
        if broker.decide(
            str(event["request_id"]),
            CommandApprovalDecision(approve),
            session_id=session_id,
            run_id=run_id,
            expected_kind="command",
            expected_version=int(str(event["version"])),
        ):
            facts["approvals"].append(call)

    broker.add_listener(authorize)

    def closed(sid: str, pid: str) -> Any:
        for item in runtime.snapshots(session_id=sid):
            if item.process_id == pid and item.resource_state == "closed":
                return item
        return None

    def released(sid: str) -> bool | None:
        scope = scopes[sid]
        if (
            manager.store.snapshot(scope.key, scope.binding).uses
            or manager.store.unbounded_host_uses()
        ):
            return None
        require(
            not list(manager.store.directory.glob("workspace-artifacts-*.json")), "post_exit_scan"
        )
        return True

    def invoke(
        sid: str,
        call: str,
        argv: list[str],
        roots: list[dict[str, str]],
        *,
        writable: bool,
        host: bool = False,
        request: dict[str, Any] | None = None,
        read_result: Callable[[dict[str, Any], Any], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        require(service is not None, "missing_service")
        tool = (HostProcessStartTool if host else ExecCommandTool)(
            runtime,
            broker,
            base_env=env,
            workspace_manager=manager,
            workspace_recovery=service,
            personal_skills_root=root / "consumer-skills",
        )
        if host:
            require(not roots and request is None, "host_argv_only")
        access = (
            {}
            if host
            else {
                "access": {
                    "filesystem": "read_write" if writable else "read_only",
                    "network": "disabled",
                    "additional_roots": roots,
                }
            }
        )
        run_id = "run-" + call
        allowed[call] = (sid, run_id, True)
        context = ToolRunContext.create("Fixed workspace qualification")
        try:
            result = tool.invoke(
                {
                    **(request if request is not None else {"argv": argv}),
                    "mode": "buffered",
                    "timeout_seconds": 20,
                    **access,
                    COMMAND_SESSION_ID_ARG: sid,
                    COMMAND_RUN_ID_ARG: run_id,
                    COMMAND_TOOL_CALL_ID_ARG: call,
                    COMMAND_SURFACE_ARG: "desktop_chat",
                    COMMAND_RUN_CONTEXT_ARG: context,
                }
            )
            data: dict[str, Any] = json.loads(result.text)
            if call == "maa-original":
                facts["consumers"]["maa_dry_run"].update(consumer.maa_result(data))
            if read_result is not None and not result.is_error:
                # The next consumer uses the same turn's read capability. Wait
                # for native closure and the release of the exact writer lease.
                producers = [
                    s
                    for s in runtime.snapshots(session_id=sid)
                    if s.tool_call_id == call and s.tool_name == "exec_command"
                ]
                require(len(producers) == 1, "one_image_producer")
                producer = producers[0].process_id
                until("image_producer_closed", lambda: closed(sid, producer))
                until("image_writer_release", lambda: released(sid))
                facts["consumers"][call] = read_result(data, context)
        finally:
            allowed.pop(call, None)
            context.close_commands("fixture_finished")
        matches = [
            s
            for s in runtime.snapshots(session_id=sid)
            if s.tool_call_id == call and s.tool_name == tool.name
        ]
        facts["operations"].append(
            {
                "action": call,
                "tool": tool.name,
                "session": sid,
                "business_start_count": len(matches),
                "result": {
                    k: data[k]
                    for k in (
                        "error",
                        "stage",
                        "message",
                        "workspace",
                        "process_status",
                        "execution_result",
                        "stdout",
                        "stderr",
                        "sandbox_type",
                        "exit_code",
                        "phase",
                        "resource_state",
                        "resource_evidence",
                        "semantic_status",
                        "status",
                    )
                    if k in data and not (call.startswith("maa-") and k in ("stdout", "stderr"))
                },
                "counter": int(counter.read_text(encoding="ascii")),
            }
        )
        require(
            (
                (not result.is_error and data.get("exit_code") == 0)
                or (
                    call == "maa-original"
                    and data.get("exit_code") == 1
                    and facts["consumers"]["maa_dry_run"]["program_result"]
                    in {"maa_network_denied", "maa_name_resolution_failed"}
                )
            )
            and data.get("execution_result") == "exited"
            and data.get("sandbox_type") == ("none" if host else "windowsRestrictedToken"),
            "public_command_" + call,
        )
        require(len(matches) == 1 and facts["approvals"].count(call) == 1, "business_count_" + call)
        pid = matches[0].process_id
        settled = until("closure_" + call, lambda: closed(sid, pid))
        facts["operations"][-1].update(
            process_id=pid, final_resource_evidence=settled.resource_evidence
        )
        until("writer_release_" + call, lambda: released(sid))
        return data

    scopes = {}
    consumers = None

    try:
        for sid in (HISTORICAL, NEW, STAGING):
            store.create(Session.new("Qualification", "default", "offline/fixture", session_id=sid))
            scopes[sid] = manager.ensure(manager.plan(sid))
        historical = scopes[HISTORICAL]
        identity_argv = [
            str(Path(os.environ["SYSTEMROOT"]) / "System32/whoami.exe"),
            "/user",
            "/fo",
            "csv",
            "/nh",
        ]

        def setup_fixture(
            sid: str, call: str, argv: list[str], extra: tuple[tuple[Path, bool], ...]
        ) -> Any:
            cwd = scopes[sid].path
            identity_check = call == "managed-identity"
            if identity_check:
                require(argv == identity_argv and not extra, "identity_probe_shape")
                require(
                    managed_network_request(True, env)["enforceManagedNetwork"] is True,
                    "managed_network_missing",
                )
            created = runtime.start_process(
                argv=tuple(argv),
                workdir=cwd,
                env=env | {key: str(cwd) for key in ("TEMP", "TMP", "TMPDIR")},
                mode="buffered",
                session_id=sid,
                run_id=call,
                tool_call_id=call,
                sandbox=sandbox_context(
                    workdir=cwd,
                    writable=True,
                    additional_roots=extra,
                    network_enabled=identity_check,
                ),
            )
            completed = runtime.wait(
                created.process_id, session_id=sid, run_id=call, timeout_seconds=30
            )
            require(
                completed.exit_code == 0 and completed.sandbox_type == "windowsRestrictedToken",
                call,
            )
            until(call + "_closed", lambda: closed(sid, created.process_id))
            return completed

        # Let the backend establish normal access to the empty command workspace
        # before the host publishes an attachment. Its inputs never move.
        setup_fixture(
            HISTORICAL, "initialize-historical-root", [str(python), "-I", "-B", "-c", "pass"], ()
        )
        service = WorkspaceRecoveryService(manager, runtime)
        require(service.available, "service_unavailable")
        consumers = consumer.Consumers(root, store, manager, HISTORICAL)
        facts["consumers"] = {"scope": "mixed live root; host cache remains in place throughout"}
        if not check_reliability:
            maa = consumer.maa_argv()
            maa_roots = consumer.maa_config_roots(maa)
        cached_inputs = historical.path / "inputs"
        cached_identity = cached_inputs.stat()
        created = setup_fixture(STAGING, "historical-fixture", fixture_argv, ((supplies, False),))
        facts["historical_fixture"] = {
            "process_id": created.process_id,
            "exit_code": created.exit_code,
            "sandbox_type": created.sandbox_type,
            "stdout": created.stdout_tail.decode("utf-8", errors="replace"),
        }
        destination = historical.path / "private"
        require(
            destination.parent == scopes[HISTORICAL].path and not destination.exists(),
            "fixture_destination",
        )
        moved = setup_fixture(
            STAGING,
            "move-private-fixture",
            [
                str(python),
                "-I",
                "-B",
                "-c",
                "import os,sys; os.rename('private', sys.argv[1])",
                str(destination),
            ],
            ((historical.path, True),),
        )
        facts["historical_fixture"]["move_exit_code"] = moved.exit_code
        if not check_reliability:
            identity = setup_fixture(HISTORICAL, "managed-identity", identity_argv, ())
            rows = list(
                csv.reader(io.StringIO(identity.stdout_tail.decode("ascii", errors="replace")))
            )
            require(
                len(rows) == 1 and len(rows[0]) == 2 and rows[0][1].startswith("S-1-5-21-"),
                "identity_evidence",
            )
            offline_sid = json.loads(created.stdout_tail)["actor_sid"]
            facts["identity_comparison"] = {
                "command": "whoami /user /fo csv /nh",
                "network_enabled": True,
                "enforceManagedNetwork": True,
                "same_sid_as_offline_fixture": rows[0][1] == offline_sid,
                "same_sid_as_host": rows[0][1] == report["host_sid"],
                "network_workload_invoked": False,
            }
        require(cached_identity.st_ino == cached_inputs.stat().st_ino, "cache_directory_changed")
        require(production._denied(destination, directory=True), "initial_host_denial")
        facts["initial_enumeration_denied"] = True
        consumers.bind_recovery(service)

        count_argv = [
            str(python),
            "-I",
            "-B",
            "-c",
            "import pathlib,sys; p=pathlib.Path(sys.argv[1]); n=int(p.read_text(encoding='ascii'))+1; p.write_text(str(n),encoding='ascii'); print(n)",
            str(counter),
        ]
        count_roots = [{"path": str(counters), "access": "read_write"}]
        invoke(HISTORICAL, "original-write", count_argv, count_roots, writable=True)
        require(counter.read_bytes() == b"1", "counter_after_command")
        facts["consumers"]["attachments_with_private_sibling"] = consumers.available_attachments()
        if check_reliability:
            host_counter = counters / "host-count.txt"
            host_counter.write_text("0", encoding="ascii")
            host_argv = [*count_argv[:-1], str(host_counter)]
            invoke(HISTORICAL, "original-host", host_argv, [], writable=True, host=True)
            require(host_counter.read_bytes() == b"1", "host_counter_after_command")
            control = invoke(
                STAGING,
                "independent-session",
                [str(python), "-I", "-B", "-c", "print(191)"],
                [],
                writable=True,
            )
            require(control.get("stdout", "").strip() == "191", "independent_session")
            facts["maintenance"] = reliability.verify_available(store, service, HISTORICAL)
            service.close()
            manager = WorkspaceManager(root / "command-workspaces", root / "workflow-state")
            store = JsonlSessionStore(root / "workflow-sessions")
            service = WorkspaceRecoveryService(manager, runtime)
            consumers.bind_recovery(service, reopened_sessions=store)
            facts["reopened"] = reliability.verify_available(store, service, HISTORICAL)
            require(
                host_counter.read_bytes() == counter.read_bytes() == b"1",
                "service_reopen_replayed_business",
            )
            require(
                manager.plan(HISTORICAL).existing_binding == historical.binding
                and production._denied(destination, directory=True),
                "historical_root_changed",
            )
        if not check_reliability:
            facts["consumers"]["maa_dry_run"] = {
                "argv": ["maa", *maa[1:]],
                "executable_sha256": hashlib.sha256(Path(maa[0]).read_bytes()).hexdigest(),
            }
            invoke(HISTORICAL, "maa-original", maa, maa_roots, writable=True)

        attachment = consumers.verified_attachment()
        read = invoke(
            HISTORICAL,
            "read-working-copy",
            [
                str(python),
                "-I",
                "-B",
                "-c",
                "import hashlib,pathlib,sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())",
                attachment["relative_path"],
            ],
            [],
            writable=False,
        )
        require(read.get("stdout", "").strip() == attachment["sha256"], "business_attachment_hash")
        facts["consumers"]["attachment_while_private"] = {"business_sha256": attachment["sha256"]}
        invoke(
            NEW,
            "new-output",
            fixture_argv,
            [{"path": str(supplies), "access": "read_only"}],
            writable=True,
        )
        new_private = scopes[NEW].path / "private"
        require(production._denied(new_private, directory=True), "private_output_missing")
        facts["new_output"] = {"enumerationDenied": True}
        next_result = invoke(
            NEW,
            "next-command",
            [str(python), "-I", "-B", "-c", "print('workspace-ready')"],
            [],
            writable=True,
        )
        require(
            next_result.get("stdout", "").strip() == "workspace-ready"
            and counter.read_bytes() == b"1",
            "next_command",
        )
        if check_reliability:
            require(host_counter.read_bytes() == b"1", "host_business_replayed")
        if capture:
            invoke(
                HISTORICAL,
                "screenshot-original",
                [],
                [],
                writable=True,
                request=consumers.screenshot_request(),
                read_result=consumers.read_screenshot,
            )
            require(
                facts["consumers"]["screenshot-original"].get("actual_read") == "verified",
                "screenshot_delivery",
            )
        require(
            production._denied(destination, directory=True)
            and production._denied(new_private, directory=True)
            and cached_identity.st_ino == cached_inputs.stat().st_ino,
            "unexpected_repair_or_cache_replacement",
        )
        success = True
    finally:
        try:
            # Do not reclaim a fixture while command or maintenance outcomes are
            # unknown. The outer runner reports the retained disposable root.
            if success and service is not None:
                for sid, scope in scopes.items():
                    with manager.deleting_session(
                        sid,
                        session_exists=partial(store.exists, sid),
                        grant_for_cleanup=service.grant_for_cleanup,
                    ):
                        store.delete(sid)
                    facts["cleanup"][sid] = manager.store.cleanup_status(scope.key)
                    require(not scope.path.exists(), "fixture_remains")
                require(
                    consumers is not None and consumers.assets_survive(screenshot=capture),
                    "retained_consumer_assets",
                )
                facts["consumers"]["assets_after_workspace_cleanup"] = True
            else:
                facts["cleanup"]["status"] = "retained_unqualified_fixture"
        finally:
            if consumers is not None:
                consumers.skills.stop()
            if service is not None:
                service.close()
    changed = [
        name
        for name, digest in hashes.items()
        if hashlib.sha256((REPOSITORY / name).read_bytes()).hexdigest() != digest
    ]
    facts["changed_sources_during_run"] = changed
    require(not changed, "source_changed_during_run")
    report.update(
        status="completed",
        qualification=(
            "native_workspace_host_and_sandbox_service_reopen_verified"
            if check_reliability
            else "native_workspace_command_and_consumer_results_observed"
        ),
    )
