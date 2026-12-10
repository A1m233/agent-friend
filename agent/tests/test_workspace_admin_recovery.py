"""Administrator confirmation never launches a process from Bridge or infers a business result."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from agent.command_runtime import CommandRuntime
from agent.session_workspaces import admin_journal, admin_recovery, admin_resources, usage
from agent.session_workspaces.coordination import WorkspaceConflict
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceScope, WorkspaceUnavailable
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.session_workspaces.types import AccessFailure, Usage

SESSION = "admin-test"
DENIED = Usage("unknown", 0, 0, AccessFailure("access_denied", "private"))


def _failed_count(
    runtime: CommandRuntime, manager: WorkspaceManager, scope: WorkspaceScope, operation: str
) -> dict[str, str]:
    worker = "proc_" + uuid4().hex
    manager.store.mark_count_dispatch(
        scope.key, scope.binding, operation, runtime.instance_id, worker
    )
    runtime._lifecycle.begin(worker, session_id=scope.key, run_id=operation, tool_call_id=operation)
    runtime._lifecycle.change(
        worker, phase="finished", resource_state="closed", execution_result="exited"
    )
    return {"status": "failed", "phase": "worker_exited", "error_code": "workspace_unknown_owner"}


@pytest.fixture
def operation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    if sys.platform != "win32":
        pytest.skip("request and result files use Windows handle pins")
    monkeypatch.setattr(admin_recovery, "_packaged_root", lambda: tmp_path)
    monkeypatch.setattr(WorkspaceRecoveryService, "available", property(lambda _: True))
    manager = WorkspaceManager(tmp_path / "command-workspaces")
    scope = manager.ensure(manager.plan(SESSION))
    original = manager.inspect
    monkeypatch.setattr(manager, "inspect", lambda *a, **k: DENIED)
    runtime = CommandRuntime(
        None,
        codex_home=tmp_path / "home",
        execution_root=tmp_path / "exec",
        lifecycle_dir=tmp_path / "lifecycle",
    )
    service = WorkspaceRecoveryService(manager, runtime)
    monkeypatch.setattr(service._admin, "ensure_monitor", lambda: None)
    calls = []

    def failed(_scope: Any, capability: str, selected: Any, op: str) -> dict[str, str]:
        assert capability == "count" and not selected
        calls.append(op)
        return _failed_count(runtime, manager, scope, op)

    monkeypatch.setattr(service, "_worker", failed)
    try:
        assert service.note_failure(SESSION, "local-call", scope)
        oid = service.start(SESSION, "local-call", "original")["operation_id"]
        service._executor.shutdown(wait=True)
        result = service.get(SESSION, oid)
        assert result and result["admin_recovery_available"] and calls == [oid]
        yield service, manager, scope, oid, original
        assert calls == [oid]
    finally:
        service.close()
        runtime.close()


@pytest.mark.parametrize("read_path", ["settled", "owner_released", "owner_busy", "reconciled"])
@pytest.mark.parametrize("supported", [True, False])
def test_terminal_count_details_survive_a_concurrent_worker_exit(
    operation: Any, monkeypatch: pytest.MonkeyPatch, read_path: str, supported: bool
) -> None:
    service, _, _, oid, _ = operation
    if not supported:
        monkeypatch.setattr(admin_recovery, "_packaged_root", lambda: None)
    stable = service.get(SESSION, oid)
    assert stable is not None and stable.get("admin_recovery_available", False) is supported

    index = service._index()
    saved_record = index.record
    # The worker has published its final SQL receipt. Return the previous index revision
    # only for the reads that would precede publication of its terminal index record.
    remaining = {"settled": 0, "owner_released": 1, "owner_busy": 1, "reconciled": 2}[read_path]

    @contextmanager
    def record() -> Iterator[dict[str, Any]]:
        nonlocal remaining
        with saved_record() as state:
            if remaining:
                remaining -= 1
                running = {
                    **state["operations"][oid],
                    "status": "running",
                    "phase": "repairing",
                    "version": stable["version"] - 1,
                }
                running.pop("error_code", None)
                yield {**state, "operations": {**state["operations"], oid: running}}
            else:
                yield state

    monkeypatch.setattr(index, "record", record)
    if read_path == "reconciled":
        monkeypatch.setattr(
            "agent.session_workspaces.recovery.reconciled_count",
            lambda *_args, **_kwargs: {
                key: stable[key] for key in ("status", "phase", "error_code")
            },
        )
    with index.owner(oid) if read_path == "owner_busy" else nullcontext():
        assert service.get(SESSION, oid) == stable
    assert remaining == 0


def _prepare(operation: Any) -> tuple[dict[str, Any], Path, dict[str, Any]]:
    service, manager, scope, oid, _ = operation
    key = str(uuid4())
    snap = service.prepare_admin(SESSION, oid, key)
    rid = snap["admin_request_id"]
    assert snap["status"] == "running" and snap["phase"] == "admin_prepared"
    ticket = json.loads((manager.state_directory / "admin-requests" / f"{rid}.json").read_bytes())
    assert ticket == {
        "schema_version": 1,
        "request_id": rid,
        "operation_id": oid,
        "attempt": 2,
        "session_id": SESSION,
        "session_key": scope.key,
        "root_binding": asdict(scope.binding),
        "capability": "count",
        "selected": [],
        "expires_at_ms": ticket["expires_at_ms"],
    }
    assert 0 < ticket["expires_at_ms"] - time.time_ns() // 1_000_000 <= 90_000
    assert service.prepare_admin(SESSION, oid, key) == snap
    with pytest.raises(WorkspaceConflict, match="workspace_admin_already_requested"):
        service.prepare_admin(SESSION, oid, str(uuid4()))
    assert service.get(SESSION, oid) == snap
    with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
        manager.store.begin_host_use("other")
    return snap, manager.state_directory / "admin-results" / f"{rid}.jsonl", ticket


def _events(ticket: dict[str, Any], status: str = "applied") -> list[dict[str, Any]]:
    base = {k: ticket[k] for k in ("request_id", "operation_id", "attempt", "schema_version")}
    rows = [
        {**base, "kind": "host_started", "host_pid": 31, "host_creation": 301, "uptime_ms": 50},
        {**base, "kind": "broker_started", "broker_pid": 32, "broker_creation": 302},
    ]
    phases = ["broker_ready", "awaiting_elevation", "planning", "awaiting_confirmation", "finished"]
    for i, phase in enumerate(phases, 1):
        row = {
            **base,
            "sequence": i,
            "phase": phase,
            "status": status if phase == "finished" else "running",
            "changed_count": 0,
            "first_error": None,
        }
        if phase in {"planning", "finished"}:
            row.update(worker_pid=33, worker_creation=303)
        if phase == "awaiting_confirmation":
            row.update(plan_count=0, plan_sha256="0" * 64)
        if phase == "finished":
            row["worker_state"] = "closed"
        rows.append(row)
    rows.append(
        {
            **base,
            "kind": "host_finished",
            "status": status,
            "broker_pid": 32,
            "broker_creation": 302,
            "broker_closed": True,
            "worker_pid": 33,
            "worker_creation": 303,
            "worker_state": "closed",
            "error_code": None,
        }
    )
    return rows


def _lines(rows: list[dict[str, Any]]) -> bytes:
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def _admin_files(manager: WorkspaceManager, rid: str) -> tuple[Path, dict[str, Any]]:
    ticket = json.loads((manager.state_directory / "admin-requests" / f"{rid}.json").read_bytes())
    return manager.state_directory / "admin-results" / f"{rid}.jsonl", ticket


def test_explicit_recovery_after_two_settled_cancellations(
    operation: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, manager, scope, oid, original_inspect = operation
    monkeypatch.setattr(admin_resources, "exited", lambda _: False)
    monkeypatch.setattr(admin_recovery.AdminCountRecovery, "ensure_monitor", lambda _: None)
    confirmed = [(oid, "original")]
    for step in range(2):
        resumed = WorkspaceRecoveryService(manager, service.runtime)
        monkeypatch.setattr(
            resumed,
            "_worker",
            lambda root, cap, selected, op: _failed_count(service.runtime, manager, root, op),
        )
        try:
            previous, previous_key = confirmed[-1]
            issued = resumed.prepare_admin(SESSION, previous, str(uuid4()))
            rid = issued["admin_request_id"]
            journal, ticket = _admin_files(manager, rid)
            journal.write_bytes(_lines(_events(ticket, "cancelled")))
            cancelled = resumed.get(SESSION, previous)
            assert cancelled and cancelled["status"] == "cancelled"
            assert not manager.store.pending_admin_counts()
            assert resumed.start(SESSION, "local-call", previous_key) == cancelled
            assert resumed.inspect_existing(SESSION)["reason"] == "access_denied"
            assert resumed.note_failure(SESSION, f"fresh-call-{step}", scope)
            catalog = resumed.maintenance_failures({SESSION: None})
            assert all(row["operation"]["operation_id"] == previous for row in catalog)
            assert len({row["episode_id"] for row in catalog}) == 1
            key = str(uuid4())
            replacement = (
                resumed.start(SESSION, "local-call", key)
                if step == 0
                else resumed.start_registered(SESSION, catalog[0]["fault_id"], key)
            )["operation_id"]
            assert replacement not in {item[0] for item in confirmed}
            resumed._executor.shutdown(wait=True)
            successor = resumed.get(SESSION, replacement)
            assert successor is not None and successor["admin_recovery_available"]
            assert resumed.get(SESSION, previous) == cancelled
            confirmed.append((replacement, key))
        finally:
            resumed.close()
    latest = confirmed[-1][0]
    accepted = service.prepare_admin(SESSION, latest, str(uuid4()))
    rid = accepted["admin_request_id"]
    journal, ticket = _admin_files(manager, rid)
    monkeypatch.setattr(manager, "inspect", original_inspect)
    journal.write_bytes(_lines(_events(ticket)))
    assert service.get(SESSION, latest)["status"] == "verified"
    assert manager.preflight(scope).status == "compliant"
    assert len(list((manager.state_directory / "admin-requests").glob("*.json"))) == 3


def test_concurrent_confirmations_after_cancellation_share_one_successor(
    operation: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, manager, scope, oid, _ = operation
    _, journal, ticket = _prepare(operation)
    monkeypatch.setattr(admin_resources, "exited", lambda _: False)
    journal.write_bytes(_lines(_events(ticket, "cancelled")))
    assert service.get(SESSION, oid)["status"] == "cancelled"
    resumed = WorkspaceRecoveryService(manager, service.runtime)
    calls: list[str] = []
    gate = threading.Barrier(2)
    check = resumed._check_admin_retry

    def checked(op: dict[str, Any]) -> str:
        result = check(op)
        gate.wait(timeout=10)
        return result

    def worker(root: WorkspaceScope, cap: str, selected: Any, op: str) -> dict[str, str]:
        calls.append(op)
        return _failed_count(service.runtime, manager, root, op)

    monkeypatch.setattr(resumed, "_check_admin_retry", checked)
    monkeypatch.setattr(resumed, "_worker", worker)
    try:
        assert resumed.note_failure(SESSION, "peer", scope)
        with ThreadPoolExecutor(max_workers=2) as pool:
            receipts = list(
                pool.map(
                    lambda call: resumed.start(SESSION, call, call + "-key"), ["peer", "local-call"]
                )
            )
        resumed._executor.shutdown(wait=True)
        assert calls == [receipts[0]["operation_id"]] and calls[0] != oid
        assert receipts[1]["operation_id"] == calls[0]
        for call in ("local-call", "peer"):
            assert resumed.start(SESSION, call, call + "-key")["operation_id"] == calls[0]
        assert len(list((manager.state_directory / "admin-requests").glob("*.json"))) == 1
    finally:
        resumed.close()


@pytest.mark.parametrize(
    "scenario", ["unknown-resources", "healthy", "changed", "in-use", "missing-receipt"]
)
def test_reconfirmation_requires_settlement_and_current_access_denial(
    operation: Any, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    service, manager, _, oid, original = operation
    _, journal, ticket = _prepare(operation)
    monkeypatch.setattr(admin_resources, "exited", lambda _: False)
    rows = _events(ticket, "cancelled")
    if scenario == "unknown-resources":
        journal.write_bytes(_lines(rows[:4]))
        monkeypatch.setattr(admin_resources, "exited", lambda identity: identity[0] == 31)
        assert service.get(SESSION, oid)["phase"] == "admin_reconciliation"
    else:
        journal.write_bytes(_lines(rows))
        assert service.get(SESSION, oid)["status"] == "cancelled"
    if scenario == "healthy":
        monkeypatch.setattr(manager, "inspect", original)
    if scenario == "changed":
        monkeypatch.setattr(
            manager, "inspect", lambda _: Usage("unknown", 0, 0, AccessFailure("changed", "."))
        )
    if scenario == "in-use":
        manager.store.begin_host_use("fresh")
    if scenario == "missing-receipt":
        monkeypatch.setattr(manager.store, "admin_count", lambda *args: None)
    if scenario in {"healthy", "changed"}:
        with pytest.raises(WorkspaceConflict, match="workspace_failure_no_longer_active"):
            service.start(SESSION, "local-call", "confirm-again")
    else:
        assert service.start(SESSION, "local-call", "confirm-again")["operation_id"] == oid
    assert len(list((manager.state_directory / "admin-requests").glob("*.json"))) == 1
    assert service.maintenance_failures({SESSION: None})[0]["operation"]["operation_id"] == oid


@pytest.mark.parametrize("kind", ["expired", "interrupted"])
def test_non_cancelled_terminal_admin_retries_remain_bounded(
    operation: Any, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    service, manager, _, oid, _ = operation
    resumed = WorkspaceRecoveryService(manager, service.runtime)
    monkeypatch.setattr(admin_recovery.AdminCountRecovery, "ensure_monitor", lambda _: None)
    monkeypatch.setattr(
        resumed,
        "_worker",
        lambda root, cap, selected, op: _failed_count(service.runtime, manager, root, op),
    )
    try:
        for step in range(2):
            issued = resumed.prepare_admin(SESSION, oid, str(uuid4()))
            journal, ticket = _admin_files(manager, issued["admin_request_id"])
            with monkeypatch.context() as observed:
                if kind == "expired":
                    observed.setattr(
                        time,
                        "time_ns",
                        lambda expiry=ticket["expires_at_ms"]: (expiry + 1) * 1_000_000,
                    )
                else:
                    journal.write_bytes(_lines(_events(ticket)[:4]))
                    observed.setattr(admin_journal, "uptime_ms", lambda: 1)
                receipt = resumed.get(SESSION, oid)
            assert receipt and receipt["phase"] == "admin_complete"
            assert receipt["status"] == ("failed" if kind == "expired" else "partial")
            if step == 0:
                new = resumed.start(SESSION, "local-call", str(uuid4()))["operation_id"]
                assert new != oid
                resumed._executor.shutdown(wait=True)
                successor = resumed.get(SESSION, new)
                assert successor is not None and successor["admin_recovery_available"]
                oid = new
            else:
                with pytest.raises(WorkspaceConflict, match="workspace_count_retry_exhausted"):
                    resumed.start(SESSION, "local-call", str(uuid4()))
    finally:
        resumed.close()


def test_get_projects_only_complete_native_phases_during_recovery(
    operation: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, manager, scope, oid, _ = operation
    snap, result, ticket = _prepare(operation)
    monkeypatch.setattr(admin_resources, "exited", lambda _: False)
    rows = _events(ticket)[:6]
    rows[-1]["plan_count"] = 1
    change = {
        **rows[2],
        "phase": "before_change",
        "sequence": 5,
        "target": {"relative_path": ".", "binding": asdict(scope.binding)},
    }
    rows.extend([change, {**change, "phase": "changed", "sequence": 6, "changed_count": 1}])
    phases = [
        "admin_running",
        "admin_running",
        "admin_running",
        "admin_awaiting_elevation",
        "admin_running",
        "admin_awaiting_confirmation",
        "admin_applying",
        "admin_applying",
    ]
    for event, expected in zip(rows, phases, strict=True):
        encoded = _lines([event])
        if event.get("phase") == "awaiting_confirmation":
            with result.open("ab") as stream:
                stream.write(encoded[:-1])
            assert service.get(SESSION, oid) == snap
            encoded = b"\n"
        with result.open("ab") as stream:
            stream.write(encoded)
        current = service.get(SESSION, oid)
        assert current and current["status"] == "running" and current["phase"] == expected
        assert current["admin_request_id"] == ticket["request_id"]
        assert current["version"] == snap["version"] + (expected != snap["phase"])
        assert service.get(SESSION, oid) == current
        snap = current
    assert manager.store.pending_admin_counts() == ((scope.key, oid),)
    request = manager.state_directory / "admin-requests" / f"{ticket['request_id']}.json"
    request.rename(request.with_suffix(".missing"))
    published = manager.store.admin_count(scope.key, oid)
    assert service.prepare_admin(SESSION, oid, published["request_key"]) == snap
    assert not request.exists()
    with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
        manager.store.begin_host_use("unrelated")


@pytest.mark.parametrize("lost", ["journal", "coordinator", "broker"])
def test_restarted_bridge_cannot_treat_lost_confirmation_as_live_or_never_started(
    operation: Any, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    service, manager, _, oid, _ = operation
    _, result, ticket = _prepare(operation)
    monkeypatch.setattr(admin_resources, "exited", lambda _: False)
    result.write_bytes(_lines(_events(ticket)[:6]))
    waiting = service.get(SESSION, oid)
    assert waiting and waiting["phase"] == "admin_awaiting_confirmation"
    if lost == "journal":
        result.rename(result.with_suffix(".missing"))
        monkeypatch.setattr(time, "time_ns", lambda: (ticket["expires_at_ms"] + 1) * 1_000_000)
    else:
        pid = 31 if lost == "coordinator" else 32
        monkeypatch.setattr(admin_resources, "exited", lambda identity: identity[0] == pid)
    monkeypatch.setattr(admin_recovery.AdminCountRecovery, "ensure_monitor", lambda _: None)
    restarted = WorkspaceRecoveryService(manager, service.runtime)
    try:
        blocked = restarted.get(SESSION, oid)
        assert blocked and blocked["phase"] == "admin_reconciliation"
        assert (
            blocked["status"] == "blocked"
            and blocked["error_code"] == "workspace_admin_outcome_unknown"
        )
        assert blocked["admin_request_id"] == waiting["admin_request_id"]
        assert blocked["version"] == waiting["version"] + 1
        assert restarted.get(SESSION, oid) == blocked
        if lost == "journal":
            assert not result.exists()
        with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
            manager.store.begin_host_use("unrelated")
    finally:
        restarted.close()


def test_two_independent_confirmations_can_publish_only_one_ticket(operation: Any) -> None:
    service, manager, _, oid, _ = operation
    gate = threading.Barrier(2)

    def click(key: str) -> str:
        gate.wait(timeout=5)
        try:
            return str(service.prepare_admin(SESSION, oid, key)["admin_request_id"])
        except WorkspaceConflict as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(click, [str(uuid4()), str(uuid4())]))
    tickets = list((manager.state_directory / "admin-requests").glob("*.json"))
    assert len(tickets) == 1 and responses.count(tickets[0].stem) == 1
    assert set(responses) - {tickets[0].stem} <= {
        "workspace_admin_already_requested",
        "workspace_admin_busy",
    }


def test_untrusted_result_owner_cannot_release_the_host_fence(
    operation: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.session_workspaces import native

    service, manager, _, oid, _ = operation
    _, result, ticket = _prepare(operation)
    result.write_bytes(_lines(_events(ticket)))
    read = native.read_descriptor
    monkeypatch.setattr(native, "read_descriptor", lambda obj: replace(read(obj), owner="S-1-5-7"))
    snap = service.get(SESSION, oid)
    assert snap and snap["phase"] == "admin_reconciliation"
    with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
        manager.store.begin_host_use("other")


@pytest.mark.parametrize("usage_state", ["compliant", "exceeded", "unknown", "changed"])
def test_closed_admin_needs_fresh_complete_measurement(
    operation: Any, monkeypatch: pytest.MonkeyPatch, usage_state: str
) -> None:
    service, manager, scope, oid, original = operation
    snap, result, ticket = _prepare(operation)
    if usage_state != "unknown":
        monkeypatch.setattr(manager, "inspect", original)
    if usage_state == "exceeded":
        with (scope.path / "oversize.bin").open("wb") as stream:
            stream.truncate(usage.MAX_SESSION_WORKSPACE_FILE_BYTES + 1)
    if usage_state == "changed":
        scope.path.rename(scope.path.with_name("prior"))
        scope.path.mkdir()
        (scope.path / "replacement").write_text("new")
    result.write_bytes(_lines(_events(ticket)))
    resumed = WorkspaceRecoveryService(manager, service.runtime)
    try:
        final = resumed.get(SESSION, oid)
        assert final and final["version"] > snap["version"] and final["phase"] == "admin_complete"
        assert final["status"] == (
            "verified" if usage_state in {"compliant", "exceeded"} else "partial"
        )
        assert final["usage_status"] == ("unknown" if usage_state == "changed" else usage_state)
        assert resumed.get(SESSION, oid) == final
        assert resumed.start(SESSION, "local-call", "original") == final
        if usage_state == "changed":
            with pytest.raises(WorkspaceConflict, match="workspace_failure_no_longer_active"):
                resumed.start(SESSION, "local-call", "new-original-key")
        elif usage_state == "unknown":
            monkeypatch.setattr(
                resumed,
                "_worker",
                lambda root, cap, selected, op: _failed_count(service.runtime, manager, root, op),
            )
            successor = resumed.start(SESSION, "local-call", "new-original-key")["operation_id"]
            assert successor != oid
            resumed._executor.shutdown(wait=True)
            assert resumed.get(SESSION, oid) == final
        else:
            assert resumed.start(SESSION, "local-call", "new-original-key") == final
        manager.store.begin_host_use("unrelated")
        assert not manager.store.pending_admin_counts()
    finally:
        resumed.close()


@pytest.mark.parametrize(
    "evidence", ["alive", "ended", "unknown_worker", "reboot", "foreign", "cancelled"]
)
def test_admin_interrupt_cannot_become_success_by_replay(
    operation: Any, monkeypatch: pytest.MonkeyPatch, evidence: str
) -> None:
    service, manager, scope, oid, original = operation
    _, result, ticket = _prepare(operation)
    monkeypatch.setattr(manager, "inspect", original)
    rows = _events(ticket, "cancelled" if evidence == "cancelled" else "applied")
    if evidence == "foreign":
        rows[3]["attempt"] += 1
    elif evidence != "cancelled":
        rows = rows[:4] if evidence in {"unknown_worker", "reboot"} else rows[:5]
    result.write_bytes(_lines(rows))
    monkeypatch.setattr(admin_journal, "uptime_ms", lambda: 1 if evidence == "reboot" else 100)
    monkeypatch.setattr(
        admin_resources, "exited", lambda identity: evidence != "alive" or identity != (33, 303)
    )
    final = service.get(SESSION, oid)
    assert final
    if evidence in {"reboot", "ended", "cancelled"}:
        assert final["status"] == ("cancelled" if evidence == "cancelled" else "partial")
        if evidence != "cancelled":
            assert (
                final["usage_status"] == "compliant"
                and final["error_code"] == "workspace_admin_outcome_unknown"
            )
        manager.store.begin_host_use("fresh")
        assert manager.preflight(scope).status == "compliant"
        scan = os.scandir

        def deny_root(path: Path) -> Any:
            if path == scope.path:
                raise PermissionError(13, "fixture cannot enumerate the workspace")
            return scan(path)

        with monkeypatch.context() as denied:
            denied.setattr(os, "scandir", deny_root)
            with pytest.raises(WorkspaceUnavailable) as caught:
                manager.preflight(scope)
            assert caught.value.scope == scope
            failure = caught.value.usage.failure
            assert failure and failure.kind == "access_denied" and failure.relative_path == "."
        assert manager.preflight(scope).status == "compliant"
    else:
        assert final["status"] in {"running", "blocked"}
        with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
            manager.store.begin_host_use("fresh")
    assert service.get(SESSION, oid) == final


def test_expiry_exclusively_records_no_dispatch(
    operation: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, manager, _, oid, _ = operation
    _, result, ticket = _prepare(operation)
    monkeypatch.setattr(time, "time_ns", lambda: (ticket["expires_at_ms"] + 1) * 1_000_000)
    final = service.get(SESSION, oid)
    assert (
        final
        and final["status"] == "failed"
        and final["error_code"] == "workspace_admin_ticket_expired"
    )
    with pytest.raises(FileExistsError), result.open("xb"):
        pass
    manager.store.begin_host_use("other")


def test_restarted_bridge_observes_settled_resources_without_a_card_get(operation: Any) -> None:
    service, manager, _, oid, _ = operation
    _, result, ticket = _prepare(operation)
    result.write_bytes(_lines(_events(ticket, "cancelled")))
    resumed = WorkspaceRecoveryService(manager, service.runtime)
    try:
        deadline = time.monotonic() + 5
        while manager.store.pending_admin_counts() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not manager.store.pending_admin_counts()
        manager.store.begin_host_use("unrelated")
        observed = resumed.get(SESSION, oid)
        assert observed and observed["status"] == "cancelled"
    finally:
        resumed.close()


def test_worker_rejected_descriptor_after_before_change_is_failed_and_settled(
    operation: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, manager, scope, oid, original = operation
    _, result, ticket = _prepare(operation)
    rows = _events(ticket, "failed")
    rows[5]["plan_count"] = 1
    prepared = {
        **rows[2],
        "sequence": 5,
        "phase": "before_change",
        "target": {"relative_path": ".", "binding": asdict(scope.binding)},
    }
    rows.insert(6, prepared)
    rows[7].update(sequence=6, first_error={"code": "workspace_object_changed"})
    rows[8]["error_code"] = "workspace_object_changed"
    monkeypatch.setattr(admin_resources, "exited", lambda _identity: False)
    result.write_bytes(_lines(rows[:7]))
    assert service.get(SESSION, oid)["status"] == "running"
    with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
        manager.store.begin_host_use("fresh")
    with result.open("ab") as output:
        output.write(_lines(rows[7:]))
    monkeypatch.setattr(manager, "inspect", original)
    snap = service.get(SESSION, oid)
    assert (
        snap
        and snap["status"] == "failed"
        and snap["usage_status"] == "compliant"
        and snap["error_code"] == "workspace_object_changed"
    )
    manager.store.begin_host_use("fresh")


def test_ineligible_or_cross_session_cannot_prepare(
    operation: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, manager, _, oid, original = operation
    assert service.get("other", oid) is None
    with pytest.raises(WorkspaceConflict, match="workspace_admin_operation_missing"):
        service.prepare_admin("other", oid, str(uuid4()))
    monkeypatch.setattr(manager, "inspect", original)
    assert not (service.get(SESSION, oid) or {}).get("admin_recovery_available")
    with pytest.raises(WorkspaceConflict, match="workspace_admin_ineligible"):
        service.prepare_admin(SESSION, oid, str(uuid4()))
    monkeypatch.setattr(admin_recovery, "_packaged_root", lambda: None)
    with pytest.raises(WorkspaceConflict, match="workspace_admin_unavailable"):
        service.prepare_admin(SESSION, oid, str(uuid4()))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process handle evidence")
def test_native_process_observation_never_confuses_live_and_exited_generations() -> None:
    with subprocess.Popen(
        [sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read(1)"], stdin=subprocess.PIPE
    ) as proc:
        creation = admin_resources._created(int(cast(Any, proc)._handle))
        assert creation
        assert not admin_resources.exited((proc.pid, creation))
        assert admin_resources.exited((proc.pid, creation + 1))
        proc.communicate(b"x", timeout=10)
        assert proc.returncode == 0 and admin_resources.exited((proc.pid, creation))
