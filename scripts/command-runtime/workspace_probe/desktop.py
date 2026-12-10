"""Operator-driven installer-smoke GUI qualification. No production or elevation entry."""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from .desktop_provider import MATCH, TITLE, Scenario, serve
from .desktop_runtime import STARTUP_LIMIT, Desktop, DesktopFailure
from .identity_guard import _event_name
from .worker import Native, require

CONTROLS = ("status", "seed", "restart", "stop")


def _emit(value: dict[str, Any]) -> None:
    print(json.dumps(value), flush=True)


def _error(error: Exception) -> dict[str, Any]:
    if isinstance(error, DesktopFailure):
        return {**_error(error.primary), "cleanup": error.cleanup}
    return {
        "status": "blocked",
        "errorType": type(error).__name__,
        "winerror": getattr(error, "winerror", None),
        "reason": str(error)
        if type(error) in (ValueError, RuntimeError)
        and re.fullmatch(r"[A-Za-z -]{3,90}", str(error))
        else "check qualification stage",
    }


def _check_receipt(receipt: dict[str, Any], nonce: str, sid: str, facts: dict[str, Any]) -> None:
    require(
        (
            receipt["fixture_id"],
            receipt["session_id"],
            receipt["source_build"],
            receipt["source_shell"],
            receipt["capability"],
        )
        == (nonce, sid, facts["build_id"], facts["shell_sha256"], "count")
        and receipt["restricted"] is True
        and receipt["elevated"] is False
        and set(receipt["bindings"]) == {"private", "private/selected.bin", "private/other.bin"},
        "fixture identity mismatch",
    )


def _live_guard(data: Path, plan: str, build: str) -> Any:
    import psutil
    import win32event
    from admin_probe.scenario import bounded_json
    from agent.session_workspaces import native

    name = _event_name(plan)
    directory = data / "command-runtime" / ("qualification-" + plan)
    with native.pin_root(directory):
        start = bounded_json(directory / "started.json")
        ready = bounded_json(directory / "ready.json")
        require(
            start["plan"] == plan
            and start["build"] == build
            and ready["shareChecks"] == 8
            and not os.path.lexists(directory / "closed.json"),
            "inactive identity guard",
        )
        process = psutil.Process(ready["pid"])
        argv = process.cmdline()
        require(
            "workspace-identity-guard" in argv and "hold" in argv and plan in argv,
            "guard process mismatch",
        )
        win32event.OpenEvent(0x100000, False, name).Close()  # SYNCHRONIZE, never signal cleanup
        return process


def _create_session(directory: Path, sid: str, model: str) -> None:
    from agent import BUILTIN_DEFAULT_PERSONA_ID, JsonlSessionStore, Session

    session = Session.new(
        title="AF191 " + sid,
        persona="default",
        model=model,
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        session_id=sid,
    )
    require([event.type for event in session.events] == ["session_meta"], "unexpected seed events")
    JsonlSessionStore(directory).create(session)  # The store refuses to overwrite an existing sid.


