"""Cross-instance confirmations and fail-closed command/worker lifecycle facts."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from agent.command_runtime import CommandProcessSnapshot, CommandRuntime
from agent.command_runtime.lifecycle import store as lifecycle
from agent.command_runtime.lifecycle.store import LifecycleRecord, LifecycleStore
from agent.session_workspaces import native
from agent.session_workspaces.coordination import WorkspaceConflict
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceScope
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.session_workspaces.types import AccessFailure, Usage

DENIED = Usage("unknown", 0, 0, AccessFailure("access_denied", "nested", 5, 13))


class Runtime:
    instance_id = "fixture"

    def __init__(self) -> None:
        self.observe: Callable[[CommandProcessSnapshot], None] | None = None

    def prior_command_records(self) -> tuple[LifecycleRecord, ...]:
        return ()

    def ready_sandbox_scope(self) -> nullcontext[None]:
        return nullcontext()

    def command_resource_record(self, process_id: str) -> LifecycleRecord | None:
        return None

    def add_evidence_listener(self, listener: Callable[[CommandProcessSnapshot], None]) -> None:
        self.observe = listener

    def emit(self, process_id: str, phase: str, execution: str, resource: str) -> None:
        assert self.observe is not None
        self.observe(
            CommandProcessSnapshot(
                process_id,
                "s",
                "run",
                "call",
                "buffered",
                phase=phase,
                execution_result=execution,
                resource_state=resource,
            )
        )


class Service(WorkspaceRecoveryService):
    _tracks_owned_jobs = True  # The fixture supplies positive resource-closure evidence.

    @property
    def available(self) -> bool:
        return not self._closed and self.manager.state_available


def _fixture(tmp_path: Path) -> tuple[WorkspaceManager, WorkspaceScope, Runtime, Service]:
    manager = WorkspaceManager(tmp_path / "command-workspaces")
    scope = manager.ensure(manager.plan("session"))
    runtime = Runtime()
    return manager, scope, runtime, Service(manager, cast(CommandRuntime, runtime))


def _settled(service: Service, op_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        current = service.get("session", op_id)
        if current and current["status"] != "running":
            return current
        time.sleep(0.02)
    raise AssertionError("confirmation stuck")


def test_confirmation_is_bound_to_session_and_idempotent_across_instances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, scope, _, first = _fixture(tmp_path)
    second = Service(WorkspaceManager(tmp_path / "command-workspaces"), None)
    entered, release = threading.Event(), threading.Event()
    calls: list[str] = []
    healthy = False

    def inspect(*args: object, **kwargs: object) -> Usage:
        return Usage("exceeded", 2001, 57) if healthy else DENIED

    def worker(
        scope: WorkspaceScope, capability: str, selected: tuple[str, ...], op: str
    ) -> dict[str, Any]:
        nonlocal healthy
        calls.append(op)
        entered.set()
        assert release.wait(3)
        healthy = True
        return {
            "status": "verified",
            "phase": "worker_verified",
            "changed": [{"relative_path": "nested"}],
        }

    monkeypatch.setattr(manager, "inspect", inspect)
    monkeypatch.setattr(first, "_worker", worker)
    try:
        assert not first.note_failure("foreign", "call", scope)
        assert first.note_failure("session", "call", scope)
        with pytest.raises(WorkspaceConflict, match="not_registered"):
            second.start("foreign", "call", "request")
        original = first.start("session", "call", "request")
        assert entered.wait(3)
        op_id = original["operation_id"]
        assert second.get("foreign", op_id) is None
        assert second.start("session", "call", "request")["operation_id"] == op_id
        assert second.start("session", "call", "second-key")["operation_id"] == op_id
        release.set()
        final = _settled(second, op_id)
        assert final["status"] == "verified" and final["usage_status"] == "exceeded"
        assert calls == [op_id] and "changed" not in final
        assert second.start("session", "call", "request") == final
        assert second.start("session", "call", "after-settled") == final
        assert first.get("session", op_id) == final
    finally:
        release.set()
        first.close()
        second.close()


def test_only_proven_resource_release_unlocks_workspace_and_profile(tmp_path: Path) -> None:
    manager, scope, runtime, service = _fixture(tmp_path)
    service.track_process([(scope, ("nested",))], "proc_example", "sandbox")
    assert manager.store.snapshot(scope.key, scope.binding).uses[0].roots == ("nested",)
    for phase, execution, resource in (
        ("preparing", "not_started", "not_created"),
        ("finished", "exited", "unverified"),
        ("finished", "unknown", "not_created"),
    ):
        runtime.emit("proc_example", phase, execution, resource)
        assert manager.store.snapshot(scope.key, scope.binding).uses
    runtime.emit("proc_example", "finished", "exited", "closed")
    assert not manager.store.snapshot(scope.key, scope.binding).uses
    service.track_process([], "proc_global", "host")
    busy = service.repair(scope)
    assert busy["status"] == "blocked" and busy["error_code"] == "workspace_unbounded_host_in_use"
    runtime.emit("proc_global", "finished", "not_started", "not_created")
    assert service.repair(scope)["status"] == "verified"
    service.close()


def test_release_of_proven_unsubmitted_launch_and_incomplete_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, scope, _, service = _fixture(tmp_path)
    service.track_process([scope], "proc_setup", "host")
    service.release_unstarted([scope], "proc_setup")
    assert (
        not manager.store.unbounded_host_uses()
        and not manager.store.snapshot(scope.key, scope.binding).uses
    )
    monkeypatch.setattr(manager, "inspect", lambda *a, **kw: DENIED)

    def unknown_worker(
        bound: WorkspaceScope, capability: str, selected: tuple[str, ...], op: str
    ) -> dict[str, str]:
        manager.store.mark_count_dispatch(
            bound.key, bound.binding, op, "fixture", "uncertain-worker"
        )
        return {
            "status": "blocked",
            "phase": "requires_reconciliation",
            "error_code": "workspace_worker_outcome_unknown",
        }

    monkeypatch.setattr(service, "_worker", unknown_worker)
    assert service.repair(scope)["phase"] == "requires_reconciliation"
    later = WorkspaceManager(tmp_path / "command-workspaces")
    record = later.store.snapshot(scope.key, scope.binding).receipt
    assert record and record.status == "running"
    with pytest.raises(WorkspaceConflict, match="maintenance_in_progress"):
        later.store.begin_maintenance(scope.key, scope.binding, "new", kind="maintenance")
    service.close()


def test_orphaned_ui_action_preserves_uncertainty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, scope, _, service = _fixture(tmp_path)
    monkeypatch.setattr(manager, "inspect", lambda *a, **kw: DENIED)
    assert service.note_failure("session", "call", scope)
    captured = []

    def lose_executor(work: object, op: str, bound: WorkspaceScope, owner: Any) -> None:
        captured.append(op)
        owner.release()  # simulate losing the process that held the owner lock

    monkeypatch.setattr(service._executor, "submit", lose_executor)
    operation = service.start("session", "call", "key")["operation_id"]
    reopened = Service(WorkspaceManager(tmp_path / "command-workspaces"), None)
    state = reopened.get("session", operation)
    assert state and (state["status"], state["phase"]) == ("blocked", "requires_reconciliation")
    assert reopened.start("session", "call", "new")["operation_id"] == operation
    assert captured == [operation]
    reopened.close()
    service.close()


@pytest.mark.parametrize("relation", ["same", "changed", "unknown"])
def test_reopened_lifecycle_discharges_only_tickets_proven_closed_by_original_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relation: str
) -> None:
    journal = tmp_path / "lifecycle"
    monkeypatch.setattr(lifecycle, "capture_boot_observation", lambda: "boot-A")
    store = LifecycleStore("original", journal)
    manager = WorkspaceManager(tmp_path / "command-workspaces")
    scope = manager.ensure(manager.plan("session"))
    for operation, resource, domain, owner in [
        ("proc_closed", "closed", "sandbox", "original"),
        ("proc_host", "closed", "host", "original"),
        ("proc_unstarted", "not_created", "sandbox", "original"),
        ("proc_unknown", "unverified", "sandbox", "original"),
        ("proc_legacy", "closed", "sandbox", None),
        ("proc_other_owner", "closed", "sandbox", "other"),
        ("proc_other_domain", "closed", "host", "original"),
        ("proc_missing", None, "sandbox", "original"),
    ]:
        if domain == "host":
            manager.store.begin_host_use(operation, runtime_instance_id=owner)
        manager.use(scope, operation, domain, ["."], runtime_instance_id=owner)
        if resource is None:
            continue
        store.begin(
            operation,
            scope="sandbox" if operation == "proc_other_domain" else domain,
            uptime_ms=10_000,
        )
        store.change(
            operation,
            phase="finished",
            executor_instance_id=None if resource == "not_created" else "executor",
            dispatch_sealed=True,
            start_disposition=("not_submitted" if resource == "not_created" else "acknowledged"),
            resource_evidence=(
                "not_submitted"
                if resource == "not_created"
                else "closure_unconfirmed"
                if resource == "unverified"
                else "observed_exit_owned_scope_empty"
            ),
            execution_result=(
                "not_started"
                if resource == "not_created"
                else "unknown"
                if resource == "unverified"
                else "exited"
            ),
            resource_state=resource,
            reconciliation_required=resource == "unverified",
        )
    store.close()
    rebooted = relation == "changed"
    monkeypatch.setattr(lifecycle, "capture_boot_observation", lambda: "boot-B")
    monkeypatch.setattr(lifecycle, "compare_boot_observations", lambda a, b: relation)
    monkeypatch.setattr(lifecycle, "uptime_ms", lambda: 20_000 if rebooted else 5)
    runtime = CommandRuntime(
        None,
        codex_home=tmp_path / "home",
        execution_root=tmp_path / "exec",
        lifecycle_dir=journal,
        runtime_instance_id="replacement",
    )
    peer = WorkspaceManager(tmp_path / "command-workspaces")
    service = Service(peer, runtime)
    try:
        unresolved = {"proc_other_owner", "proc_other_domain", "proc_missing", "proc_legacy"}
        if not rebooted:
            unresolved.add("proc_unknown")
        assert {
            u.operation_id for u in peer.store.snapshot(scope.key, scope.binding).uses
        } == unresolved
        assert [u.operation_id for u in peer.store.unbounded_host_uses()] == ["proc_other_domain"]
        uncertain = next(
            r for r in runtime.prior_command_records() if r.operation_id == "proc_unknown"
        )
        assert uncertain.execution_result == "unknown"
        assert uncertain.resource_state == ("closed" if rebooted else "unverified")
        assert uncertain.reconciliation_required is not rebooted
        assert uncertain.boot_observation == "boot-A"
    finally:
        service.close()
        runtime.close()


def test_invalid_journal_does_not_advertise_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, scope, _, service = _fixture(tmp_path)
    monkeypatch.setattr(manager, "inspect", lambda *a, **kw: DENIED)
    state = manager.store.directory / "workspace-recoveries.json"
    state.write_text(json.dumps({"version": 9}), encoding="utf-8")
    assert not service.note_failure("session", "call", scope)
    assert state.read_text(encoding="utf-8") == json.dumps({"version": 9})
    service.close()


def test_contention_does_not_exhaust_the_confirmed_worker_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, scope, _, service = _fixture(tmp_path)
    try:
        assert service.note_failure("session", "call", scope, failure=DENIED.failure)
        manager.store.begin_host_use("other", runtime_instance_id="owner")
        first = service.start("session", "call", "one")
        assert (
            _settled(service, first["operation_id"])["error_code"]
            == "workspace_unbounded_host_in_use"
        )
        same = service.start("session", "call", "still-busy")
        assert same["operation_id"] == first["operation_id"]
        manager.store.finish_host_use("other", resource_state="closed")
        with monkeypatch.context() as busy:

            def denied(*args: Any, **kwargs: Any) -> None:
                raise WorkspaceConflict("workspace_maintenance_in_progress")

            busy.setattr(manager.store, "begin_maintenance", denied)
            second = service.start("session", "call", "two")
            assert (
                _settled(service, second["operation_id"])["error_code"]
                == "workspace_maintenance_in_progress"
            )
        assert service.start("session", "call", "two")["operation_id"] == second["operation_id"]
        third = service.start("session", "call", "three")
        assert _settled(service, third["operation_id"])["status"] == "verified"
        assert not service.unresolved_episodes()
    finally:
        service.close()


def test_sandbox_post_exit_repairs_once_and_preserves_business_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, scope, runtime, service = _fixture(tmp_path)
    service.track_process([scope], "proc_business", "sandbox")
    monkeypatch.setattr(manager, "inspect", lambda *args, **kw: DENIED)
    calls: list[str] = []

    def worker(
        _scope: WorkspaceScope, capability: str, selected: tuple[str, ...], op: str
    ) -> dict[str, Any]:
        calls.append(op)
        assert capability == "count" and not selected
        return {
            "status": "failed",
            "phase": "worker_exited",
            "error_code": "workspace_unknown_owner",
            "worker_execution": "exited",
        }

    monkeypatch.setattr(service, "_worker", worker)
    snap = CommandProcessSnapshot(
        "proc_business",
        "s",
        "run",
        "call",
        "buffered",
        phase="finished",
        execution_result="exited",
        resource_state="unverified",
        exit_code=0,
        stdout_tail=b"executed once",
    )
    assert runtime.observe
    runtime.observe(snap)
    assert not calls and manager.store.snapshot(scope.key, scope.binding).uses
    snap.resource_state = "closed"
    runtime.observe(snap)
    runtime.observe(snap)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not list(
        manager.store.directory.glob("workspace-artifacts-*.json")
    ):
        time.sleep(0.02)
    state = json.loads(
        next(manager.store.directory.glob("workspace-artifacts-*.json")).read_bytes()
    )
    assert state["business_process_id"] == "proc_business"
    assert state["maintenance"]["status"] == "failed"
    assert state["maintenance"]["error_code"] == "workspace_unknown_owner"
    assert len(calls) == 1 and (snap.exit_code, snap.execution_result, snap.stdout_tail) == (
        0,
        "exited",
        b"executed once",
    )
    assert not manager.store.snapshot(scope.key, scope.binding).uses
    service.close()


def test_post_exit_observes_only_closed_jobs_that_may_have_produced_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scope, runtime, service = _fixture(tmp_path)
    scheduled: list[Any] = []
    monkeypatch.setattr(service._executor, "submit", lambda *args: scheduled.append(args))
    for domain, execution, resource, expected in (
        ("host", "exited", "closed", True),
        ("host", "cancelled", "closed", True),
        ("sandbox", "cancelled", "closed", True),
        ("sandbox", "not_started", "not_created", False),
        ("host", "not_started", "closed", False),
        ("sandbox", "unknown", "closed", True),
        ("host", "unknown", "unverified", False),
    ):
        scheduled.clear()
        proc = "proc_" + domain + execution
        service.track_process([scope], proc, domain)
        runtime.emit(proc, "finished", execution, resource)
        runtime.emit(proc, "finished", execution, resource)
        assert scheduled == ([(service._post_exit, scope, proc, "s")] if expected else [])
        if resource == "unverified":
            assert service.manager.store.unbounded_host_uses()
            runtime.emit(proc, "finished", execution, "closed")
            assert scheduled == [(service._post_exit, scope, proc, "s")]
            assert not service.manager.store.unbounded_host_uses()
    service.close()


@pytest.mark.parametrize(
    ("delete_result", "status"),
    [("verified", "verified"), ("failed", "partial"), ("unknown", "blocked")],
)
def test_existing_cleanup_receipt_is_the_only_authority_for_one_bounded_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delete_result: str, status: str
) -> None:
    manager, scope, _, service = _fixture(tmp_path)
    receipt = manager.begin_cleanup(scope, "delete_session")
    checked: list[str] = []
    calls: list[str] = []

    def verify(
        _scope: WorkspaceScope, capability: str, selected: tuple[str, ...]
    ) -> dict[str, Any]:
        assert not selected
        checked.append(capability)
        if capability not in calls:
            raise PermissionError
        return {"status": "verified", "phase": "complete", "usage_status": "exceeded"}

    def worker(
        _scope: WorkspaceScope, capability: str, selected: tuple[str, ...], op: str
    ) -> dict[str, Any]:
        assert not selected
        calls.append(capability)
        if capability == "delete" and delete_result == "unknown":
            return {
                "status": "blocked",
                "phase": "requires_reconciliation",
                "error_code": "workspace_worker_outcome_unknown",
                "worker_execution": "unknown",
            }
        if capability == "delete" and delete_result == "failed":
            return {
                "status": "failed",
                "phase": "worker_exited",
                "error_code": "workspace_unknown_owner",
            }
        return {
            "status": "verified",
            "phase": "worker_verified",
            "changed": [{"relative_path": "."}],
        }

    monkeypatch.setattr(service, "_worker", worker)
    monkeypatch.setattr(service, "_verify", verify)
    try:
        assert service.repair(scope, capability="delete")["status"] == "blocked"
        assert service.grant_for_cleanup(scope, replace(receipt, attempt=2))["status"] == "blocked"
        assert calls == []
        grant = service.grant_for_cleanup(scope, receipt)
        assert grant["status"] == status
        if status == "verified":
            assert grant["usage_status"] == "exceeded"
            assert checked == ["count", "count", "delete", "delete"]
            assert grant["changed_count"] == 2
        else:
            assert checked == ["count", "count", "delete"] and grant["changed_count"] == 1
        if delete_result == "unknown":
            assert grant["phase"] == "requires_reconciliation"
        assert service.grant_for_cleanup(scope, receipt) == grant
        assert manager.store.snapshot(scope.key, scope.binding).receipt == receipt
        with pytest.raises(WorkspaceConflict):
            manager.store.begin_host_use("other")
        assert scope.path.is_dir()
        assert calls == ["count", "delete"]
    finally:
        service.close()


@pytest.mark.skipif(sys.platform != "win32", reason="worker supply is Windows-native")
@pytest.mark.parametrize("inject_member", [False, True])
def test_fixed_worker_waits_for_late_owned_job_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inject_member: bool
) -> None:
    manager, scope, _, unused = _fixture(tmp_path)
    unused.close()
    inputs = scope.path / "inputs"
    inputs.mkdir()
    existing = inputs / "asset"
    existing.write_bytes(b"host-owned")

    def added_descriptor() -> native.Descriptor:
        with (
            native.pin_root(inputs) as outer,
            native.pin_relative(outer, "new", directory=False, access="inspect") as item,
        ):
            return native.read_descriptor(item)

    class ClosingRuntime(Runtime):
        windows_sandbox_ready = True

        def start_process(self, **values: Any) -> None:
            argv = values["argv"]
            assert argv[1:3] == ("-I", "-B") and Path(argv[3]).name == "maintenance_worker.py"
            request = json.loads(Path(argv[4]).read_bytes())
            assert request["capability"] == "count" and request["operation_id"] == "settling"
            assert [v["relative_path"] for v in request["host_exclusions"]] == ["inputs"]
            with pytest.raises(PermissionError):
                existing.write_bytes(b"changed")
            if inject_member:
                (inputs / "new").write_bytes(b"added during maintenance")
                self.added_descriptor = added_descriptor()
                os.link(inputs / "new", tmp_path / "external-link")
            values["stdout_observer"](
                json.dumps(
                    {
                        "schema_version": 1,
                        "operation_id": "settling",
                        "status": "verified",
                        "phase": "complete",
                        "changed": [],
                        "first_error": None,
                        "journal_intents": 0,
                        "changed_count": 0,
                    }
                ).encode()
                + b"\n"
            )
            self.snapshot = CommandProcessSnapshot(
                values["process_id"],
                scope.key,
                "settling",
                "settling",
                "buffered",
                phase="finished",
                status="exited",
                execution_result="exited",
                resource_state="unverified",
                sandbox_type="windowsRestrictedToken",
                exit_code=0,
                stdout_tail=json.dumps(
                    {
                        "schema_version": 1,
                        "operation_id": "settling",
                        "status": "verified",
                        "phase": "complete",
                        "changed": [],
                        "first_error": None,
                    }
                ).encode(),
            )

        def wait(self, *args: Any, **kw: Any) -> CommandProcessSnapshot:
            def close_job() -> None:
                self.snapshot = replace(self.snapshot, resource_state="closed")
                assert self.observe
                self.observe(self.snapshot)

            initial = self.snapshot
            self.timer = threading.Timer(0.05, close_job)
            self.timer.start()
            return initial

        def snapshots(self, **kw: Any) -> tuple[CommandProcessSnapshot, ...]:
            return (self.snapshot,)

    runtime = ClosingRuntime()
    service = Service(manager, cast(CommandRuntime, runtime))
    actor = native.current_identity()
    inspect = manager.inspect
    monkeypatch.setattr(
        manager,
        "inspect",
        lambda target: inspect(target) if hasattr(runtime, "snapshot") else DENIED,
    )
    monkeypatch.setattr(native, "current_identity", lambda: replace(actor, elevated=False))
    try:
        result = service.repair(scope, operation_id="settling")
        if inject_member:
            assert (
                result["status"] == "partial"
                and result["error_code"] == "workspace_host_branch_changed"
            )
            assert inspect(scope).status == "unknown"
            (tmp_path / "external-link").unlink()
            assert added_descriptor() == runtime.added_descriptor
        else:
            assert result["status"] == "verified"
        assert result["worker_execution"] == "exited"
        assert runtime.snapshot.resource_state == "closed" and not service._uncertain
        existing.write_bytes(b"released")
    finally:
        service.close()
