"""A crashed count may be verified without relaunching either command."""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from agent.command_runtime import CommandRuntime
from agent.command_runtime.lifecycle import store as lifecycle
from agent.command_runtime.lifecycle.store import LifecycleStore
from agent.session_workspaces.count_reconciliation import count_owner
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceScope, WorkspaceUnavailable
from agent.session_workspaces.recovery import WorkspaceRecoveryService, _Journal, _key
from agent.session_workspaces.types import AccessFailure, Usage

DENIED = Usage("unknown", 0, 0, AccessFailure("access_denied", "private"))


class OfflineService(WorkspaceRecoveryService):
    _tracks_owned_jobs = True

    @property
    def available(self) -> bool:
        return True


def _deny_private(scope: WorkspaceScope, monkeypatch: pytest.MonkeyPatch) -> None:
    # Both recovery's read-only inspection and write admission must see the same failure.
    private = scope.path / "private"
    private.mkdir()
    scan = os.scandir

    def deny_private(path: Path) -> Any:
        if path == private:
            raise PermissionError(13, "fixture cannot enumerate this directory")
        return scan(path)

    monkeypatch.setattr(os, "scandir", deny_private)


def _assert_denied(manager: WorkspaceManager, scope: WorkspaceScope) -> None:
    with pytest.raises(WorkspaceUnavailable, match="usage_unavailable") as caught:
        manager.preflight(scope)
    assert caught.value.scope == scope
    failure = caught.value.usage.failure
    assert failure and failure.kind == "access_denied" and failure.relative_path == "private"


def test_closed_failed_count_preserves_original_error_and_permits_independent_quota_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, scope = _setup(tmp_path)
    runtime = _reopen(tmp_path)
    service = OfflineService(manager, runtime)
    calls = []

    def failed(
        _scope: WorkspaceScope, capability: str, selection: tuple[str, ...], op: str
    ) -> dict[str, str]:
        calls.append(op)
        worker = "proc_" + uuid4().hex
        manager.store.mark_count_dispatch(scope.key, scope.binding, op, runtime.instance_id, worker)
        runtime._lifecycle.begin(worker, session_id=scope.key, run_id=op, tool_call_id=op)
        runtime._lifecycle.change(
            worker, phase="finished", execution_result="exited", resource_state="closed"
        )
        return {
            "status": "failed",
            "phase": "worker_exited",
            "error_code": "workspace_unknown_owner",
        }

    monkeypatch.setattr(service, "_worker", failed)
    try:
        with monkeypatch.context() as denied:
            _deny_private(scope, denied)
            assert service.note_failure("test-session", "call", scope)
            initial = service.start("test-session", "call", "first")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                current = service.get("test-session", initial["operation_id"])
                if current and current["status"] != "running":
                    break
                time.sleep(0.02)
            assert current and current["error_code"] == "workspace_count_retry_available"
            receipt = manager.store.snapshot(scope.key, scope.binding).receipt
            assert receipt and receipt.last_error == "workspace_unknown_owner"
            assert service.start("test-session", "call", "first") == current
            _assert_denied(manager, scope)
        assert manager.preflight(scope).status == "compliant"
        next_click = service.start("test-session", "call", "confirmed")
        assert next_click["operation_id"] != initial["operation_id"]
        assert calls == [initial["operation_id"]]
        service._executor.shutdown(wait=True)
    finally:
        service.close()
        runtime.close()


def _setup(root: Path) -> tuple[WorkspaceManager, WorkspaceScope]:
    manager = WorkspaceManager(root / "command-workspaces")
    return manager, manager.ensure(manager.plan("test-session"))


