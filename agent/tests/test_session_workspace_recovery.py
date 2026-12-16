"""Command and authorized cleanup-worker lifecycle facts."""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

import pytest
from agent.command_runtime import CommandProcessSnapshot, CommandRuntime
from agent.command_runtime.lifecycle import store as lifecycle
from agent.command_runtime.lifecycle.store import LifecycleRecord, LifecycleStore
from agent.session_workspaces import native
from agent.session_workspaces.coordination import WorkspaceConflict, workspace_owner
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceScope
from agent.session_workspaces.recovery import WorkspaceRecoveryService, _key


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
    with pytest.raises(WorkspaceConflict, match="workspace_unbounded_host_in_use"):
        manager.begin_cleanup(scope, "exclusive")
    runtime.emit("proc_global", "finished", "not_started", "not_created")
    assert manager.begin_cleanup(scope, "exclusive").status == "running"
    service.close()


def test_release_of_proven_unsubmitted_launch(tmp_path: Path) -> None:
    manager, scope, _, service = _fixture(tmp_path)
    service.track_process([scope], "proc_setup", "host")
    service.release_unstarted([scope], "proc_setup")
    assert (
        not manager.store.unbounded_host_uses()
        and not manager.store.snapshot(scope.key, scope.binding).uses
    )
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


def test_invalid_legacy_journal_is_not_rewritten_by_a_query(tmp_path: Path) -> None:
    manager, _, _, service = _fixture(tmp_path)
    state = manager.store.directory / "workspace-recoveries.json"
    state.write_text(json.dumps({"version": 9}), encoding="utf-8")
    try:
        with pytest.raises(WorkspaceConflict, match="workspace_recovery_state_invalid"):
            service.get("session", "old")
        assert state.read_text(encoding="utf-8") == json.dumps({"version": 9})
    finally:
        service.close()


@pytest.mark.parametrize(
    ("domain", "execution", "resource"),
    [
        ("host", "exited", "closed"),
        ("host", "cancelled", "closed"),
        ("sandbox", "cancelled", "closed"),
        ("sandbox", "not_started", "not_created"),
        ("host", "not_started", "closed"),
        ("sandbox", "unknown", "closed"),
        ("host", "unknown", "unverified"),
    ],
)
def test_closed_jobs_release_only_their_resources_without_artifact_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, domain: str, execution: str, resource: str
) -> None:
    manager, scope, runtime, service = _fixture(tmp_path)
    scheduled: list[Any] = []
    monkeypatch.setattr(service._executor, "submit", lambda *args: scheduled.append(args))
    try:
        proc = "proc_" + domain + execution
        service.track_process([scope], proc, domain)
        snap = CommandProcessSnapshot(
            proc,
            "s",
            "run",
            "call",
            "buffered",
            phase="finished",
            execution_result=execution,
            resource_state=resource,
            stdout_tail=b"executed once",
        )
        assert runtime.observe
        runtime.observe(snap)
        runtime.observe(snap)
        if resource == "unverified":
            assert manager.store.unbounded_host_uses()
            assert manager.store.snapshot(scope.key, scope.binding).uses
            runtime.emit(proc, "finished", execution, "closed")
        assert not manager.store.unbounded_host_uses()
        assert not manager.store.snapshot(scope.key, scope.binding).uses
        assert (snap.execution_result, snap.stdout_tail) == (execution, b"executed once")
        assert not scheduled
    finally:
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
        return {"status": "verified", "phase": "complete"}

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
        for capability in ("count", "delete"):
            assert service.repair(scope, capability=capability)["status"] == "blocked"
        assert service.grant_for_cleanup(scope, replace(receipt, attempt=2))["status"] == "blocked"
        assert calls == []
        grant = service.grant_for_cleanup(scope, receipt)
        assert grant["status"] == status
        if status == "verified":
            assert "usage_status" not in grant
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


