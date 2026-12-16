"""Real Windows qualification for the production workspace worker and host cleanup."""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[2] / "agent/src/agent/session_workspaces"
WORKER_FILES = ("types.py", "native.py", "maintenance_worker.py")


def sources() -> list[Path]:
    return [
        Path(__file__),
        HERE / "production_fixture.py",
        *(SOURCE / name for name in (*WORKER_FILES, "safe_cleanup.py")),
    ]


def _denied(path: Path, *, directory: bool) -> bool:
    try:
        if directory:
            list(path.iterdir())
        else:
            path.read_bytes()
    except PermissionError:
        return True
    return False


def run(
    runtime: Any, python: Path, root: Path, report: dict[str, Any], env: dict[str, str]
) -> None:
    from agent.command_runtime.runtime import sandbox_context
    from agent.session_workspaces import native
    from agent.session_workspaces.safe_cleanup import remove_workspace

    if root.parent != Path(root).resolve().parent or not root.name.startswith(
        "af-workspace-qualification-"
    ):
        raise RuntimeError("expected a fresh native qualification fixture")
    workspace = (
        root
        / "command-workspaces"
        / ("session-" + hashlib.sha256(b"qualification-190").hexdigest())
    )
    supplies = root / "production-worker-source"
    requests = root / "production-requests"
    workspace.mkdir(parents=True)
    supplies.mkdir()
    requests.mkdir()
    for source in [HERE / "production_fixture.py", *(SOURCE / name for name in WORKER_FILES)]:
        target = supplies / source.name
        shutil.copyfile(source, target)
        if hashlib.sha256(target.read_bytes()).hexdigest() != report["source_files"][source.name]:
            raise RuntimeError("worker source changed since the evidence snapshot")
    host_sid = native.current_identity().sid
    derived_env = env | {key: str(workspace) for key in ("TEMP", "TMP", "TMPDIR")}
    context = sandbox_context(
        workdir=workspace,
        writable=True,
        additional_roots=((requests, False), (supplies, False)),
        network_enabled=False,
    )

    def command(action: str, argv: tuple[str, ...]) -> dict[str, Any]:
        op = "production-" + action
        event: dict[str, Any] = {"action": action, "run_id": op, "stage": "start"}
        report["commands"].append(event)
        proc = runtime.start_process(
            argv=(str(python), "-I", "-B", *argv),
            workdir=workspace,
            env=derived_env,
            mode="buffered",
            session_id="workspace-qualification",
            run_id=op,
            tool_call_id=op,
            sandbox=context,
        )
        proc = runtime.wait(
            proc.process_id, session_id="workspace-qualification", run_id=op, timeout_seconds=30
        )
        event.update(
            phase=proc.phase,
            execution_result=proc.execution_result,
            resource_state=proc.resource_state,
            exit_code=proc.exit_code,
            sandbox_type=proc.sandbox_type,
            dropped_bytes=proc.dropped_bytes,
            stderr=proc.stderr_tail.decode("utf-8", errors="replace"),
            stage="wait",
        )
        if proc.stdout_tail and not proc.dropped_bytes:
            event["result"] = json.loads(proc.stdout_tail)
        if (
            proc.sandbox_type != "windowsRestrictedToken"
            or proc.exit_code != 0
            or not isinstance(event.get("result"), dict)
        ):
            raise RuntimeError(f"production {action} did not qualify")
        return event["result"]

    facts: dict[str, Any] = {}
    report["production"] = facts
    with native.pin_root(workspace) as held_root, native.pin_root(requests) as held_supplier:
        binding = held_root.binding
        created = command("create", (str(supplies / "production_fixture.py"),))
        if created.get("actor_sid") == host_sid or not created.get("directory_identity_preserved"):
            raise RuntimeError("fixture identity was not distinct or stable")
        facts["workspace_binding"] = asdict(binding)
        private = workspace / "private"
        selected, other = private / "selected.bin", private / "other.bin"
        facts["initial_enumeration_denied"] = _denied(private, directory=True)
        if not facts["initial_enumeration_denied"]:
            raise RuntimeError("missing initial host enumeration denial")
        for action in ("count", "read", "delete"):
            request = requests / "request.json"
            wire = {
                "schema_version": 1,
                "operation_id": "production-" + action,
                "host_sid": host_sid,
                "request_parent_binding": asdict(held_supplier.binding),
                "workspace_binding": asdict(binding),
                "workspace_path": str(workspace),
                "capability": action,
                "expires_at": time.time() + 45,
            }
            if action == "read":
                wire["selected_relative_paths"] = ["private/selected.bin"]
                with native.pin_relative(held_root, "private", directory=True) as directory:
                    wire["expected_selected"] = {
                        "private/selected.bin": asdict(
                            native.named_binding(directory, "selected.bin", directory=False)
                        )
                    }
            with request.open("x", encoding="utf-8") as stream:
                json.dump(wire, stream)
            outcome = command(action, (str(supplies / "maintenance_worker.py"), str(request)))
            request.unlink()
            if (
                outcome.get("status") != "verified"
                or outcome.get("operation_id") != wire["operation_id"]
            ):
                raise RuntimeError(f"worker reported incomplete {action}")
            if action == "count":
                with native.pin_relative(held_root, "private", directory=True) as directory:
                    ids = {
                        name: native.named_binding(directory, name, directory=False)
                        for name in (selected.name, other.name)
                    }
                denied = _denied(selected, directory=False) and _denied(other, directory=False)
                facts["after_count"] = {
                    "distinct_leaves": len(set(ids.values())) == 2,
                    "file_reads_denied": denied,
                }
                if not all(facts["after_count"].values()) or (
                    selected.stat().st_size != len(b"AF managed workspace selected\n")
                    or other.stat().st_size != len(b"AF managed workspace other\n")
                    or {f.name for f in private.iterdir()} != set(ids)
                ):
                    raise RuntimeError("enumeration grant did not preserve metadata-only access")
            elif action == "read":
                facts["after_read"] = {
                    "selected_matches": selected.read_bytes() == b"AF managed workspace selected\n",
                    "unselected_denied": _denied(other, directory=False),
                }
                if not all(facts["after_read"].values()):
                    raise RuntimeError("selected delivery or neighbor isolation failed")
    # Reopen against the original receipt without any root handle that could
    # conflict with the independent DELETE preflight.
    cleanup = remove_workspace(workspace, binding)
    facts["cleanup"] = asdict(cleanup)
    if cleanup.status != "complete" or cleanup.removed_count != 4 or workspace.exists():
        raise RuntimeError("ordinary host did not reclaim the bound fixture")
    report.update(
        status="completed", qualification="production_offline_worker_and_host_cleanup_passed"
    )
