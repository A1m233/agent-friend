"""Read-only host verification of a count attempt whose original owner is gone."""

from __future__ import annotations

from contextlib import ExitStack
from typing import TYPE_CHECKING

import portalocker

from .coordination import CountAttempt, WorkspaceConflict, workspace_owner
from .manager import WorkspaceManager, WorkspaceScope, WorkspaceUnavailable
from .types import AccessFailure, Usage

if TYPE_CHECKING:
    from pathlib import Path

    from ..command_runtime import CommandRuntime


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
            attempt = current[0]
            if attempt.projection is not None:
                return attempt.projection
            if not _released(runtime, attempt):
                return None
            scope = WorkspaceScope(
                attempt.session_key, manager.workspaces_root / attempt.session_key, attempt.binding
            )
            with ExitStack() as pins:
                try:
                    pins.enter_context(manager._pinned(scope))
                except (OSError, WorkspaceConflict, WorkspaceUnavailable):
                    # A missing/replaced/inaccessible root must not inherit a
                    # verified result or authorize a retry against the new object.
                    usage = Usage("unknown", 0, 0, AccessFailure("changed", "."))
                else:
                    usage = manager.inspect(scope)
                result = {"phase": "count_reconciled", "usage_status": usage.status}
                error = None
                if usage.status == "unknown":
                    error = (
                        "workspace_count_reconciled_access_denied"
                        if usage.failure and usage.failure.kind == "access_denied"
                        else "workspace_count_verification_failed"
                    )
                    result.update(status="failed", error_code=error)
                else:
                    result.update(status="verified")
                store.finish_maintenance(
                    scope.key,
                    scope.binding,
                    operation,
                    attempt=attempt.attempt,
                    status="failed" if error else "verified",
                    error=error,
                    count_projection=result,
                    resources_settled=True,
                )
                return result
    except (portalocker.LockException, WorkspaceConflict):
        return None


def _released(runtime: CommandRuntime, attempt: CountAttempt) -> bool:
    if attempt.worker_restarted:
        return True
    if attempt.worker_id is None:
        # The owner lock covers the whole count. A worker cannot be submitted
        # without first committing its process ID to this exact attempt.
        return True
    return worker_released(
        runtime, attempt.session_key, attempt.operation_id, attempt.runtime_id, attempt.worker_id
    )


def worker_released(
    runtime: CommandRuntime, session_key: str, op: str, runtime_id: str, worker_id: str
) -> bool:
    record = runtime.command_resource_record(worker_id)
    return bool(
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
    )