def _interrupted(
    manager: WorkspaceManager,
    scope: WorkspaceScope,
    *,
    dispatch: bool = True,
    public: bool = True,
    admitted: bool = True,
) -> tuple[str, str]:
    op = ("wrec_" if public else "post_") + uuid4().hex
    proc = "proc_" + uuid4().hex
    if public:
        index = _Journal(manager.store.directory)
        fk = _key("test-session", "call")
        with index.record() as journal:
            journal["faults"][fk] = {
                "scope_key": scope.key,
                "binding": asdict(scope.binding),
                "first_failure": asdict(DENIED.failure) if DENIED.failure else {},
                "created": time.time(),
            }
            journal["operations"][op] = {
                "operation_id": op,
                "scope_key": scope.key,
                "session_id": "test-session",
                "fault_key": fk,
                "status": "running",
                "phase": "repairing" if admitted else "queued",
                "version": 1,
                "binding": asdict(scope.binding),
                "created": time.time(),
                "count_protocol": 1,
            }
            journal["requests"][_key("test-session", "old-request")] = {"op": op, "fault": fk}
    if admitted:
        manager.store.begin_maintenance(
            scope.key,
            scope.binding,
            op,
            kind="maintenance",
            count_runtime="original",
            public_count=public,
        )
        if dispatch:
            manager.store.mark_count_dispatch(scope.key, scope.binding, op, "original", proc)
    return op, proc


def _lifecycle(root: Path, scope: WorkspaceScope, op: str, proc: str, state: str) -> None:
    store = LifecycleStore(
        "wrong-owner" if state == "wrong_owner" else "original", root / "lifecycle"
    )
    try:
        if state == "missing":
            return
        store.begin(
            proc,
            session_id=scope.key if state != "wrong_root" else "unrelated",
            run_id=op,
            tool_call_id=op if state != "wrong_operation" else "different",
            scope="host" if state == "wrong_domain" else "sandbox",
            executor_instance_id="original-executor",
            uptime_ms=1,
        )
        store.change(
            proc,
            phase="finished",
            start_disposition="acknowledged",
            dispatch_sealed=True,
            resource_evidence=(
                "closure_unconfirmed"
                if state == "unknown"
                else "failed_executor_owned_scope_closed"
            ),
            resource_state="unverified" if state == "unknown" else "closed",
            execution_result="unknown",
            reconciliation_required=state == "unknown",
        )
    finally:
        store.close()


def _reopen(root: Path, instance: str = "replacement") -> CommandRuntime:
    return CommandRuntime(
        None,
        codex_home=root / "home",
        execution_root=root / "exec",
        lifecycle_dir=root / "lifecycle",
        runtime_instance_id=instance,
    )


def _forbid_launch(*args: Any, **kwargs: Any) -> None:
    pytest.fail("an observation must never dispatch a worker or business command")


@pytest.mark.parametrize("schema", [1, 2], ids=["v1-migration", "v2-reopen"])
def test_interrupted_count_survives_journal_upgrade_until_boot_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, schema: int
) -> None:
    manager, scope = _setup(tmp_path)
    op, proc = _interrupted(manager, scope)
    monkeypatch.setattr(lifecycle, "capture_boot_observation", lambda: "boot-A")
    monkeypatch.setattr(lifecycle, "uptime_ms", lambda: 5)
    journal = tmp_path / "lifecycle"
    LifecycleStore("fixture", journal).close()
    # Freeze the historical wire shape independently of the current writer.
    # This is a synthetic worker record, not an installer or user-data fixture.
    worker: dict[str, Any] = {
        "operation_id": proc,
        "runtime_instance_id": "original",
        "kind": "command",
        "scope": "sandbox",
        "parent_operation_id": None,
        "executor_instance_id": "old-executor",
        "session_id": scope.key,
        "run_id": op,
        "tool_call_id": op,
        "phase": "finished",
        "execution_result": "unknown",
        "resource_state": "unverified",
        "resource_evidence": "start_unconfirmed",
        "reconciliation_required": True,
        "stop_reason": None,
        "exit_code": None,
        "first_failure": "start_unconfirmed",
        "failures": ["start_unconfirmed"],
        "created_at": 10.0,
        "updated_at": 11.0,
        "uptime_ms": 50_000,
        "version": 3,
    }
    if schema == 2:
        worker.update(
            start_disposition="may_have_started", dispatch_sealed=True, boot_observation="boot-A"
        )
    payload = {"records": [worker], "recoveries": []}
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    state = journal / "state.json"
    state.write_text(
        json.dumps({"schemaVersion": schema, "payloadSha256": digest, **payload}), encoding="utf-8"
    )
    monkeypatch.setattr(CommandRuntime, "start_process", _forbid_launch)
    monkeypatch.setattr(OfflineService, "_worker", _forbid_launch)
    for owner in ("upgraded", "same-boot", "after-reboot"):
        if owner == "after-reboot":
            monkeypatch.setattr(lifecycle, "capture_boot_observation", lambda: "boot-B")
            monkeypatch.setattr(lifecycle, "compare_boot_observations", lambda a, b: "changed")
        runtime = _reopen(tmp_path, owner)
        service = OfflineService(manager, runtime)
        try:
            service._executor.shutdown(wait=True)
            record = runtime.command_resource_record(proc)
            assert record and record.first_failure == "start_unconfirmed"
            assert record.execution_result == "unknown" and record.boot_observation == "boot-A"
            assert json.loads(state.read_bytes())["schemaVersion"] == 2
            current = service.get("test-session", op)
            assert current and service.start("test-session", "call", "old-request") == current
            receipt = manager.store.snapshot(scope.key, scope.binding).receipt
            if owner != "after-reboot":
                assert current["phase"] == "requires_reconciliation"
                assert receipt and receipt.status == "running"
                assert record.reconciliation_required and record.resource_state == "unverified"
                assert record.start_disposition == (
                    "legacy_unknown" if schema == 1 else "may_have_started"
                )
            else:
                assert (current["status"], current["usage_status"]) == ("verified", "compliant")
                assert receipt and receipt.status == "verified"
                assert record.resource_evidence == "system_restarted"
                assert not manager.store.count_attempts(op)
                assert manager.preflight(scope).status == "compliant"
        finally:
            service.close()
            runtime.close()


