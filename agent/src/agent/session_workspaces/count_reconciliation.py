"""Retire interrupted legacy counts from ownership and lifecycle evidence only."""

from __future__ import annotations

from typing import TYPE_CHECKING

import portalocker

from .coordination import WorkspaceConflict, workspace_owner
from .manager import WorkspaceManager, WorkspaceScope

if TYPE_CHECKING:
    from pathlib import Path

    from ..command_runtime import CommandRuntime
    from ..command_runtime.lifecycle.store import LifecycleRecord


def count_owner(directory: Path, scope_key: str) -> portalocker.Lock:
    return workspace_owner(directory, scope_key)


def reconciled_count(
    manager: WorkspaceManager,
    runtime: CommandRuntime,
    operation: str,
    *,
    public_scope: WorkspaceScope | None = None,
) -> dict[str, str] | None:
    store = manager.store
    attempts = store.count_attempts(operation)
    if not attempts:
        return None
    attempt = attempts[0]
    if attempt.public != (public_scope is not None) or (
        public_scope
        and (attempt.session_key != public_scope.key or attempt.binding != public_scope.binding)
    ):
        return None
    if attempt.projection is not None:
        return attempt.projection
    try:
        with count_owner(store.directory, attempt.session_key):
            # The original owner may have settled between lookup and acquisition.
            current = store.count_attempts(operation)
            if not current:
                return None
            if (
                current[0].session_key != attempt.session_key
                or current[0].binding != attempt.binding
                or current[0].attempt != attempt.attempt
                or current[0].public != attempt.public
            ):
                return None
            attempt = current[0]
            if attempt.projection is not None:
                return attempt.projection
            # The owner commits the worker ID before submission. An ID alone
            # never proves launch, and a reboot proves closure only.
            may_have_run = attempt.worker_id is not None
            if attempt.worker_id is not None:
                record = _settled_worker(
                    runtime, attempt.session_key, operation, attempt.runtime_id, attempt.worker_id
                )
                if record is None and not attempt.worker_restarted:
                    return None
                may_have_run = record is None or record.execution_result != "not_started"
            # Closure tells us nothing about an ACL change or access from the host.
            # Preserve any previously published SQL result above. For interrupted
            # attempts, record only what can be proven without touching user files.
            error = (
                "workspace_recovery_outcome_unknown"
                if may_have_run
                else "workspace_count_not_dispatched"
            )
            result = {
                "status": "partial" if may_have_run else "failed",
                "phase": "count_reconciled" if may_have_run else "count_not_dispatched",
                "error_code": error,
            }
            store.finish_maintenance(
                attempt.session_key,
                attempt.binding,
                operation,
                attempt=attempt.attempt,
                status="partial" if may_have_run else "failed",
                error=error,
                count_projection=result,
                resources_settled=True,
            )
            return result
    except (portalocker.LockException, WorkspaceConflict):
        return None


def worker_released(
    runtime: CommandRuntime, session_key: str, op: str, runtime_id: str, worker_id: str
) -> bool:
    return _settled_worker(runtime, session_key, op, runtime_id, worker_id) is not None


def _settled_worker(
    runtime: CommandRuntime, session_key: str, op: str, runtime_id: str, worker_id: str
) -> LifecycleRecord | None:
    record = runtime.command_resource_record(worker_id)
    if (
        record
        and record.runtime_instance_id == runtime_id
        and record.operation_id == worker_id
        and record.kind == "command"
        and record.scope == "sandbox"
        and record.session_id == session_key
        and record.run_id == record.tool_call_id == op
        and record.phase == "finished"
        and not record.reconciliation_required
        and (
            record.resource_state == "closed"
            or (record.resource_state == "not_created" and record.execution_result == "not_started")
        )
    ):
        return record
    return None
