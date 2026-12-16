"""Frozen-image readiness, preparation resources and private worker diagnostics."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from agent.command_runtime import CommandProcessSnapshot, CommandRuntime
from agent.command_runtime.lifecycle.helpers import HelperCleanupUnconfirmed
from agent.execution_environment.models import ManagedEnvironmentError
from agent.session_workspaces import native
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService, _public

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows frozen worker")


@pytest.mark.parametrize(
    "case", ["bootloader", "prepare_failed", "prepare_unknown", "unrelated_sibling", "backend_busy"]
)
def test_frozen_worker_prepares_only_product_bundle_and_retains_real_resource_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    manager = WorkspaceManager(tmp_path / "command-workspaces")
    scope = manager.ensure(manager.plan("session"))
    runtime = CommandRuntime(
        None,
        codex_home=tmp_path / "home",
        execution_root=tmp_path / "exec",
        lifecycle_dir=tmp_path / "lifecycle",
        exec_server_command=["synthetic"],
    )
    service = WorkspaceRecoveryService(manager, runtime)
    bundle = tmp_path / "python"
    internal = bundle / "_internal"
    internal.mkdir(parents=True)
    image = bundle / "agent-friend-runtime.exe"
    image.touch()
    for name in ("base_library.zip", f"python{sys.version_info.major}{sys.version_info.minor}.dll"):
        (internal / name).touch()
    if case == "unrelated_sibling":
        (bundle / "user-file").touch()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(image))
    monkeypatch.setattr(sys, "_MEIPASS", str(internal), raising=False)
    identity = ModuleType("agent_friend_build_identity")
    monkeypatch.setattr(
        identity,
        "BUILD_IDENTITY_JSON",
        json.dumps({"buildId": "fixture", "productVersion": "1", "sourceCommit": "abcdef"}),
        raising=False,
    )
    monkeypatch.setitem(sys.modules, "agent_friend_build_identity", identity)
    selected = scope.path / "private"
    selected.write_bytes(b"selected")
    with native.pin_root(scope.path) as root:
        identity_binding = native.named_binding(root, selected.name, directory=False)

    def deny_read(*args: Any, **kwargs: Any) -> None:
        assert args[1] == "read" and args[2] == (selected.name,)
        raise PermissionError

    monkeypatch.setattr(service, "_verify", deny_read)
    calls: list[str] = []
    op = "test-frozen"
    ticket = None
    marker = "[PYI-1337:ERROR] Failed to load Python DLL"
    if case == "backend_busy":
        monkeypatch.setattr(runtime._recovery, "_ready", lambda: False)
    monkeypatch.setattr(
        runtime._recovery,
        "_recover",
        lambda *a, **k: pytest.fail("maintenance initiated backend repair"),
    )

    def prepare(roots: Iterable[Path], *, check_cancelled: Callable[[], None]) -> None:
        calls.append("prepare")
        check_cancelled()
        assert list(roots) == [bundle]
        (attempt,) = manager.store.pending_intents(scope.key)
        owner, worker = attempt.data["workers"][op]
        assert worker and owner == runtime.instance_id
        command = runtime.command_resource_record(worker)
        assert command and command.phase == "preparing" and command.session_id == scope.key
        (child,) = [r for r in runtime._lifecycle.records() if r.kind == "prepare"]
        assert child.parent_operation_id == command.operation_id
        if case.startswith("prepare_"):
            failure = ManagedEnvironmentError("managed_environment_read_access_failed", "fixture")
            if case == "prepare_unknown":
                raise failure from HelperCleanupUnconfirmed("fixture")
            raise failure

    def start(**values: Any) -> None:
        nonlocal ticket
        calls.append("start")
        ticket = values
        assert values["argv"][:3] == (str(image), "workspace-maintenance", "--request")
        assert json.loads(Path(values["argv"][3]).read_bytes())["operation_id"] == op
        (attempt,) = manager.store.pending_intents(scope.key)
        assert values["process_id"] == attempt.data["workers"][op][1]
        runtime._lifecycle.change(
            values["process_id"],
            phase="finished",
            execution_result="exited",
            resource_state="closed",
            exit_code=-1,
        )

    def wait(process_id: str, **kw: Any) -> CommandProcessSnapshot:
        assert ticket and ticket["process_id"] == process_id
        return CommandProcessSnapshot(
            process_id,
            scope.key,
            op,
            op,
            "buffered",
            tool_name="workspace_maintenance",
            phase="finished",
            execution_result="exited",
            resource_state="closed",
            exit_code=-1,
            sandbox_type="windowsRestrictedToken",
            stderr_tail=(marker + "x" * 4000).encode(),
        )

    monkeypatch.setattr(
        "agent.execution_environment.windows_read_access.prepare_read_access", prepare
    )
    monkeypatch.setattr(runtime, "start_process", start)
    monkeypatch.setattr(runtime, "wait", wait)
    try:
        result = service.repair(
            scope,
            capability="read",
            selected=[selected.name],
            expected_selected={selected.name: identity_binding},
            operation_id=op,
        )
        if case in {"unrelated_sibling", "backend_busy"}:
            assert not calls
            assert result["error_code"] == (
                "workspace_worker_image_untrusted"
                if case == "unrelated_sibling"
                else "workspace_worker_unavailable"
            )
        elif case == "bootloader":
            assert calls == ["prepare", "start"] and result["status"] == "partial"
            evidence = json.loads(
                next(manager.store.directory.glob("workspace-maintenance-*.json")).read_bytes()
            )
            assert evidence["worker_exit_code"] == -1
            diagnostic = evidence["worker_stderr"]
            assert diagnostic["category"] == "python_dll_load" and diagnostic["truncated"]
            assert diagnostic["excerpt"].startswith(marker) and len(diagnostic["excerpt"]) <= 1024
            assert "worker_stderr" not in _public(result)
        else:
            assert calls == ["prepare"] and result["worker_execution"] == "not_started"
            record = runtime.command_resource_record(result["worker_process_id"])
            assert record and record.execution_result == "not_started"
            assert record.dispatch_sealed and record.start_disposition == "not_submitted"
            (child,) = [
                item
                for item in runtime._lifecycle.records()
                if item.parent_operation_id == record.operation_id
            ]
            assert child.kind == "prepare" and child.first_failure == "read_access_failed"
            if case == "prepare_unknown":
                assert (
                    result["phase"] == "requires_reconciliation"
                    and record.resource_state == "unverified"
                )
                assert record.resource_evidence == "preparation_children_pending"
                assert child.reconciliation_required and child.resource_state == "unverified"
                assert result["worker_process_id"] in service._uncertain
                receipt = manager.store.snapshot(scope.key, scope.binding).receipt
                assert receipt and receipt.status == "running"
                # Only the original helper's late receipt can settle this preparation.
                # The runtime must publish the parent closure to the workspace observer.
                runtime._lifecycle.change(
                    child.operation_id,
                    phase="finished",
                    resource_state="closed",
                    resource_evidence="owned_helper_closed",
                    reconciliation_required=False,
                )
                runtime._reconcile_sandbox_operations()
                service._executor.shutdown(wait=True)
                assert record.operation_id not in service._uncertain
                receipt = manager.store.snapshot(scope.key, scope.binding).receipt
                assert receipt and receipt.status == "failed"
                assert receipt.last_error == "workspace_access_denied"
                assert not manager.store.pending_intents(scope.key)
                assert calls == ["prepare"]
            else:
                assert result["error_code"] == "managed_environment_read_access_failed"
                assert child.resource_evidence == "owned_helper_closed"
                assert result["resource_state"] == "closed"
            parent = runtime.command_resource_record(record.operation_id)
            assert parent and parent.phase == "finished" and parent.resource_state == "closed"
            assert parent.resource_evidence == "preparation_children_closed"
            assert not parent.reconciliation_required and parent.execution_result == "not_started"
    finally:
        runtime.close()
        service.close()