@pytest.mark.parametrize(
    "state",
    [
        "closed",
        "unknown",
        "wrong_owner",
        "wrong_domain",
        "wrong_root",
        "wrong_operation",
        "missing",
    ],
)
def test_only_exact_settled_worker_allows_host_verification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    manager, scope = _setup(tmp_path)
    op, proc = _interrupted(manager, scope)
    _lifecycle(tmp_path, scope, op, proc, state)
    runtime = _reopen(tmp_path)
    monkeypatch.setattr(runtime, "start_process", _forbid_launch)
    monkeypatch.setattr(OfflineService, "_worker", _forbid_launch)
    service = OfflineService(manager, runtime)
    try:
        response = service.get("test-session", op)
        assert response
        for _ in range(50):
            if response["status"] != "running":
                break
            time.sleep(0.02)
            response = service.get("test-session", op)
            assert response
        if state == "closed":
            assert (response["status"], response["usage_status"]) == ("verified", "compliant")
            assert service.get("test-session", op) == response
        else:
            assert response["phase"] == "requires_reconciliation"
            receipt = manager.store.snapshot(scope.key, scope.binding).receipt
            assert receipt and receipt.status == "running"
        assert service.get("other-session", op) is None
        assert service.start("test-session", "call", "old-request")["operation_id"] == op
    finally:
        service.close()
        runtime.close()


def test_verified_overquota_and_sql_projection_survive_interrupted_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.session_workspaces.count_reconciliation import reconciled_count

    manager, scope = _setup(tmp_path)
    op, proc = _interrupted(manager, scope)
    _lifecycle(tmp_path, scope, op, proc, "closed")
    runtime = _reopen(tmp_path)
    monkeypatch.setattr(runtime, "start_process", _forbid_launch)
    monkeypatch.setattr(manager, "inspect", lambda *a, **kw: Usage("exceeded", 2000, 10))
    # SQL has finished this attempt, then a different operation replaces the root's receipt
    # before the interrupted UI journal has published the result.
    result = reconciled_count(manager, runtime, op, public_scope=scope)
    assert result and result["usage_status"] == "exceeded"
    next_op = manager.store.begin_maintenance(
        scope.key, scope.binding, "replacement-ticket", kind="maintenance"
    )
    service = OfflineService(manager, runtime)
    try:
        snapshot = service.get("test-session", op)
        assert (
            snapshot and snapshot["usage_status"] == "exceeded" and snapshot["status"] == "verified"
        )
        assert manager.store.snapshot(scope.key, scope.binding).receipt == next_op
        assert not manager.store.count_attempts(op)
    finally:
        service.close()
        runtime.close()