def test_cleanup_grant_does_not_parse_retired_faults_or_escalate_sharing_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, scope, _, service = _fixture(tmp_path)
    legacy = manager.store.directory / "workspace-recoveries.json"
    legacy.write_bytes(b"broken legacy data")
    receipt = manager.begin_cleanup(scope, "delete_session")
    seen = []

    def sharing_violation(*_args: Any) -> None:
        seen.append("verify")
        error = PermissionError("sharing violation")
        error.winerror = 32
        raise error

    monkeypatch.setattr(service, "_verify", sharing_violation)
    monkeypatch.setattr(service, "_worker", lambda *_args: pytest.fail("unexpected ACL recovery"))
    try:
        result = service.grant_for_cleanup(scope, receipt)
        assert result["status"] == "failed" and seen == ["verify"]
        assert legacy.read_bytes() == b"broken legacy data"
    finally:
        service.close()


@pytest.mark.skipif(sys.platform != "win32", reason="uses Windows relative file handles")
def test_cleanup_probes_file_attributes_before_delete_without_reading_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, scope, _, service = _fixture(tmp_path)
    target = scope.path / "asset"
    target.write_bytes(b"preserve")
    receipt = manager.begin_cleanup(scope, "delete_session")
    grants: list[str] = []
    accesses: list[int] = []
    open_child = native._open_child

    def observe(
        parent: native.PinnedObject, name: str, rights: int, share: int, *, synchronous: bool
    ) -> int:
        if name == target.name and parent.binding == scope.binding:
            accesses.append(rights)
            if "count" not in grants:
                raise PermissionError
        return open_child(parent, name, rights, share, synchronous=synchronous)

    def worker(
        _scope: WorkspaceScope, capability: str, selected: tuple[str, ...], op: str
    ) -> dict[str, Any]:
        assert capability == "count" and not selected
        grants.append(capability)
        return {"status": "verified", "phase": "worker_verified"}

    monkeypatch.setattr(native, "_open_child", observe)
    monkeypatch.setattr(service, "_worker", worker)
    try:
        result = service.grant_for_cleanup(scope, receipt)
        assert result["status"] == "verified" and "usage_status" not in result
        assert grants == ["count"]
        assert accesses == [native._ATTR, native._ATTR, native._ATTR | 0x10000]
        assert target.read_bytes() == b"preserve"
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
        snapshot: CommandProcessSnapshot

        def start_process(self, **values: Any) -> None:
            argv = values["argv"]
            assert argv[1:3] == ("-I", "-B") and Path(argv[3]).name == "maintenance_worker.py"
            request = json.loads(Path(argv[4]).read_bytes())
            assert request["capability"] == "count" and request["operation_id"] == op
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
                        "operation_id": op,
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
                op,
                op,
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
                        "operation_id": op,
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
    receipt = manager.store.begin_maintenance(
        scope.key,
        scope.binding,
        "delete",
        kind="cleanup",
        intent=(
            "cleanup",
            {
                "session_id": "session",
                "binding": asdict(scope.binding),
                "parent": asdict(manager.plan("session").parent_binding),
                "anchor_depth": 1,
                "phase": "grant",
                "workers": {},
            },
        ),
    )
    op = f"clean_{_key(scope.key, receipt.operation_id, str(receipt.attempt))[:32]}_count"

    actor = native.current_identity()
    monkeypatch.setattr(native, "current_identity", lambda: replace(actor, elevated=False))
    try:
        with workspace_owner(manager.store.directory, scope.key):
            result = service._worker(scope, "count", (), op)
        if inject_member:
            assert (
                result["status"] == "partial"
                and result["error_code"] == "workspace_host_branch_changed"
            )
            (tmp_path / "external-link").unlink()
            assert added_descriptor() == runtime.added_descriptor
        else:
            assert result["status"] == "verified"
        assert result["worker_execution"] == "exited"
        assert runtime.snapshot.resource_state == "closed" and not service._uncertain
        existing.write_bytes(b"released")
    finally:
        service.close()
