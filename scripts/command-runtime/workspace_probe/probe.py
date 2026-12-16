"""Native capability qualification only; never repairs a user's workspace.

Uses the existing initialized backend for normal execution. Codex may write its
normal log/setup-cache files; this probe never provisions accounts or elevates.
Every ACL mutation belongs to a newly created, bounded disposable fixture.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import zipfile
from contextlib import ExitStack
from pathlib import Path
from typing import Any

PAYLOAD = b"af-workspace-native-probe\n"


def _host_sid() -> str:
    result = subprocess.run(
        [str(Path(os.environ["SYSTEMROOT"]) / "System32/whoami.exe"), "/user", "/fo", "csv", "/nh"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    rows = list(csv.reader(io.StringIO(result.stdout)))
    if len(rows) != 1 or len(rows[0]) != 2 or not rows[0][1].startswith("S-1-5-21-"):
        raise RuntimeError("expected one ordinary Windows host account SID")
    return rows[0][1]


def _host_elevated() -> bool:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    advapi.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        value = wintypes.DWORD()
        needed = wintypes.DWORD()
        if not advapi.GetTokenInformation(
            token, 20, ctypes.byref(value), ctypes.sizeof(value), ctypes.byref(needed)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return bool(value.value)
    finally:
        kernel.CloseHandle(token)


def _child_env(root: Path) -> dict[str, str]:
    allow = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in allow}
    env.update(TEMP=str(root), TMP=str(root), TMPDIR=str(root), PYTHONIOENCODING="utf-8")
    return env


def run(executable: Path, report: Path, *, case: str = "artifact") -> dict[str, Any]:
    """Publish a durable report even if the native qualification fails."""
    report = report.absolute()
    report.parent.mkdir(parents=True, exist_ok=True)
    # Reserve before executing: no overwriting earlier evidence, including races.
    with report.open("x", encoding="utf-8") as stream:
        stream.write('{"status":"starting"}\n')
    result: dict[str, Any] = {
        "schema_version": 1,
        "status": "running",
        "qualification": "not_qualified",
        "scope": (
            "controlled_offline_consumers_and_managed_network_whoami_only"
            if case == "workflow"
            else "offline_original_identity_fixed_fixture_only"
        ),
        "case": case,
        "commands": [],
        "elevation_attempted": False,
        "provisioning_attempted": False,
        "production_workspace_modified": False,
        "remaining_gates": [
            "online_identity",
            "untrusted_writers_and_descendants",
            "native_adversarial_objects",
            "historical_admin_trust",
            "consumer_integration",
        ],
    }
    runtime = None
    pins = ExitStack()
    root: Path | None = None
    try:
        if os.name != "nt":
            result["status"] = "not_applicable"
            return result
        if _host_elevated():
            raise RuntimeError("run from the ordinary unelevated host")
        source_archive = report.with_suffix(".source.zip")
        source_paths = [Path(__file__), Path(__file__).parents[1] / "run.py"]
        if case in {"workflow", "reliability", "reliability-capture"}:
            from . import workflow

            source_paths = workflow.sources()
        elif case == "production":
            from . import production

            source_paths.extend(production.sources())
        else:
            source_paths.extend(
                Path(__file__).parent / name for name in ("worker.py", "descendant.py")
            )
        result["source_files"] = {}
        worker_name = (
            "maintenance_worker.py"
            if case in {"production", "workflow", "reliability", "reliability-capture"}
            else "worker.py"
        )
        with zipfile.ZipFile(source_archive, mode="x", compression=zipfile.ZIP_DEFLATED) as archive:
            for source in source_paths:
                content = source.read_bytes()
                key = (
                    workflow.archive_name(source)
                    if case in {"workflow", "reliability", "reliability-capture"}
                    else source.name
                )
                if key in result["source_files"]:
                    raise ValueError("duplicate workspace probe source name")
                digest = hashlib.sha256(content).hexdigest()
                result["source_files"][key] = digest
                if source.name == worker_name:
                    result["worker_sha256"] = digest
                archive.writestr(key, content)
        result["source_archive_sha256"] = hashlib.sha256(source_archive.read_bytes()).hexdigest()
        # Agent imports include LiteLLM. Its optional model-price refresh is
        # unrelated to native qualification and must not perform host networking.
        os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
        result["host_cost_metadata_network_disabled"] = True
        from agent.command_runtime import CommandRuntime
        from agent.command_runtime.runtime import sandbox_context
        from agent.command_runtime.workspace import reject_linked_path
        from agent.paths import sessions_dir

        host_sid = _host_sid()
        result["host_sid"] = host_sid
        root = Path(tempfile.mkdtemp(prefix="af-workspace-qualification-")).resolve()
        result["fixture_root"] = str(root)
        python = Path(sys.base_prefix) / "python.exe"
        if not python.is_file():
            raise RuntimeError("native qualification base Python missing")
        result["backend_sha256"] = hashlib.sha256(executable.read_bytes()).hexdigest()
        result["host_python"] = sys.version
        home = sessions_dir().parent / "command-runtime" / "codex-home"
        runtime = CommandRuntime(
            executable,
            codex_home=home,
            execution_root=root / "execution",
            lifecycle_dir=root / "lifecycle",
            diagnostics_path=root / "diagnostics.json",
            output_tail_bytes=256 * 1024,
        )

        def forbidden_setup(*args: object, **kwargs: object) -> None:
            result["provisioning_attempted"] = True
            raise RuntimeError("workspace-probe prohibits provisioning")

        def forbidden_elevation(*args: object, **kwargs: object) -> None:
            result["elevation_attempted"] = True
            raise RuntimeError("workspace-probe prohibits elevation")

        runtime._perform_windows_sandbox_setup = forbidden_setup  # type: ignore[method-assign]
        runtime._run_elevated_helper = forbidden_elevation  # type: ignore[method-assign]
        if not runtime.windows_sandbox_ready:
            raise RuntimeError("existing sandbox is not ready; no setup attempted")
        if case in {"workflow", "reliability", "reliability-capture"}:
            from . import workflow

            workflow.run(runtime, python, root, result, _child_env(root))
            return result
        if case == "production":
            from . import production

            production.run(runtime, python, root, result, _child_env(root))
            return result
        workdir = root / "workspace"
        requests = root / "requests"
        workdir.mkdir()
        requests.mkdir()
        from .worker import Native

        native = Native()
        # The host can bind ancestors outside the worker's read capability. Keep
        # every handle alive until the last worker exits; the worker independently
        # compares the IDs of its two permitted anchors before any action.
        anchor_ids = {}
        pinned_paths: set[Path] = set()
        for name, target in (("workspace", workdir), ("requests", requests)):
            for part in (*reversed(target.parents), target):
                if part in pinned_paths:
                    continue
                _handle, identity = pins.enter_context(native.pinned(part, 0, True))
                pinned_paths.add(part)
                if part == target:
                    anchor_ids[name] = identity
        worker = Path(__file__).with_name("worker.py").resolve()
        context = sandbox_context(
            workdir=workdir,
            writable=True,
            additional_roots=((requests, False), (worker.parent, False)),
            network_enabled=False,
        )
        if case == "descendant":
            from . import descendant

            result["descendant_sha256"] = hashlib.sha256(
                Path(descendant.__file__).read_bytes()
            ).hexdigest()
            result["lifecycle"] = descendant.run(
                runtime, python, workdir, context, _child_env(workdir)
            )
            observed = result["lifecycle"]
            if (
                observed["status"]
                in {"active_descendant_retains_resources", "child_already_exited"}
                and observed.get("released_child_wait") == 0
            ):
                result["status"] = "completed"
                result["qualification"] = "ordinary_subprocess_lifetime_consistent"
            else:
                result["status"] = "failed"
            return result
        binding: dict[str, Any] = {}

        def command(action: str) -> dict[str, Any]:
            request = requests / f"{action}.json"
            request.write_text(
                json.dumps(
                    {
                        "root": str(workdir),
                        "host_sid": host_sid,
                        "expected": binding,
                        "anchor_ids": anchor_ids,
                    }
                ),
                encoding="utf-8",
            )
            process = runtime.start_process(
                argv=(str(python), "-I", "-B", str(worker), action, str(request)),
                workdir=workdir,
                env=_child_env(workdir),
                mode="buffered",
                session_id="workspace-qualification",
                run_id=action,
                tool_call_id=action,
                sandbox=context,
            )
            process = runtime.wait(
                process.process_id,
                session_id="workspace-qualification",
                run_id=action,
                timeout_seconds=30,
            )
            entry: dict[str, Any] = {
                "action": action,
                "phase": process.phase,
                "exit_code": process.exit_code,
                "sandbox_type": process.sandbox_type,
                "execution_result": process.execution_result,
                "resource_state": process.resource_state,
                "dropped_bytes": process.dropped_bytes,
                "stdout": process.stdout_tail.decode("utf-8", errors="replace"),
                "stderr": process.stderr_tail.decode("utf-8", errors="replace"),
            }
            result["commands"].append(entry)
            if process.dropped_bytes:
                raise RuntimeError(f"{action}: qualification evidence was truncated")
            try:
                data = json.loads(entry["stdout"])
            except json.JSONDecodeError:
                data = None
            entry["result"] = data
            if process.exit_code != 0 or process.sandbox_type != "windowsRestrictedToken":
                raise RuntimeError(f"{action}: native worker did not complete successfully")
            if not isinstance(data, dict) or data.get("status") != "ok":
                raise RuntimeError(f"{action}: fixed maintenance did not qualify")
            return data

        if case == "safety":
            result["safety"] = command("qualify_safety")
            result["status"] = "completed"
            result["qualification"] = "fixed_native_safety_cases_passed"
            return result
        if case != "artifact":
            raise ValueError("unknown workspace qualification case")
        created = command("create")
        binding = created["binding"]
        result["binding"] = binding
        try:
            list((workdir / "private").iterdir())
        except PermissionError as error:
            result["host_before"] = {"access": "denied", "winerror": error.winerror}
        else:
            raise RuntimeError("fixture did not reproduce host enumeration denial")
        maintained = command("grant_read")
        result["maintenance"] = maintained
        from .worker import fixture_binding

        observed_binding = fixture_binding(workdir)
        if observed_binding != binding:
            raise RuntimeError("ordinary host observed a different fixture identity")
        result["host_binding_verified"] = True
        payload = workdir / "private" / "payload.bin"
        reject_linked_path(payload)
        if list(workdir.iterdir()) != [payload.parent] or list(payload.parent.iterdir()) != [
            payload
        ]:
            raise RuntimeError("unexpected fixture objects")
        info = payload.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != len(PAYLOAD):
            raise RuntimeError("unexpected private payload")
        with payload.open("rb") as source:
            opened = os.fstat(source.fileno())
            if (
                opened.st_nlink != 1
                or not os.path.samestat(info, opened)
                or source.read(len(PAYLOAD) + 1) != PAYLOAD
            ):
                raise RuntimeError("host content verification failed")
        result["host_after"] = {
            "read_verified": True,
            "fixture_verified": True,
            "payload_bytes": info.st_size,
        }
        command("grant_delete")
        # Cleanup is an independent fixed-fixture authorization; never user data.
        for target in (payload, payload.parent, workdir):
            reject_linked_path(target)
            resolved = target.resolve(strict=True)
            if not resolved.is_relative_to(root):
                raise RuntimeError("cleanup escaped fixture")
        payload.unlink()
        payload.parent.rmdir()
        result["cleanup"] = "fixed_payload_removed_by_host"
        result["status"] = "completed"
        result["qualification"] = "offline_original_identity_read_and_cleanup_passed"
    except Exception as error:
        result["status"] = "failed"
        result["error"] = {
            "type": type(error).__name__,
            "message": str(error),
            "winerror": getattr(error, "winerror", None),
        }
    finally:
        if runtime is not None:
            runtime.close()
        pins.close()
        # Preserve isolated state/logs on both outcomes; named receipt prevents
        # an inaccessible child from being hidden by ignore_errors cleanup.
        result["retained_fixture"] = str(root) if root is not None else None
        report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result