def test_partial_count_allows_a_new_confirmation_once_but_writes_still_require_accounting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, scope = _setup(tmp_path)
    op, proc = _interrupted(manager, scope)
    _lifecycle(tmp_path, scope, op, proc, "closed")
    runtime = _reopen(tmp_path)
    monkeypatch.setattr(runtime, "start_process", _forbid_launch)
    _deny_private(scope, monkeypatch)
    service = OfflineService(manager, runtime)
    calls = []

    def next_worker(
        s: WorkspaceScope, capability: str, selected: tuple[str, ...], oid: str
    ) -> dict[str, str]:
        calls.append(oid)
        second = "proc_" + uuid4().hex
        manager.store.mark_count_dispatch(s.key, s.binding, oid, runtime.instance_id, second)
        runtime._lifecycle.begin(
            second, scope="sandbox", session_id=s.key, run_id=oid, tool_call_id=oid
        )
        runtime._lifecycle.change(
            second, phase="finished", resource_state="closed", execution_result="unknown"
        )
        return {
            "status": "blocked",
            "phase": "requires_reconciliation",
            "error_code": "workspace_worker_outcome_unknown",
        }

    monkeypatch.setattr(service, "_worker", next_worker)
    try:
        for _ in range(50):
            initial = service.get("test-session", op)
            if initial and initial.get("error_code") == "workspace_count_retry_available":
                break
            time.sleep(0.02)
        assert initial and initial["error_code"] == "workspace_count_retry_available"
        _assert_denied(manager, scope)
        assert service.start("test-session", "call", "old-request") == initial
        assert not calls
        second = service.start("test-session", "call", "confirmed-again")["operation_id"]
        assert second != op
        for _ in range(100):
            final = service.get("test-session", second)
            if final and final.get("error_code") == "workspace_count_retry_exhausted":
                break
            time.sleep(0.02)
        assert final and final["error_code"] == "workspace_count_retry_exhausted"
        assert service.start("test-session", "call", "third") == final
        assert calls == [second]
    finally:
        service.close()
        runtime.close()


def test_automatic_count_is_reconciled_on_startup_only_after_owner_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, scope = _setup(tmp_path)
    runtime = _reopen(tmp_path)
    monkeypatch.setattr(runtime, "start_process", _forbid_launch)
    with count_owner(manager.store.directory, scope.key):
        op, _ = _interrupted(manager, scope, dispatch=False, public=False)
        from agent.session_workspaces.count_reconciliation import reconciled_count

        assert reconciled_count(manager, runtime, op) is None
        receipt = manager.store.snapshot(scope.key, scope.binding).receipt
        assert receipt and receipt.status == "running"
    service = OfflineService(manager, runtime)
    try:
        for _ in range(100):
            if not manager.store.count_attempts(op):
                break
            time.sleep(0.02)
        assert not manager.store.count_attempts(op)
        receipt = manager.store.snapshot(scope.key, scope.binding).receipt
        assert receipt and receipt.status == "verified"
    finally:
        service.close()
        runtime.close()


@pytest.mark.parametrize("phase", ["queued", "repairing"])
def test_unadmitted_count_needs_owner_release_and_pre_dispatch_phase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    manager, scope = _setup(tmp_path)
    op, _ = _interrupted(manager, scope, admitted=False)
    index = _Journal(manager.store.directory)
    with index.record() as state:
        state["operations"][op]["phase"] = phase
    runtime = _reopen(tmp_path)
    monkeypatch.setattr(runtime, "start_process", _forbid_launch)
    service = OfflineService(manager, runtime)
    try:
        with index.owner(op):
            live = service.get("test-session", op)
            assert live and live["status"] == "running"
        terminal = service.get("test-session", op)
        assert terminal
        if phase == "queued":
            assert (terminal["phase"], terminal["error_code"]) == (
                "count_not_dispatched",
                "workspace_count_retry_available",
            )
        else:
            assert terminal["phase"] == "requires_reconciliation"
        assert service.start("test-session", "call", "old-request") == terminal
    finally:
        service.close()
        runtime.close()
