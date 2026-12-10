"""One authorized installer-smoke build with a disposable, locked doctor home."""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from uuid import uuid4

from .identity_guard import (
    FILES,
    HOME,
    _acl,
    _actors,
    _digest,
    _metadata,
    _private_copy,
    _remove,
    _share_probe,
)
from .worker import LIST_OR_READ, READ_CONTROL, WRITE_DAC, Native, require

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "scripts/package"
BUILD_TEMP_PARENT = Path("D:/")
LAUNCHER = "runtime-stage/python/agent-friend-runtime.exe"
DOCTOR_FILES = (
    "config/build-identity.json",
    "config/guide-baseline.json",
    "config/install-profile.json",
    LAUNCHER,
    "runtime-stage/python/_internal/python312.dll",
    "runtime-stage/python/_internal/base_library.zip",
    "runtime-stage/vendor/codex/identity.json",
    "runtime-stage/vendor/codex/vendor-lock.json",
    "runtime-stage/vendor/codex/bin/codex.exe",
    "runtime-stage/vendor/codex/bin/codex-command-runner.exe",
    "runtime-stage/vendor/codex/bin/codex-windows-sandbox-setup.exe",
    "runtime-stage/desktop-applications/agent-friend-app-launcher.exe",
    "runtime-stage/desktop-applications/agent-friend-app-launcher.identity.json",
    "runtime-stage/workspace-maintenance/agent-friend-workspace-maintenance.exe",
    "runtime-stage/workspace-maintenance/agent-friend-workspace-maintenance.identity.json",
    "runtime-stage/execution-environments/python/base/python.exe",
    "runtime-stage/execution-environments/python/identity.json",
    "runtime-stage/execution-environments/native/identity.json",
    "runtime-stage/models/bge-small-zh-v1.5/manifest.json",
    "desktop-launch-fixture/desktop-fixture.exe",
)


