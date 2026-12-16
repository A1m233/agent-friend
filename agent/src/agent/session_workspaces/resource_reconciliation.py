"""Explicit resource checks, independent of business execution outcomes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import portalocker

from .coordination import WorkspaceConflict, _stored_intent, workspace_owner
from .count_reconciliation import reconciled_count
from .manager import WorkspaceScope

if TYPE_CHECKING:
    from ..command_runtime import CommandRuntime
    from .manager import WorkspaceManager
    from .recovery import WorkspaceRecoveryService


@dataclass(frozen=True)
class ResourceBlocker:
    kind: Literal["host", "writer", "maintenance", "cleanup"]
    session_key: str | None
    operation_id: str
    state: str
    action: Literal["recheck", "restart_system"]


def resource_blockers(manager: WorkspaceManager) -> tuple[ResourceBlocker, ...]:
    """Read only. An empty set does not bypass subsequent atomic admission checks."""
    with manager.store._db(read=True) as db:
        rows = db.execute(
            "SELECT 'host',NULL,operation_id,state,boot_observation FROM unbounded_host_uses "
            "UNION ALL SELECT 'writer',b.session_id,u.operation_id,u.state,u.boot_observation "
            "FROM uses u JOIN bindings b USING(key) "
            "UNION ALL SELECT r.kind,b.session_id,r.operation_id,r.status,"
            "coalesce(c.boot_observation,i.boot_observation) "
            "FROM receipts r JOIN bindings b USING(key) "
            "LEFT JOIN count_attempts c ON c.key=r.key AND c.attempt=r.attempt AND c.operation_id=r.operation_id "
            "LEFT JOIN operation_intents i ON i.session_key=b.session_id AND i.attempt=r.attempt AND i.operation_id=r.operation_id "
            "WHERE r.status='running' OR (r.status IN ('failed','partial') "
            "AND ((r.kind='maintenance' AND NOT r.resources_settled) OR i.session_key IS NOT NULL)) "
            "UNION ALL SELECT 'cleanup',s.session_key,e.operation_id,e.status,NULL "
            "FROM empty_cleanups e LEFT JOIN cleanup_subjects s USING(key) WHERE e.status='running' "
            "ORDER BY 1,2,3"
        )
        return tuple(
            ResourceBlocker(kind, key, op, state, "restart_system" if witness else "recheck")
            for kind, key, op, state, witness in rows
        )


def recheck_resources(service: WorkspaceRecoveryService) -> tuple[ResourceBlocker, ...]:
    """Run existing reconciliation first. A missing record never proves closure."""
    from ..command_runtime.lifecycle import boot
    from ..command_runtime.lifecycle.store import LifecycleUnavailable

    runtime = service.runtime
    manager = service.manager
    if service._closed:
        return resource_blockers(manager)
    # Logical deletion can be interrupted before any worker is dispatched.
    # Its owner/identity check is independent of the command backend and
    # also applies on POSIX. Never infer process closure on this path.
    for attempt in manager.store.pending_intents():
        if attempt.kind in {"cleanup", "absent"} and not attempt.data["workers"]:
            service._reconcile_intents(attempt.session_key)
    # Old administrator workers have a separate native journal. Their outcome
    # can be checked even while the normal command backend is unavailable.
    service._admin.recheck()
    if runtime is None or not service._tracks_owned_jobs:
        return resource_blockers(manager)
    try:
        runtime._lifecycle.require_available()
    except LifecycleUnavailable:
        return resource_blockers(manager)
    if runtime._lifecycle.directory is None:
        return resource_blockers(manager)
    store = manager.store
    store.reconcile_command_uses(runtime.prior_command_records())
    _recheck_counts(service, runtime, tuple(a.operation_id for a in store.count_attempts()))
    service._reconcile_intents()
    # All startup reads have now succeeded against the actual store.
    service._startup_reconciliation_error = None
    outstanding = resource_blockers(manager)
    if not outstanding:
        return ()
    current = boot.capture_boot_observation()
    if current is None:
        return outstanding
    _recheck_writers(manager, runtime, current)
    for case in outstanding:
        if case.kind not in {"maintenance", "cleanup"} or case.session_key is None:
            continue
        try:
            with workspace_owner(store.directory, case.session_key):
                released = _recheck_workers(manager, runtime, case, current)
        except portalocker.LockException:
            # A live owner may still dispatch a worker. Do not seed or use a witness.
            continue
        if released:
            _recheck_counts(service, runtime, (case.operation_id,))
            service._reconcile_intents(case.session_key)
    return resource_blockers(manager)


def _recheck_counts(
    service: WorkspaceRecoveryService, runtime: CommandRuntime, operations: tuple[str, ...]
) -> None:
    service._reconcile_counts(operations)
    manager = service.manager
    # A missing public index cannot authorize a retry or elevation. Its
    # independent SQL receipt can still release the original fence once
    # the public owner, scope owner and dispatched worker have all ended.
    for operation in operations:
        attempts = manager.store.count_attempts(operation)
        if not attempts or not attempts[0].public or attempts[0].projection is not None:
            continue
        attempt = attempts[0]
        try:
            index = service._index()
            with index.owner(operation):
                with index.record() as data:
                    if operation in data["operations"]:
                        continue
                scope = WorkspaceScope(
                    attempt.session_key,
                    manager.workspaces_root / attempt.session_key,
                    attempt.binding,
                )
                reconciled_count(manager, runtime, operation, public_scope=scope)
        except (portalocker.LockException, WorkspaceConflict):
            continue


def _recheck_writers(manager: WorkspaceManager, runtime: CommandRuntime, current: str) -> None:
    from ..command_runtime.lifecycle.boot import compare_boot_observations

    # The journal owner excludes another live runtime. Capture boot evidence
    # before BEGIN IMMEDIATE, then compare and update the same reservation
    # without a release/re-registration window.
    with manager.store._db() as db:
        for table in ("uses", "unbounded_host_uses"):
            rows = db.execute(
                f"SELECT rowid,operation_id,runtime_instance_id,boot_observation FROM {table}"
            ).fetchall()
            for rowid, operation, owner, witness in rows:
                if owner == runtime.instance_id:
                    continue
                record = runtime.command_resource_record(operation)
                if record is not None and record.runtime_instance_id == runtime.instance_id:
                    continue
                if witness is None:
                    db.execute(
                        f"UPDATE {table} SET boot_observation=? WHERE rowid=?", (current, rowid)
                    )
                elif compare_boot_observations(witness, current) == "changed":
                    db.execute(f"DELETE FROM {table} WHERE rowid=?", (rowid,))


def _recheck_workers(
    manager: WorkspaceManager, runtime: CommandRuntime, case: ResourceBlocker, current: str
) -> bool:
    from ..command_runtime.lifecycle.boot import compare_boot_observations

    with manager.store._db() as db:
        row = db.execute(
            "SELECT c.rowid,c.boot_observation,c.runtime_id,c.worker_id FROM count_attempts c "
            "JOIN bindings b USING(key) WHERE b.session_id=? AND c.operation_id=? "
            "AND c.projection IS NULL AND c.worker_id IS NOT NULL",
            (case.session_key, case.operation_id),
        ).fetchone()
        if row is not None:
            table = "count_attempts"
            rowid, witness, owner, worker = row
            workers = [(owner, worker)]
        else:
            row = db.execute(
                "SELECT rowid,boot_observation,data,kind FROM operation_intents "
                "WHERE session_key=? AND operation_id=?",
                (case.session_key, case.operation_id),
            ).fetchone()
            if row is None:
                return False
            table = "operation_intents"
            rowid, witness, raw, kind = row
            workers = list(_stored_intent(raw, kind)["workers"].values())
            if not workers:
                return False
        for owner, worker in workers:
            record = runtime.command_resource_record(worker)
            if owner == runtime.instance_id or (
                record and record.runtime_instance_id == runtime.instance_id
            ):
                return False
        if witness is None:
            db.execute(f"UPDATE {table} SET boot_observation=? WHERE rowid=?", (current, rowid))
        elif compare_boot_observations(witness, current) == "changed":
            db.execute(f"UPDATE {table} SET workers_restarted=1 WHERE rowid=?", (rowid,))
            return True
        return False
