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
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService, _public
from agent.session_workspaces.types import AccessFailure, Usage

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
    monkeypatch.setattr(
        manager,
        "inspect",
        lambda *a, **k: Usage("unknown", 0, 0, AccessFailure("access_denied", "private", 5, 13)),
    )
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
        (attempt,) = manager.store.count_attempts(op)
        assert attempt.worker_id and attempt.runtime_id == runtime.instance_id
        command = runtime.command_resource_record(attempt.worker_id)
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
        (attempt,) = manager.store.count_attempts(op)
        assert values["process_id"] == attempt.worker_id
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
        result = service.repair(scope, operation_id=op)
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
            if case == "prepare_unknown":
                assert (
                    result["phase"] == "requires_reconciliation"
                    and record.resource_state == "unverified"
                )
                assert result["worker_process_id"] in service._uncertain
                receipt = manager.store.snapshot(scope.key, scope.binding).receipt
                assert receipt and receipt.status == "running"
                # Deliver exact positive closure solely to clean up this synthetic helper fixture.
                runtime._lifecycle.change(
                    record.operation_id,
                    phase="finished",
                    resource_state="closed",
                    reconciliation_required=False,
                )
                runtime._publish_state(runtime._processes[record.operation_id])
            else:
                assert result["error_code"] == "managed_environment_read_access_failed"
                assert record.phase == "finished" and record.resource_state == "not_created"
    finally:
        runtime.close()
        service.close()