def _package() -> Any:
    # Use the same dirty-source fingerprint and environment filter as the real build.
    spec = importlib.util.spec_from_file_location("af191_package_runner", PACKAGE / "run.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("package runner unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _private_root(nonce: str) -> Path:
    # Retain all 128 bits. A short local drive path keeps pnpm's deep private
    # checkout below the path lengths hit by the previous nested TEMP layout.
    token = base64.b32encode(bytes.fromhex(nonce)).decode("ascii").rstrip("=").lower()
    return BUILD_TEMP_PARENT / ("af191-" + token)


def _inputs(args: argparse.Namespace) -> dict[str, Any]:
    from paths import resolve_package_roots
    from source_checkout import check_clean_source

    guide = args.guide_repo.resolve(strict=True)
    state = args.state_dir.resolve(strict=True)
    require(guide.is_dir() and state.is_dir(), "invalid build paths")
    check_clean_source(guide, args.guide_commit)
    roots = resolve_package_roots(ROOT, state_dir=state)
    return {
        "source": _package()._source_metadata(),
        "worktree": str(ROOT),
        "guide": str(guide),
        "commit": args.guide_commit,
        "state": str(roots.state_root),
        "releases": str(roots.releases_root),
    }


def _doctor_inputs(
    api: Native, pins: ExitStack, inputs: dict[str, Any], build_id: str
) -> dict[str, Any]:
    from build_storage.files import identity, read_json
    from build_storage.locks import lock
    from build_storage.store import Storage
    from install_contract import INSTALLER_SMOKE_PROFILE, read_build_identity
    from paths import load_build_paths, resolve_package_roots

    roots = resolve_package_roots(ROOT, state_dir=Path(inputs["state"]))
    directory = load_build_paths(roots, build_id=build_id).build_dir
    require(directory == roots.work_root / build_id, "redirected stage")
    storage = Storage(ROOT)
    key = identity(directory)
    pins.enter_context(lock(storage.object_lock(key)))
    record = read_json(storage.record_path(key))
    require(
        storage._validate(record) == directory
        and record["category"] == "package-build"
        and Path(record["worktree"]) == ROOT
        and record["state"] == "failed",
        "unregistered failure",
    )
    parents = set()
    hashes = {}
    for relative in DOCTOR_FILES:
        path = directory / relative
        for ancestor in reversed(path.parents):
            if ancestor not in parents:
                pins.enter_context(api.pinned(ancestor, 0x20, True))
                parents.add(ancestor)
        pins.enter_context(api.pinned(path, LIST_OR_READ, False, share=1))
        with path.open("rb") as stream:
            hashes[relative] = hashlib.file_digest(stream, "sha256").hexdigest()

    def metadata(rel: str) -> dict[str, Any]:
        return json.loads((directory / rel).read_bytes())

    staged = read_build_identity(directory / "config/build-identity.json")
    require(
        staged.build_id == build_id
        and staged.profile_id == "installer-smoke"
        and staged.build_mode == "local-test"
        and staged.distribution == "ordinary"
        and metadata("config/install-profile.json") == INSTALLER_SMOKE_PROFILE.to_json_dict()
        and metadata("config/guide-baseline.json")["source_commit"] == inputs["commit"],
        "unexpected staged identity",
    )
    launcher = "runtime-stage/desktop-applications/agent-friend-app-launcher"
    helper = "runtime-stage/workspace-maintenance/agent-friend-workspace-maintenance"
    app = metadata(launcher + ".identity.json")
    maintenance = metadata(helper + ".identity.json")
    require(
        json.loads(app["identity"]["build_identity"])
        == maintenance["buildIdentity"]
        == staged.to_json_dict()
        and app["sha256"] == hashes[launcher + ".exe"]
        and maintenance["sha256"] == hashes[helper + ".exe"],
        "staged native helper mismatch",
    )
    return {
        "scope": "diagnostic_only_for_recorded_stage",
        "directory": str(directory),
        "identity": staged.to_json_dict(),
        "sha256": hashes,
    }


def _doctor_env(root: Path, directory: Path) -> dict[str, str]:
    # Mirror package.run._stage_runtime using the already built app fixture.
    stage = directory / "runtime-stage"
    return {
        "AGENT_FRIEND_MEMORY_MODEL_DIR": str(stage / _package().MODEL_RELATIVE_DIR),
        "AGENT_FRIEND_CODEX_EXECUTABLE": str(stage / "vendor/codex/bin/codex.exe"),
        "AGENT_FRIEND_APP_LAUNCHER": str(
            stage / "desktop-applications/agent-friend-app-launcher.exe"
        ),
        "AGENT_FRIEND_APP_LAUNCH_FIXTURE": str(
            directory / "desktop-launch-fixture/desktop-fixture.exe"
        ),
        "AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT": str(stage / "execution-environments"),
        "AGENT_FRIEND_COMMAND_RUNTIME_CODEX_HOME": str(root / "data" / HOME),
        "AGENT_FRIEND_COMMAND_RUNTIME_EXECUTION_ROOT": str(
            root / "tmp" / "agent-friend-command-execution"
        ),
        "PYTHONIOENCODING": "utf-8",
    }


def _environment(root: Path, inputs: dict[str, Any]) -> dict[str, str]:
    from guide_baseline import RECEIPT_ENV
    from paths import RELEASES_ENV, STATE_ENV
    from source_checkout import OWNER_ENV
    from windows_host import MARKER

    env = _package()._sanitized_env()
    for key in tuple(env):
        if key.upper() in {
            OWNER_ENV,
            RECEIPT_ENV,
            "CODEX_HOME",
            "UV_PROJECT_ENVIRONMENT",
        } or key.upper().startswith(
            ("AGENT_FRIEND_COMMAND_RUNTIME_", "GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE")
        ):
            del env[key]
    # maybe_relay() must still run its shell-folder verification. The marker makes
    # redirection fatal instead of switching to Explorer and losing the overrides.
    env.update(
        {
            MARKER: "1",
            STATE_ENV: inputs["state"],
            RELEASES_ENV: inputs["releases"],
            "AGENT_FRIEND_DATA_DIR": str(root / "data"),
            "AGENT_FRIEND_LOG_DIR": str(root / "logs"),
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            "PYTHONUNBUFFERED": "1",
            **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(root / "tmp")),
        }
    )
    return env


def _command(inputs: dict[str, Any]) -> list[str]:
    from windows_shell_paths import shell_folder

    if doctor := inputs.get("doctor"):
        return [str(Path(doctor["directory"]) / LAUNCHER), "doctor"]
    return [
        str(shell_folder(37) / "WindowsPowerShell/v1.0/powershell.exe"),
        "-NoProfile",
        "-NonInteractive",
        "-File",
        str(PACKAGE / "run.ps1"),
        "installer-smoke-build",
        "--offline",
        "--guide-repo",
        inputs["guide"],
        "--guide-commit",
        inputs["commit"],
        "--state-dir",
        inputs["state"],
        "--releases-dir",
        inputs["releases"],
    ]


