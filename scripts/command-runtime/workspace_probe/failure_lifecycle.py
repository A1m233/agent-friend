"""Only the pinned, live installer-smoke guard may run these offline qualifications."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from lifecycle_probe.host import ProbeFailure, require
from lifecycle_probe.windows_job import ProbeJob, join_before_spawning

from .desktop import _live_guard
from .failure_commands import CASES, run_step
from .identity_guard import FILES, HOME, _Consumers, _metadata, _share_probe
from .worker import LIST_OR_READ, Native

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
JOB = "AF191_FAILURE_PROBE_JOB"


def _sources() -> dict[str, str]:
    agent = ROOT / "agent/src/agent"
    paths = [HERE.parent / name for name in ("run.py", "run.sh", "run.ps1")]
    for folder in (
        HERE,
        HERE.parent / "admin_probe",
        HERE.parent / "lifecycle_probe",
        agent / "approvals",
        agent / "command_runtime",
        agent / "execution_environment",
        agent / "session_workspaces",
        agent / "tool_runtime",
    ):
        paths.extend(sorted(folder.rglob("*.py")))
    return {
        p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths
    }


def _runtime(root: Path, home: Path, executable: Path, guard: Any, report: dict) -> Any:
    from agent.command_runtime import CommandRuntime

    def forbidden(*args: Any, **kwargs: Any) -> None:
        report["forbiddenCalls"] += 1
        raise ProbeFailure("setup_repair_or_elevation")

    require(guard.is_running(), "guard_ended")
    runtime = CommandRuntime(
        executable,
        codex_home=home,
        execution_root=root / "execution",
        lifecycle_dir=root / "journal",
        diagnostics_path=root / "diagnostics.json",
    )
    runtime._setup_windows_sandbox = forbidden
    runtime._perform_windows_sandbox_setup = forbidden
    runtime._run_elevated_helper = forbidden
    runtime._repair_host_home_access = forbidden
    if not runtime.windows_sandbox_ready:
        runtime.close()
        raise ProbeFailure("sandbox_unavailable")
    return runtime


def _qualify(args: argparse.Namespace, job: str, report: dict) -> None:
    from admin_probe.bootstrap import PROFILE, candidate, installed_shell_receipt
    from admin_probe.scenario import bounded_json
    from agent.session_workspaces import native
    from install_contract import (
        payload_install_relative_path,
        read_payload_manifest,
        sha256_file,
        validate_payload_manifest,
        validate_profile_isolation,
    )
    from paths import resolve_package_roots
    from windows_shell_paths import shell_folder, verify_smoke_environment

    validate_profile_isolation()
    verify_smoke_environment()
    api = Native()
    actor = api.actor()
    require(not actor["restricted"] and not actor["elevated"], "ordinary_user_required")
    build_report = args.smoke_build_report.absolute()
    reports = resolve_package_roots(ROOT).work_root / "installer-smoke-reports"
    require(
        build_report.parent == reports
        and re.fullmatch(r"build-[A-Za-z0-9_-]+\.json", build_report.name),
        "unexpected_build_report",
    )
    with ExitStack() as stack:
        held = stack.enter_context(native.pin_root(reports))
        stack.enter_context(
            native.pin_relative(held, build_report.name, directory=False, access="attest")
        )
        facts: dict[str, Any] = {}
        image, data = stack.enter_context(
            candidate(build_report, args.release_sha256, facts, native=api, host_sid=actor["sid"])
        )
        build = facts["build_id"]
        require(data == shell_folder(26) / PROFILE.data_namespace, "unexpected_profile")
        require(not _Consumers(image.parent, data).busy(), "installer_smoke_busy")
        guard = _live_guard(data, args.approved_plan, build)
        home = data / HOME
        receipt = home.parent / ("qualification-" + args.approved_plan)
        stack.enter_context(native.pin_root(receipt))
        for index, rel in enumerate(FILES):
            path = home / rel
            stack.enter_context(native.pin_root(path.parent))
            _share_probe(api, path)
            handle, binding = stack.enter_context(api.pinned(path, LIST_OR_READ, False, share=1))
            require(
                _metadata(api, handle, binding) == bounded_json(receipt / f"copy-{index}.json"),
                "copy_identity_mismatch",
            )
        payload = image.parent / payload_install_relative_path(build)
        stack.enter_context(native.pin_root(payload))
        installed = installed_shell_receipt(image.parent / "active-install.json")
        manifest_path = payload / "payload-manifest.json"
        manifest = read_payload_manifest(manifest_path)
        require(
            installed.build_id == build
            and installed.profile_id == manifest.profile_id == PROFILE.profile_id
            and sha256_file(manifest_path) == installed.payload_manifest_sha256
            and manifest.build_identity_sha256 == installed.build_identity_sha256,
            "active_manifest_mismatch",
        )
        executable = payload / "runtime/vendor/codex/bin/codex.exe"
        binary = stack.enter_context(native.pin_root(executable.parent))
        stack.enter_context(
            native.pin_relative(binary, executable.name, directory=False, access="attest")
        )
        validate_payload_manifest(payload, manifest)
        require(
            any(f.path == executable.relative_to(payload).as_posix() for f in manifest.files),
            "backend_not_in_manifest",
        )
        report.update(
            build=build,
            releaseSha256=args.release_sha256,
            shellSha256=facts["shell_sha256"],
            payloadSha256=installed.payload_manifest_sha256,
            backendSha256=sha256_file(executable),
            plan=args.approved_plan,
            sourceSha256=_sources(),
        )
        root = Path(tempfile.mkdtemp(prefix="af-failure-lifecycle-")).resolve()
        stack.enter_context(native.pin_root(root))
        report["fixture"] = str(root)
        if args.case == "managed-recovery":
            from . import managed_recovery

            environment = payload / "runtime/execution-environments"
            stack.enter_context(native.pin_root(environment))
            runtime = _runtime(root, home, executable, guard, report)
            stack.callback(runtime.close)
            managed_recovery.run(runtime, root, environment, guard, report)
            runtime.close()
        else:
            for case in CASES:
                item: dict[str, Any] = {"case": case}
                report["cases"].append(item)
                folder = root / case
                source = folder / "source"
                source.mkdir(parents=True)
                fixture = HERE / "failure_fixture.py"
                (source / fixture.name).write_bytes(fixture.read_bytes())
                for action in (case, case.split("-")[0] + "-healthy"):
                    with ExitStack() as step:
                        runtime = _runtime(folder, home, executable, guard, report)
                        step.callback(runtime.close)
                        run_step(runtime, folder, action, guard, job, item, step)
                item["status"] = "passed"
        require(guard.is_running() and report["forbiddenCalls"] == 0, "guard_or_setup_failure")
        require(_sources() == report["sourceSha256"], "source_drift")


def _worker(args: argparse.Namespace, job: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "failed",
        "case": args.case,
        "cases": [],
        "forbiddenCalls": 0,
    }
    try:
        require(re.fullmatch(r"Local\\AF191-Failure-[a-f0-9]{32}", job), "unexpected_job")
        join_before_spawning(job)
        from admin_probe.bootstrap import PROFILE
        from windows_shell_paths import shell_folder

        os.environ["AGENT_FRIEND_DATA_DIR"] = str(shell_folder(26) / PROFILE.data_namespace)
        os.environ["AGENT_FRIEND_LOG_DIR"] = str(shell_folder(28) / PROFILE.log_namespace / "Logs")
        _qualify(args, job, result)
        result["status"] = "passed"
    except Exception as error:
        result.update(
            failure=str(error) if isinstance(error, ProbeFailure) else type(error).__name__,
            winerror=getattr(error, "winerror", None),
        )
        frame = error.__traceback__
        result["frames"] = []
        while frame is not None:
            result["frames"].append([Path(frame.tb_frame.f_code.co_filename).name, frame.tb_lineno])
            frame = frame.tb_next
    return result


def _supervise(args: argparse.Namespace, argv: list[str], result: dict) -> None:
    name = "Local\\AF191-Failure-" + uuid4().hex
    job = ProbeJob(name)
    process = None
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(HERE.parent / "run.py"),
                "workspace-failure-lifecycle-probe",
                *argv,
            ],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
            env=dict(os.environ) | {JOB: name, "LITELLM_LOCAL_MODEL_COST_MAP": "True"},
        )
        stdout, _ = process.communicate(timeout=900 if args.case == "managed-recovery" else 480)
        require(process.returncode == 0, "worker_error")
        value = json.loads(stdout)
        require(value["case"] == args.case, "worker_case_mismatch")
        result.update(value)
        deadline = time.monotonic() + 3
        while job.active() and time.monotonic() < deadline:
            time.sleep(0.05)
        result["remainingBeforeCleanup"] = job.active()
        require(not result["remainingBeforeCleanup"], "outer_job_still_active")
    finally:
        try:
            result["remainingAfterCleanup"] = job.terminate_and_wait()
        finally:
            job.close()
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="command-runtime workspace-failure-lifecycle-probe")
    parser.add_argument("--case", choices=("lifecycle", "managed-recovery"), default="lifecycle")
    parser.add_argument("--smoke-build-report", type=Path, required=True)
    parser.add_argument("--release-sha256", required=True)
    parser.add_argument("--approved-plan", required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args(argv)
    if not all(re.fullmatch("[0-9a-f]{64}", x) for x in (args.release_sha256, args.approved_plan)):
        parser.error("a pinned release and active guard digest are required")
    if os.name != "nt":
        print('{"status":"not_applicable"}')
        return 0
    if job := os.environ.pop(JOB, None):
        print(json.dumps(_worker(args, job)))
        return 0
    result = {"status": "failed", "case": args.case, "observedAt": datetime.now(UTC).isoformat()}
    with args.report.open("x", encoding="utf-8") as stream:
        try:
            _supervise(args, argv, result)
        except Exception as error:
            result.update(
                status="failed",
                failure=str(error) if isinstance(error, ProbeFailure) else type(error).__name__,
            )
        json.dump(result, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    print(json.dumps({"status": result["status"], "report": str(args.report)}))
    return 0 if result["status"] == "passed" else 1
