"""Verify the frozen recovery worker with a private, restricted-identity test workspace."""

from __future__ import annotations

import errno
import hashlib
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from agent.command_runtime import CommandRuntime
from agent.command_runtime.runtime import sandbox_context
from agent.session_workspaces import native
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService

# Use the private-staging/ordinary-child move from workspace_probe/production_fixture.py.
# The packaged Python creates the files. Only the frozen product can grant host access.
_CREATE_FIXTURE = """
import pathlib, tempfile
root = pathlib.Path.cwd()
if root.parent.name != "command-workspaces" or not root.name.startswith("session-") or any(root.iterdir()):
    raise RuntimeError("expected an empty doctor workspace")
staging = pathlib.Path(tempfile.mkdtemp(prefix="private-staging-", dir=root))
artifact = staging / "artifact"
artifact.mkdir()
(artifact / "selected.bin").write_bytes(b"AF managed workspace selected\\n")
(artifact / "other.bin").write_bytes(b"AF managed workspace other\\n")
before = artifact.stat()
private = root / "private"
artifact.rename(private)
staging.rmdir()
after = private.stat()
if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
    raise RuntimeError("fixture directory identity changed")
print("created-private-pair")
"""


def _require_access_denied(path: Path) -> None:
    try:
        path.read_bytes()
    except PermissionError as error:
        winerror = getattr(error, "winerror", None)
        # Path.open uses the C runtime, which can report EACCES without a Win32 code.
        if winerror == 5 or (winerror is None and error.errno == errno.EACCES):
            return
        raise
    raise RuntimeError(f"workspace doctor unexpectedly read {path.name}")


def _require_worker(capability: str, result: dict[str, Any]) -> None:
    if (
        result.get("status") != "verified"
        or result.get("worker_execution") != "exited"
        or result.get("worker_exit_code") != 0
    ):
        raise RuntimeError(f"frozen workspace {capability} worker failed: {result}")


def run_workspace_smoke(
    codex_executable: Path,
    codex_home: Path,
    base_python: Path,
    env: dict[str, str],
) -> dict[str, Any]:
    if not getattr(sys, "frozen", False):
        raise RuntimeError("workspace smoke requires a frozen runtime")
    # On a failed/unknown worker outcome retain only this isolated fixture for diagnosis.
    data_root = Path(tempfile.mkdtemp(prefix="af-frozen-workspace-")).resolve()
    runtime = CommandRuntime(
        codex_executable,
        codex_home=codex_home,
        execution_root=data_root / "execution",
        lifecycle_dir=data_root / "lifecycle",
    )
    try:
        if not runtime.windows_sandbox_ready:
            raise RuntimeError("workspace smoke requires a ready Windows sandbox")
        result = _verify_workspace(runtime, data_root, base_python, env)
    except Exception as error:
        raise RuntimeError(f"{error} (doctor workspace retained at {data_root})") from error
    finally:
        runtime.close()
    shutil.rmtree(data_root)
    return result


