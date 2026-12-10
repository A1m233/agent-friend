"""Explicit choices for interrupted deletion. Never delete a logical session here."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from typing import Literal

import portalocker

from .coordination import CleanupRecord, WorkspaceConflict, workspace_owner
from .manager import WorkspaceManager, WorkspaceScope, _missing, _pin_directory, workspace_name
from .types import RootBinding


@dataclass(frozen=True)
class CleanupCase:
    case_id: str
    session_id: str | None
    session_key: str
    status: str
    error: str | None
    can_retain: bool
    can_retry_cleanup: bool


def _case(record: CleanupRecord, known: dict[str, str]) -> CleanupCase:
    subject = record.subject
    key = record.session_key
    sid = subject.get("session_id") if subject is not None else known.get(key)
    if sid is not None and (not isinstance(sid, str) or not sid or workspace_name(sid) != key):
        raise WorkspaceConflict("workspace_scope_mismatch")
    ready = (
        sid is not None
        and record.operation_id == f"delete:{key}"
        and record.settled
        and not record.pending
        and record.status in {"failed", "partial", "logical_delete_unconfirmed"}
    )
    logical = record.error == "session_delete_unconfirmed" and record.removed == 0
    return CleanupCase(
        record.case_id,
        sid,
        key,
        record.status,
        record.error,
        ready and logical,
        ready and subject is not None and (logical or record.binding is not None),
    )


def cleanup_cases(
    manager: WorkspaceManager, *, session_ids: Iterable[str] = ()
) -> tuple[CleanupCase, ...]:
    """The host may recover a legacy session ID from its own navigation index."""
    known = {workspace_name(sid): sid for sid in session_ids}
    return tuple(_case(record, known) for record in manager.store.unresolved_cleanups())


def resolve_cleanup(
    manager: WorkspaceManager,
    case_id: str,
    *,
    action: Literal["retain", "retry_cleanup"],
    session_exists: Callable[[str], bool],
    session_ids: Iterable[str] = (),
) -> dict[str, object]:
    """The caller holds the original session's writer lease throughout this call."""
    store = manager.store
    record = next((r for r in store.unresolved_cleanups() if r.case_id == case_id), None)
    if record is None:
        raise WorkspaceConflict("workspace_maintenance_changed")
    case = _case(record, {workspace_name(sid): sid for sid in session_ids})
    sid = case.session_id
    retain = action == "retain"
    if (
        sid is None
        or action not in {"retain", "retry_cleanup"}
        or not (case.can_retain if retain else case.can_retry_cleanup)
    ):
        raise WorkspaceConflict("workspace_cleanup_unverified")
    key = case.session_key
    try:
        with workspace_owner(store.directory, key), ExitStack() as pins:
            if session_exists(sid) is not retain:
                raise WorkspaceConflict("workspace_session_changed")
            plan = manager.plan(sid)
            path = plan.path
            if plan.existing_binding != record.binding:
                raise WorkspaceConflict("workspace_root_changed")
            # A v7 receipt has no retained parent. Only a non-destructive
            # release of its matched existing session is allowed.
            subject = record.subject
            if subject is None:
                pins.enter_context(
                    _pin_directory(plan.nearest_existing_parent, plan.parent_binding)
                )
            else:
                depth = subject.get("anchor_depth")
                if (
                    type(depth) is not int
                    or not 1 <= depth <= len(path.parents)
                    or (record.binding is not None and depth != 1)
                    or subject.get("binding")
                    != (asdict(record.binding) if record.binding else None)
                ):
                    raise WorkspaceConflict("workspace_scope_mismatch")
                pins.enter_context(
                    _pin_directory(path.parents[depth - 1], RootBinding(**subject["parent"]))
                )
                for intermediate in reversed(path.parents[: depth - 1]):
                    if _missing(intermediate):
                        break
                    pins.enter_context(_pin_directory(intermediate))
            if record.binding is None:
                if not _missing(path):
                    raise WorkspaceConflict("workspace_root_changed")
                store.settle_logical_delete(record, retain=retain)
            elif retain:
                with _pin_directory(path, record.binding):
                    store.settle_logical_delete(record, retain=True)
            else:
                scope = WorkspaceScope(key, path, record.binding)
                _retry_cleanup(manager, scope, record)
            status = store.cleanup_status(key)
            if status is None:
                raise WorkspaceConflict("workspace_maintenance_changed")
            return status
    except portalocker.LockException as exc:
        raise WorkspaceConflict("workspace_maintenance_in_progress") from exc


def _retry_cleanup(manager: WorkspaceManager, scope: WorkspaceScope, record: CleanupRecord) -> None:
    store = manager.store
    assert record.subject is not None
    intent = dict(record.subject, phase="physical", workers={}, removed_count=record.removed)
    with manager._pinned(scope):
        receipt = store.begin_maintenance(
            scope.key,
            scope.binding,
            record.operation_id,
            kind="cleanup",
            intent=("cleanup", intent),
            expected_cleanup=record,
        )
    # The parent remains pinned. The cleaner reopens the exact root for
    # disposition, so it must not also be held with a no-delete pin here.
    observed, error = manager._observe_removal(scope)
    total = (
        record.removed + observed.removed_count
        if record.removed is not None and observed.removed_count is not None
        else None
    )
    completed = observed.outcome in {"absent", "complete"}
    partial = not completed and (observed.outcome == "partial" or total is None or total > 0)
    store.finish_maintenance(
        scope.key,
        scope.binding,
        receipt.operation_id,
        attempt=receipt.attempt,
        status="verified" if completed else "partial" if partial else "failed",
        error=None if completed else error or "workspace_cleanup_unconfirmed",
        cleanup=replace(
            observed, removed_count=total, outcome="partial" if partial else observed.outcome
        ),
        resources_settled=not observed.pending,
    )