def _python_evidence(session: Any, call: dict[str, Any]) -> dict[str, Any]:
    # The successful command projection omits environment diagnostics. Read the original
    # receipt for this exact request without exporting command output or session content.
    events = [
        e
        for e in session.events
        if e.type in {"tool_call_request", "tool_call_result"}
        and e.payload.get("tool_call_id") == call["id"]
    ]
    require(
        [e.type for e in events] == ["tool_call_request", "tool_call_result"],
        "missing or duplicate Python receipt",
    )
    request, result = events
    require(
        request.meta.get("run_id")
        and request.meta["run_id"] == result.meta.get("run_id")
        and request.payload.get("event_tool_call_id")
        and request.payload["event_tool_call_id"] == result.payload.get("event_tool_call_id")
        and request.payload.get("tool_name") == result.payload.get("tool_name") == "exec_command"
        and request.payload.get("args") == json.loads(call["function"]["arguments"]),
        "Python receipt identity mismatch",
    )
    payload = json.loads(result.payload["content"])
    require(isinstance(payload, dict), "invalid Python result")
    environment = payload.get("execution_environment")
    managed = isinstance(environment, dict) and environment.get("provider") == "python"
    revision = environment.get("environment_revision") if managed else None
    code = payload.get("exit_code")
    return {
        "exitCode": code if type(code) is int else None,
        "environmentRevision": revision if type(revision) is int else None,
        "verified": (
            result.payload.get("is_error") is False
            and result.payload.get("executed") is True
            and payload.get("status") == payload.get("execution_result") == "exited"
            and payload.get("sandbox_type") == "windowsRestrictedToken"
            and type(code) is int
            and code == 0
            and type(revision) is int
            and revision == 0
            and isinstance(payload.get("stdout"), str)
            and payload["stdout"].strip() == MATCH
        ),
    }


def _send(directory: Path, action: str) -> dict[str, Any]:
    import psutil
    from admin_probe.scenario import bounded_json

    lease = bounded_json(directory / "controller.json")
    owner = psutil.Process(lease["pid"])
    require(
        owner.create_time() == lease["created"] and not (directory / "closed.json").exists(),
        "desktop controller not live",
    )
    request = f"request-{action}-{uuid4().hex}"
    (directory / request).touch(exist_ok=False)
    deadline = time.monotonic() + 100 + (STARTUP_LIMIT if action == "restart" else 0)
    while not (directory / (request + ".done")).exists():
        require(owner.is_running() and time.monotonic() < deadline, "controller did not reply")
        time.sleep(0.15)
    return bounded_json(directory / (request + ".json"))


def _reply(directory: Path, name: str, response: dict[str, Any]) -> None:
    from admin_probe.scenario import write_new

    write_new(directory / (name + ".json"), response)
    (directory / (name + ".done")).touch(exist_ok=False)