def _verify_workspace(
    runtime: CommandRuntime, data_root: Path, base_python: Path, env: dict[str, str]
) -> dict[str, Any]:
    session_id = "frozen-workspace-maintenance"
    manager = WorkspaceManager(data_root / "command-workspaces", data_root / "state")
    scope = manager.ensure(manager.plan(session_id))
    sandbox = sandbox_context(
        workdir=scope.path,
        writable=True,
        additional_roots=((base_python.parent, False),),
        network_enabled=False,
    )
    creator = runtime.start_process(
        argv=(str(base_python), "-I", "-B", "-c", _CREATE_FIXTURE),
        workdir=scope.path,
        env=env | dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(scope.path)),
        mode="buffered",
        tool_call_id="workspace-fixture",
        sandbox=sandbox,
        session_id=session_id,
        run_id="create-private-files",
    )
    created = runtime.wait(
        creator.process_id, session_id=session_id, run_id="create-private-files", timeout_seconds=30
    )
    if not created.terminal():
        runtime.terminate(
            creator.process_id,
            session_id=session_id,
            run_id="create-private-files",
            reason="timeout",
        )
        raise RuntimeError("frozen workspace fixture timed out")
    deadline = time.monotonic() + 5
    while created.resource_state != "closed" and time.monotonic() < deadline:
        time.sleep(0.05)
        created = next(
            s
            for s in runtime.snapshots(session_id=session_id)
            if s.process_id == creator.process_id
        )
    if (
        created.execution_result != "exited"
        or created.resource_state != "closed"
        or created.sandbox_type != "windowsRestrictedToken"
        or created.exit_code != 0
        or created.dropped_bytes
        or created.stdout_tail.strip() != b"created-private-pair"
    ):
        raise RuntimeError(f"restricted workspace fixture failed: {created.to_dict()}")
    before = manager.inspect(scope)
    if before.status != "unknown" or not before.failure or before.failure.kind != "access_denied":
        raise RuntimeError(f"workspace fixture did not reproduce the host access denial: {before}")

    service = WorkspaceRecoveryService(manager, runtime)
    try:
        count = service.repair(scope)
        _require_worker("count", count)
        if (count["usage_status"], count["files"], count["bytes"]) != ("compliant", 2, 57):
            raise RuntimeError(f"frozen workspace did not account for both files: {count}")
        selected = scope.path / "private" / "selected.bin"
        other = selected.with_name("other.bin")
        _require_access_denied(selected)
        _require_access_denied(other)
        location = "private/selected.bin"
        with (
            native.pin_root(scope.path, expected=scope.binding) as root,
            native.pin_relative(root, "private", directory=True) as parent,
        ):
            selected_id = native.named_binding(parent, selected.name, directory=False)
        read = service.repair(
            scope,
            capability="read",
            selected=(location,),
            expected_selected={location: selected_id},
        )
        _require_worker("read", read)
        if selected.read_bytes() != b"AF managed workspace selected\n":
            raise RuntimeError("frozen workspace selected content mismatch")
        _require_access_denied(other)

        logical_session = data_root / "session"
        logical_session.touch(exist_ok=False)
        with manager.deleting_session(
            session_id,
            session_exists=logical_session.exists,
            grant_for_cleanup=service.grant_for_cleanup,
        ):
            logical_session.unlink()
        cleanup = manager.store.cleanup_status(scope.key)
        if (
            not cleanup
            or cleanup["status"] != "complete"
            or cleanup["removed_count"] != 4
            or cleanup.get("grant_status") != "verified"
            or cleanup.get("first_native_error") != 5
            or scope.path.exists()
        ):
            raise RuntimeError(f"frozen workspace cleanup did not settle: {cleanup}")
    finally:
        service.close()
    worker_ids = {"count": count["worker_process_id"], "read": read["worker_process_id"]}
    workers = runtime.snapshots(session_id=scope.key)
    delete_workers = [w for w in workers if w.run_id.endswith("_delete")]
    if len(workers) != 3 or len(delete_workers) != 1:
        raise RuntimeError("expected one count, read and delete worker for the bound workspace")
    worker_ids["delete"] = delete_workers[0].process_id
    if {w.process_id for w in workers} != set(worker_ids.values()) or any(
        w.tool_name != "workspace_maintenance"
        or w.execution_result != "exited"
        or w.resource_state != "closed"
        or w.exit_code != 0
        or w.sandbox_type != "windowsRestrictedToken"
        for w in workers
    ):
        raise RuntimeError("restricted workspace workers lack confirmed resource closure")
    with Path(sys.executable).open("rb") as launcher:
        digest = hashlib.file_digest(launcher, "sha256").hexdigest()
    return {
        "status": "verified",
        "stagedExeSha256": digest,
        "creatorSandbox": created.sandbox_type,
        "creatorResources": created.resource_state,
        "initialHostFailure": before.failure.kind,
        "count": {"files": count["files"], "bytes": count["bytes"], "contentAccess": "denied"},
        "read": {"selectedContent": "verified", "unselectedContent": "denied"},
        "workers": {
            kind: {"processId": pid, "resourceState": "closed"} for kind, pid in worker_ids.items()
        },
        "cleanup": cleanup,
    }
