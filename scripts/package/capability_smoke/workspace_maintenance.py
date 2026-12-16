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

from agent.command_runtime import CommandProcessSnapshot, CommandRuntime
from agent.command_runtime.runtime import sandbox_context
from agent.session_workspaces import native
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceScope
from agent.session_workspaces.recovery import WorkspaceRecoveryService

# Move private leaves to an enumerable parent so the host can identify one by
# name without being able to read it. A separately denied directory exercises
# the grant for traversal during authorized deletion.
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
for name in ("selected.bin", "other.bin"):
    leaf = artifact / name
    before = leaf.stat()
    target = root / name
    leaf.rename(target)
    after = target.stat()
    if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
        raise RuntimeError("fixture file identity changed")
(artifact / "cleanup.bin").write_bytes(b"AF private cleanup fixture\\n")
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


def _verify_reopen(
    service: WorkspaceRecoveryService, scope: WorkspaceScope, operation: str, worker_id: str
) -> None:
    """Bind the completed read to the same root and worker after restarting the service."""
    snapshot = service.manager.store.snapshot(scope.key, scope.binding)
    receipt = snapshot.receipt
    if (
        not receipt
        or receipt.operation_id != operation
        or receipt.kind != "maintenance"
        or receipt.status != "verified"
        or snapshot.uses
        or service.manager.store.pending_intents(scope.key)
    ):
        raise RuntimeError("frozen workspace did not recover the completed read after reopen")
    audits = [
        json.loads(path.read_bytes())
        for path in service.manager.store.directory.glob("workspace-maintenance-*.json")
    ]
    if (
        len(audits) != 1
        or audits[0].get("operation_id") != operation
        or audits[0].get("worker_process_id") != worker_id
        or audits[0].get("scope_key") != scope.key
        or audits[0].get("binding") != asdict(scope.binding)
        or audits[0].get("capability") != "read"
    ):
        raise RuntimeError("missing or mismatched frozen workspace read receipt")
    _require_worker("read", audits[0])


def _require_private_directory(scope: WorkspaceScope) -> None:
    # Use the same rights the cleanup service checks before an enumeration grant.
    # A missing branch, inaccessible root or sharing violation is not evidence.
    with native.pin_root(scope.path, expected=scope.binding) as root:
        native.named_binding(root, "private", directory=True)
        try:
            with native.pin_relative(root, "private", directory=True, access="list"):
                raise RuntimeError("frozen workspace unexpectedly listed the private directory")
        except PermissionError as error:
            winerror = getattr(error, "winerror", None)
            if winerror == 5 or (winerror is None and error.errno == errno.EACCES):
                return
            raise


def _verify_workers(
    workers: tuple[CommandProcessSnapshot, ...],
    scope: WorkspaceScope,
    read: dict[str, Any],
    grant: dict[str, Any],
) -> dict[str, str]:
    """Match the observed processes to the stages actually required by this ACL."""
    if (
        grant.get("receipt") != f"delete:{scope.key}"
        or grant.get("binding") != asdict(scope.binding)
        or grant.get("status") != "verified"
    ):
        raise RuntimeError("frozen workspace cleanup receipt does not match the original scope")
    # The directory was not enumerable at deletion. Recheck DELETE afterwards:
    # existing rights can make a second grant unnecessary.
    stages = grant["stages"]
    if [stage["capability"] for stage in stages] not in (["count"], ["count", "delete"]):
        raise RuntimeError("unexpected frozen workspace cleanup stages")
    ids = {"read": read["worker_process_id"]}
    for stage in stages:
        capability = stage["capability"]
        _require_worker(capability, stage)
        ids[capability] = stage["worker_process_id"]
    by_pid = {worker.process_id: worker for worker in workers}
    if len(ids) != len(workers) or set(ids.values()) != set(by_pid) or len(by_pid) != len(ids):
        raise RuntimeError("frozen workspace worker identities do not match the receipts")
    cleanup_ids = set()
    for capability, pid in ids.items():
        worker = by_pid[pid]
        if (
            worker.tool_name != "workspace_maintenance"
            or worker.run_id != worker.tool_call_id
            or worker.execution_result != "exited"
            or worker.resource_state != "closed"
            or worker.exit_code != 0
            or worker.sandbox_type != "windowsRestrictedToken"
        ):
            raise RuntimeError("restricted workspace worker lacks confirmed resource closure")
        if capability == "read":
            if worker.run_id != read["operation_id"]:
                raise RuntimeError("frozen workspace read operation changed")
        else:
            if not worker.run_id.startswith("clean_") or not worker.run_id.endswith(
                "_" + capability
            ):
                raise RuntimeError("wrong cleanup capability for the observed process")
            cleanup_ids.add(worker.run_id.removesuffix("_" + capability))
    if len(cleanup_ids) != 1:
        raise RuntimeError("frozen workspace cleanup workers belong to different operations")
    return ids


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
    _require_private_directory(scope)
    service = WorkspaceRecoveryService(manager, runtime)
    try:
        manager.preflight(scope)
        _require_private_directory(scope)
        if runtime.snapshots(session_id=scope.key):
            raise RuntimeError("workspace admission launched a maintenance worker")
        selected = scope.path / "selected.bin"
        other = selected.with_name("other.bin")
        _require_access_denied(selected)
        _require_access_denied(other)
        location = selected.name
        with native.pin_root(scope.path, expected=scope.binding) as root:
            selected_id = native.named_binding(root, selected.name, directory=False)
        read = service.repair(
            scope,
            capability="read",
            selected=(location,),
            expected_selected={location: selected_id},
        )
        _require_worker("read", read)
        service.close()
        manager = WorkspaceManager(data_root / "command-workspaces", data_root / "state")
        service = WorkspaceRecoveryService(manager, runtime)
        _verify_reopen(service, scope, read["operation_id"], read["worker_process_id"])
        manager.preflight(scope)
        _require_private_directory(scope)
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
            or cleanup["removed_count"] != 5
            or cleanup.get("grant_status") != "verified"
            or cleanup.get("first_native_error") != 5
            or scope.path.exists()
        ):
            raise RuntimeError(f"frozen workspace cleanup did not settle: {cleanup}")
    finally:
        service.close()
    (grant_path,) = manager.store.directory.glob("workspace-cleanup-grant-*.json")
    worker_ids = _verify_workers(
        runtime.snapshots(session_id=scope.key), scope, read, json.loads(grant_path.read_bytes())
    )
    with Path(sys.executable).open("rb") as launcher:
        digest = hashlib.file_digest(launcher, "sha256").hexdigest()
    return {
        "status": "verified",
        "stagedExeSha256": digest,
        "creatorSandbox": created.sandbox_type,
        "creatorResources": created.resource_state,
        "initialHostFailure": "access_denied",
        "readOperation": {"operationId": read["operation_id"], "serviceReopen": "verified"},
        "privateDirectory": "denied_until_cleanup",
        "read": {"selectedContent": "verified", "unselectedContent": "denied"},
        "workers": {
            kind: {"processId": pid, "resourceState": "closed"} for kind, pid in worker_ids.items()
        },
        "cleanup": cleanup,
    }