def _check_environment(root: Path, inputs: dict[str, Any]) -> None:
    from agent.paths import log_dir, user_data_dir
    from paths import RELEASES_ENV, STATE_ENV
    from windows_host import MARKER
    from windows_shell_paths import verify_smoke_environment

    verify_smoke_environment()
    actor = Native().actor()
    require(not actor["restricted"] and not actor["elevated"], "ordinary host required")
    package = _package()
    sanitized = package._sanitized_env()
    require(
        sanitized[MARKER] == "1"
        and sanitized[STATE_ENV] == inputs["state"]
        and sanitized[RELEASES_ENV] == inputs["releases"]
        and Path(sanitized["AGENT_FRIEND_DATA_DIR"]) == user_data_dir() == root / "data"
        and Path(sanitized["AGENT_FRIEND_LOG_DIR"]) == log_dir() == root / "logs"
        and all(Path(sanitized[name]) == root / "tmp" for name in ("TEMP", "TMP", "TMPDIR"))
        and Path(tempfile.gettempdir()).resolve() == root / "tmp"
        and package._source_metadata() == inputs["source"],
        "build host changed",
    )


# The child cannot reach any package action before it belongs to the outer
# kill-on-close Job. Pass no executable, credentials, or caller-supplied command.
_CHILD = """
import json, sys
from pathlib import Path
base = Path.cwd() / 'scripts'
sys.path[:0] = [str(base / 'package'), str(base / 'command-runtime')]
from lifecycle_probe.windows_job import join_before_spawning
join_before_spawning(sys.argv[1])
from workspace_probe.build_guard import _child
raise SystemExit(_child(Path(sys.argv[2]), json.loads(sys.argv[3])))
"""


def _native_exit(code: int) -> dict[str, Any]:
    require(type(code) is int and 0 <= code <= 0xFFFFFFFF, "invalid native exit code")
    if code == 0xC0000005:
        category = "access_violation"
    elif code > 0x7FFFFFFF:
        category = "native_status"
    else:
        category = "nonzero_exit" if code else "success"
    return {
        "originalNativeExit": code,
        "originalNativeExitHex": f"0x{code:08X}",
        "exitClassification": category,
    }


def _exit_evidence(root: Path, inputs: dict[str, Any], worker_code: int) -> dict[str, Any]:
    from admin_probe.scenario import bounded_json

    if "doctor" not in inputs:
        return {"exitCode": worker_code}
    # This is read only once the outer Job has no live consumers. Python's
    # SystemExit cannot represent every DWORD returned by a Windows child.
    try:
        original = _native_exit(bounded_json(root / "doctor.json")["exitCode"])
    except (KeyError, OSError, ValueError):
        return {"exitCode": worker_code or 1, "exitClassification": "doctor_exit_unconfirmed"}
    return {"exitCode": worker_code or int(original["originalNativeExit"] != 0), **original}