def _controller(
    directory: Path,
    desktop: Desktop,
    guard: Any,
    sid: str,
    scope: Path,
    binding: Any,
    nonce: str,
    data: Path,
) -> None:
    import psutil
    from admin_probe.scenario import write_new
    from agent.session_workspaces import native
    from agent.session_workspaces.usage import scan_usage
    from windows_shell_paths import shell_folder

    from .desktop_counter import DesktopCounters

    seeded = False
    cmd = shell_folder(37) / "cmd.exe"
    require(cmd.is_file(), "system command interpreter missing")

    def ready(kind: str, recovered: bool) -> bool:
        # Never reenter the Bridge while it is waiting on this provider.
        if not seeded or not guard.is_running() or not desktop.bridge_ready():
            return False
        with native.pin_root(scope, expected=binding) as pinned:
            if os.path.lexists(scope / peer.counters[kind]):
                return False
            usage = scan_usage(scope)
            if recovered:
                if usage.status != "compliant" or (
                    kind == "python"
                    and counters.counts(pinned) != {"host": 1, "exec": 1, "python": 0}
                ):
                    return False
                counters.prepare(pinned, kind)
                return True
            return bool(usage.failure and usage.failure.kind == "access_denied")

    peer = Scenario(nonce, cmd, ready)

    def status() -> dict[str, Any]:
        snapshot = peer.snapshot()
        with native.pin_root(scope, expected=binding) as pinned:
            observed = counters.counts(pinned)
            usage = scan_usage(scope)
        python = None
        if "python_healthy" in snapshot["settled"]:
            from agent import JsonlSessionStore

            with native.pin_root(data / "sessions"):
                session = JsonlSessionStore(data / "sessions").load(sid)
                python = _python_evidence(session, peer.calls["python_healthy"])
            python["verified"] = (
                python["verified"]
                and observed == {"host": 1, "exec": 1, "python": 1}
                and usage.status == "compliant"
            )
        return {
            "status": "running",
            **desktop.status(),
            "guardAlive": guard.is_running(),
            "usage": usage.status,
            "counts": observed,
            "managedPython": python,
            "provider": snapshot,
            "seeded": seeded,
            "session": sid,
            **connection,
        }

    controller = {"pid": os.getpid(), "created": psutil.Process().create_time()}
    write_new(directory / "controller.json", controller)
    write_new(directory / "loopback.json", {"key": peer.key})
    seen: set[str] = set()
    with DesktopCounters(nonce, scope, binding) as counters, serve(peer) as port:
        connection = {
            "baseUrl": f"http://127.0.0.1:{port}/v1",
            "connectionTitle": TITLE,
            "model": peer.model,
            "prompts": peer.prompts,
            "directory": str(directory),
        }
        with desktop.cleanup_on_failure():
            require(guard.is_running(), "identity guard ended")
            desktop.launch()
            initial = status()
            write_new(directory / "running.json", initial)
            _emit(initial)
            while True:
                pending = next(
                    (
                        p
                        for p in directory.glob("request-*")
                        if p.name not in seen
                        and re.fullmatch(r"request-(status|seed|restart|stop)-[a-f0-9]{32}", p.name)
                    ),
                    None,
                )
                if pending is None:
                    time.sleep(0.2)
                    continue
                seen.add(pending.name)
                action = pending.name.split("-")[1]
                try:
                    if action == "stop":
                        closed = desktop.close()
                        break
                    require(guard.is_running(), "identity guard ended")
                    if action == "seed":
                        require(not seeded, "session already seeded")
                        model_id = desktop.model(peer.model)
                        with (
                            native.pin_root(scope, expected=binding),
                            native.pin_root(data / "sessions"),
                        ):
                            usage = scan_usage(scope)
                            require(
                                usage.failure and usage.failure.kind == "access_denied",
                                "expected initial access fault",
                            )
                            _create_session(data / "sessions", sid, model_id)
                        seeded = True
                    if action == "restart":
                        desktop.close()
                        require(guard.is_running(), "identity guard ended")
                        desktop.launch()
                    response = status()
                except Exception as error:
                    response = _error(error)
                _reply(directory, pending.name, response)
    final = {
        "status": "closed",
        "providerClosed": True,
        "provider": peer.snapshot(),
        "desktop": closed,
    }
    write_new(directory / "closed.json", final)
    _reply(directory, pending.name, final)
    _emit(final)


