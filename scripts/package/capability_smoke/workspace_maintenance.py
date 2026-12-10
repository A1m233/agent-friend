"""Verify the frozen recovery worker with a private, restricted-identity test workspace."""

from __future__ import annotations

import errno
import hashlib
import json
import shutil
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from agent.command_runtime import CommandRuntime
from agent.command_runtime.runtime import sandbox_context
from agent.session_workspaces import native
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceScope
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


def _confirmed_count(
    service: WorkspaceRecoveryService, session_id: str, scope: WorkspaceScope
) -> dict[str, Any]:
    """Use the same protected observation and confirmation as the settings entry."""
    if not service.note_failure(session_id, "doctor-denied", scope):
        raise RuntimeError("frozen workspace fault was not registered")
    observations = service.maintenance_failures({session_id: None})
    if (
        len(observations) != 1
        or observations[0].get("tool_call_id") != "doctor-denied"
        or observations[0]["resolved"]
        or observations[0]["operation"] is not None
    ):
        raise RuntimeError("frozen workspace preflight observation did not survive discovery")
    key = str(uuid4())
    fault = observations[0]["fault_id"]
    operation = service.start_registered(session_id, fault, key)["operation_id"]
    if service.start_registered(session_id, fault, key)["operation_id"] != operation:
        raise RuntimeError("frozen workspace confirmation launched a duplicate operation")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        result = service.get(session_id, operation)
        if result is None or result["status"] != "running":
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("frozen workspace count timed out")
    if (
        not result
        or result.get("status") != "verified"
        or result.get("usage_status") != "compliant"
        or result.get("operation_id") != operation
        or result.get("session_id") != session_id
    ):
        raise RuntimeError(f"frozen workspace confirmation failed: {result}")
    # The public snapshot intentionally omits privileged worker diagnostics. Bind
    # the private count receipt before the next capability replaces this audit.
    receipts = [
        json.loads(path.read_bytes())
        for path in service.manager.store.directory.glob("workspace-maintenance-*.json")
    ]
    if (
        len(receipts) != 1
        or receipts[0].get("operation_id") != operation
        or receipts[0].get("scope_key") != scope.key
        or receipts[0].get("binding") != asdict(scope.binding)
        or receipts[0].get("capability") != "count"
    ):
        raise RuntimeError("missing or mismatched frozen workspace count receipt")
    return receipts[0]


def _verify_reopen(service: WorkspaceRecoveryService, session_id: str, operation: str) -> None:
    rows = service.maintenance_failures({session_id: None})
    result = service.get(session_id, operation)
    if (
        len(rows) != 1
        or not rows[0]["resolved"]
        or (rows[0]["operation"] or {}).get("operation_id") != operation
        or service.maintenance_session(operation) != session_id
        or not result
        or result.get("operation_id") != operation
        or result.get("status") != "verified"
        or result.get("usage_status") != "compliant"
    ):
        raise RuntimeError("frozen workspace did not recover the completed operation after reopen")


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
    # Qualification cannot provision accounts or repair a shared sandbox.
    with runtime.ready_sandbox_scope():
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
        count = _confirmed_count(service, session_id, scope)
        _require_worker("count", count)
        if (count["usage_status"], count["files"], count["bytes"]) != ("compliant", 2, 57):
            raise RuntimeError(f"frozen workspace did not account for both files: {count}")
        service.close()
        manager = WorkspaceManager(data_root / "command-workspaces", data_root / "state")
        service = WorkspaceRecoveryService(manager, runtime)
        _verify_reopen(service, session_id, count["operation_id"])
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
    if not any(
        w.process_id == worker_ids["count"] and w.run_id == w.tool_call_id == count["operation_id"]
        for w in workers
    ):
        raise RuntimeError("frozen workspace count worker does not match the confirmed operation")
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
        "confirmedOperation": {"operationId": count["operation_id"], "serviceReopen": "verified"},
        "count": {"files": count["files"], "bytes": count["bytes"], "contentAccess": "denied"},
        "read": {"selectedContent": "verified", "unselectedContent": "denied"},
        "workers": {
            kind: {"processId": pid, "resourceState": "closed"} for kind, pid in worker_ids.items()
        },
        "cleanup": cleanup,
    }