def _child(root: Path, inputs: dict[str, Any]) -> int:
    from admin_probe.scenario import write_new

    _check_environment(root, inputs)
    write_new(root / "host.json", {"pid": os.getpid(), "isolated": True, "relayAllowed": False})
    if doctor := inputs.get("doctor"):
        env = _package()._sanitized_env() | _doctor_env(root, Path(doctor["directory"]))
        command = _command(inputs)
        for action in ("build-identity", "doctor"):
            with (
                (root / f"{action}.stdout.bin").open("xb") as out,
                (root / f"{action}.stderr.bin").open("xb") as err,
            ):
                if action == "doctor" and doctor.get("captureNative"):
                    from .native_crash_capture import run_doctor

                    code = run_doctor(
                        Path(command[0]),
                        cwd=ROOT,
                        env=env,
                        stdout=out,
                        stderr=err,
                        root=root,
                        dump=doctor["captureDump"],
                    )
                else:
                    code = subprocess.call(
                        [command[0], action],
                        cwd=ROOT,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=out,
                        stderr=err,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
            write_new(root / f"{action}.json", {"exitCode": code, **_native_exit(code)})
            if code or action == "doctor":
                return code if code <= 0x7FFFFFFF else 1
            identity = json.loads((root / "build-identity.stdout.bin").read_bytes())
            require(
                identity == {"ok": True, "identity": doctor["identity"]},
                "embedded identity mismatch",
            )
        raise AssertionError("missing doctor result")
    return subprocess.call(
        _command(inputs),
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def _launch(root: Path, inputs: dict[str, Any]) -> int:
    from lifecycle_probe.windows_job import ProbeJob

    name = "Local\\AF191-Build-" + uuid4().hex
    env = _environment(root, inputs)
    job = ProbeJob(name)
    try:
        with (root / "build.log").open("xb") as output:
            process = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", _CHILD, name, str(root), json.dumps(inputs)],
                env=env,
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            try:
                code = process.wait()
                deadline = time.monotonic() + 20
                while job.active() and time.monotonic() < deadline:
                    time.sleep(0.2)
                require(not job.active(), "build descendants still active")
                return code
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
    finally:
        try:
            job.terminate_and_wait()
        finally:
            job.close()


def _guarded_build(
    api: Native,
    sid: str,
    group: Any,
    source: Path,
    root: Path,
    plan: str,
    inputs: dict[str, Any],
    original: dict[str, Any],
) -> dict[str, Any]:
    from admin_probe.scenario import write_new
    from agent.command_runtime.lifecycle.windows import protect_directory

    require(not os.path.lexists(root), "build root already exists")
    protect_directory(root)
    target = root / "data" / HOME
    with ExitStack() as pins:
        pins.enter_context(api.pinned(root, READ_CONTROL, True))
        require(not any(root.iterdir()), "unexpected build root entries")
        write_new(root / "started.json", {"plan": plan, "inputs": inputs, "files": FILES})
        folders = {
            target: "home",
            target / ".sandbox": "work",
            target / ".sandbox-secrets": "secrets",
            target / ".sandbox-bin": "bin",
        }
        handles = {}
        for path in (root / "tmp", root / "logs", root / "data", target.parent, *folders):
            path.mkdir()
            handle, binding = pins.enter_context(
                api.pinned(path, READ_CONTROL | WRITE_DAC | 0x20, True)
            )
            _acl(handle, sid, mode="home", seal=True)
            handles[path] = handle, binding
        write_new(
            root / "directories.json",
            {str(p.relative_to(root)): b for p, (_, b) in handles.items()},
        )
        copies = {}
        with ExitStack() as held:
            for index, rel in enumerate(FILES):
                write_new(root / f"copy-{index}-intent.json", {"file": rel})
                copies[rel] = _private_copy(
                    api, held, source / rel, target / rel, sid, original[rel]
                )
                write_new(root / f"copy-{index}.json", copies[rel])
            for path, mode in folders.items():
                if path != target:
                    _acl(handles[path][0], sid, mode=mode, group=group, seal=True)
            write_new(root / "ready.json", {"plan": plan, "shareChecks": 8})
            print(json.dumps({"status": "guarded", "plan": plan, "root": str(root)}), flush=True)
            outcome = _exit_evidence(root, inputs, _launch(root, inputs))
            write_new(root / "exited.json", {**outcome, "remainingProcesses": 0})
        # Any indeterminate copy, Job or file identity leaves the protected receipts
        # intact for inspection. Never remove an unrecorded file or the containing tree.
        _remove(api, target, sid, copies)
        for rel in FILES:
            with api.pinned(source / rel, LIST_OR_READ, False, share=1) as (handle, binding):
                require(_metadata(api, handle, binding) == original[rel], "source metadata changed")
        write_new(
            root / "closed.json",
            {"removed": list(copies), "sourceMetadataUnchanged": True, **outcome},
        )
        return outcome


def _run(args: argparse.Namespace) -> int:
    from agent.command_runtime.lifecycle.windows import maintenance_mutex
    from install_contract import PRODUCTION_PROFILE
    from windows_shell_paths import shell_folder, verify_smoke_environment

    verify_smoke_environment()
    api = Native()
    sid, group = _actors(api)
    inputs = _inputs(args)
    source = shell_folder(26) / PRODUCTION_PROFILE.data_namespace / HOME
    root = _private_root(args.nonce)
    require(not os.path.lexists(root), "build root already exists")
    with ExitStack() as pins:
        if getattr(args, "doctor_build_id", None):
            inputs["doctor"] = _doctor_inputs(api, pins, inputs, args.doctor_build_id)
            inputs["doctor"].update(
                captureNative=args.capture_native, captureDump=args.capture_dump
            )
        if args.case == "run":
            pins.enter_context(maintenance_mutex())
        parents = {}
        for leaf in (
            root.parent,
            Path(inputs["state"]),
            Path(inputs["guide"]),
            *((source / rel).parent for rel in FILES),
        ):
            for path in (*reversed(leaf.parents), leaf):
                if str(path) not in parents:
                    _, parents[str(path)] = pins.enter_context(api.pinned(path, 0x20, True))
        original = {}
        for rel in FILES:
            handle, binding = pins.enter_context(
                api.pinned(source / rel, LIST_OR_READ, False, share=1)
            )
            original[rel] = _metadata(api, handle, binding)
        plan = _digest(
            {
                "actor": sid,
                "root": str(root),
                "parents": parents,
                "files": original,
                "inputs": inputs,
                "command": _command(inputs),
            }
        )
        if args.case == "plan":
            print(
                json.dumps(
                    {
                        "status": "plan",
                        "plan": plan,
                        "nonce": args.nonce,
                        "root": str(root),
                        "sourceHome": str(source),
                        "testHome": str(root / "data" / HOME),
                        "files": FILES,
                        **inputs,
                    }
                )
            )
            return 0
        require(args.approved_plan == plan, "unapproved build inputs")
        for rel in FILES:
            _share_probe(api, source / rel)
        outcome = _guarded_build(api, sid, group, source, root, plan, inputs, original)
        code = outcome["exitCode"]
        require(
            _inputs(args) == {k: v for k, v in inputs.items() if k != "doctor"},
            "source inputs changed during build",
        )
        print(
            json.dumps(
                {
                    "status": (
                        "completed"
                        if not code
                        else "doctor_failed"
                        if "doctor" in inputs
                        else "build_failed"
                    ),
                    **outcome,
                    "root": str(root),
                    "removed": 2,
                    "sourceMetadataUnchanged": True,
                }
            )
        )
        return int(code != 0)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="command-runtime workspace-build-guard", allow_abbrev=False
    )
    parser.add_argument("--case", choices=("plan", "run"), required=True)
    parser.add_argument("--guide-repo", type=Path, required=True)
    parser.add_argument("--guide-commit", required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument(
        "--doctor-build-id",
        help="Only diagnose the frozen runtime of this registered failed installer-smoke build",
    )
    parser.add_argument(
        "--capture-native",
        action="store_true",
        help="Observe native exceptions on this doctor process only",
    )
    parser.add_argument(
        "--capture-dump",
        action="store_true",
        help="Keep a private MiniDumpNormal only for an unhandled exception",
    )
    parser.add_argument("--nonce")
    parser.add_argument("--approved-plan")
    args = parser.parse_args(argv)
    if args.capture_native and not args.doctor_build_id:
        parser.error("--capture-native requires --doctor-build-id")
    if args.capture_dump and not args.capture_native:
        parser.error("--capture-dump requires --capture-native")
    if args.doctor_build_id is not None and not re.fullmatch(
        r"\d{8}T\d{6}Z-[0-9a-f]{12}-[0-9a-f]{8}", args.doctor_build_id
    ):
        parser.error("invalid staged doctor build ID")
    if (
        not args.guide_repo.is_absolute()
        or not args.state_dir.is_absolute()
        or not re.fullmatch("[0-9a-f]{40}", args.guide_commit)
    ):
        parser.error("exact Guide commit and absolute Guide and package state roots required")
    if args.case == "plan":
        if args.nonce is not None or args.approved_plan is not None:
            parser.error("plan generates its own one-shot nonce")
        args.nonce = uuid4().hex
    elif not re.fullmatch("[0-9a-f]{32}", args.nonce or "") or not re.fullmatch(
        "[0-9a-f]{64}", args.approved_plan or ""
    ):
        parser.error("run requires the exact approved plan and its nonce")
    if os.name != "nt":
        print('{"status":"not_applicable"}')
        return 0
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    try:
        return _run(args)
    except BaseException as exc:
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "nonce": args.nonce,
                    "errorType": type(exc).__name__,
                    "winerror": getattr(exc, "winerror", None),
                    "recovery": "Inspect the approved root and closed.json. Preserve any unconfirmed copies.",
                }
            )
        )
        return 1