def _run(args: argparse.Namespace) -> bool:
    from admin_probe.bootstrap import PROFILE, REPO, ancestry, candidate, require_qualified
    from admin_probe.scenario import bounded_json, workspace, write_new
    from install_contract import validate_profile_isolation
    from installer_smoke import _windows_paths
    from paths import resolve_package_roots
    from windows_shell_paths import shell_folder, verify_smoke_environment

    api = Native()
    actor = api.actor()
    require(not actor["restricted"] and not actor["elevated"], "ordinary user required")
    validate_profile_isolation()
    verify_smoke_environment()
    paths = _windows_paths()
    data = paths["data"]
    require(
        data == shell_folder(26) / PROFILE.data_namespace
        and paths["settings"] == shell_folder(26) / PROFILE.settings_namespace
        and paths["logs"] == shell_folder(28) / PROFILE.log_namespace / "Logs",
        "unexpected installer smoke roots",
    )
    # Keep even incidental Python diagnostics in this test profile. The shell
    # receives clean_environment() and must resolve its own installed profile.
    os.environ["AGENT_FRIEND_DATA_DIR"] = str(data)
    os.environ["AGENT_FRIEND_LOG_DIR"] = str(paths["logs"])
    from agent.command_runtime.lifecycle.windows import protect_directory
    from agent.session_workspaces import native
    from agent.session_workspaces.types import RootBinding
    from agent.session_workspaces.usage import scan_usage

    nonce = args.fixture_id
    sid, scope = workspace(data, nonce)
    state = data / "workspace-state"
    directory = state / ("desktop-qualification-" + nonce)
    with ExitStack() as stack:
        stack.enter_context(native.pin_root(state))
        protect_directory(state)
        if args.case in CONTROLS:
            stack.enter_context(native.pin_root(directory))
            protect_directory(directory)
            response = _send(directory, args.case)
            _emit(response)
            return response["status"] != "blocked"
        report = args.smoke_build_report.absolute()
        reports = resolve_package_roots(REPO).work_root / "installer-smoke-reports"
        require(
            report.parent == reports and re.fullmatch(r"build-[A-Za-z0-9_-]+\.json", report.name),
            "unexpected build report",
        )
        reports_pin = stack.enter_context(native.pin_root(reports))
        stack.enter_context(
            native.pin_relative(reports_pin, report.name, directory=False, access="attest")
        )
        facts: dict[str, Any] = {}
        image, root = stack.enter_context(
            candidate(report, args.release_sha256, facts, native=api, host_sid=actor["sid"])
        )
        require(root == data, "unexpected candidate data")
        guard = _live_guard(data, args.approved_plan, facts["build_id"])
        receipts = state / "admin-qualification"
        require_qualified(ancestry([receipts], stack=stack, sid=actor["sid"]))
        source = stack.enter_context(native.pin_root(receipts))
        stack.enter_context(
            native.pin_relative(source, nonce + ".json", directory=False, access="attest")
        )
        receipt = bounded_json(receipts / (nonce + ".json"))
        _check_receipt(receipt, nonce, sid, facts)
        binding = RootBinding(**receipt["root_binding"])
        with native.pin_root(scope, expected=binding):
            usage = scan_usage(scope)
            require(
                usage.failure and usage.failure.kind == "access_denied",
                "expected initial access fault",
            )
        plan = {
            "build": facts["build_id"],
            "shell": facts["shell_sha256"],
            "report": str(report),
            "release": args.release_sha256,
            "guard": args.approved_plan,
            "fixture": receipt,
        }
        if args.case == "prepare":
            require(not os.path.lexists(directory), "qualification directory already exists")
            protect_directory(directory)
            stack.enter_context(native.pin_root(directory))
            write_new(directory / "prepared.json", plan)
            _emit(
                {
                    "status": "prepared",
                    "build": facts["build_id"],
                    "session": sid,
                    "directory": str(directory),
                }
            )
            return True
        stack.enter_context(native.pin_root(directory))
        protect_directory(directory)
        require(bounded_json(directory / "prepared.json") == plan, "prepared identity changed")
        try:
            _controller(
                directory,
                Desktop(image, paths, facts["build_id"]),
                guard,
                sid,
                scope,
                binding,
                nonce,
                data,
            )
        except DesktopFailure as error:
            with suppress(OSError):
                write_new(directory / "failed.json", _error(error))
            raise
    return True


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="command-runtime workspace-desktop-probe")
    parser.add_argument("--case", choices=("prepare", "start", *CONTROLS), required=True)
    parser.add_argument(
        "--fixture-id",
        required=True,
        help="count fixture from workspace-admin-probe prepare-fixture",
    )
    parser.add_argument("--smoke-build-report", type=Path)
    parser.add_argument("--release-sha256")
    parser.add_argument("--approved-plan", help="active workspace-identity-guard digest")
    args = parser.parse_args(argv)
    qualifiers = (args.smoke_build_report, args.release_sha256, args.approved_plan)
    if (args.case in CONTROLS and any(qualifiers)) or (
        args.case not in CONTROLS and not all(qualifiers)
    ):
        parser.error(
            "only prepare and start require the build report, release digest and active guard plan"
        )
    if os.name != "nt":
        _emit({"status": "not_applicable"})
        return 0
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    try:
        return 0 if _run(args) else 1
    except Exception as error:
        _emit(_error(error))
        return 1
