"""Read-only observations for an abandoned maintenance or deletion receipt."""

from __future__ import annotations

import os
import time
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import portalocker

from . import native
from .cleanup_resolution import CleanupCase, cleanup_cases, resolve_cleanup
from .coordination import CleanupObservation, WorkspaceConflict, WorkspaceIntent, workspace_owner
from .count_reconciliation import worker_released
from .manager import WorkspaceScope, WorkspaceUnavailable, _missing, _pin_directory, workspace_name
from .resource_reconciliation import ResourceBlocker, recheck_resources, resource_blockers
from .safe_cleanup import MAX_PENDING_CHILDREN, PENDING_SIBLINGS
from .types import RootBinding, relative_location

if TYPE_CHECKING:
    from .recovery import WorkspaceRecoveryService

__all__ = [
    "CleanupCase",
    "ResourceBlocker",
    "cleanup_cases",
    "recheck_resources",
    "reconcile_intent",
    "resolve_cleanup",
    "resource_blockers",
]


def reconcile_intent(service: WorkspaceRecoveryService, key: str, *, read: bool) -> None:
    store = service.manager.store
    try:
        with workspace_owner(store.directory, key):
            attempts = store.pending_intents(key)
            if not attempts:
                return
            attempt = attempts[0]
            if (attempt.kind == "read") != read:
                return
            if not attempt.workers_restarted:
                for op, (owner, worker) in attempt.data["workers"].items():
                    if service.runtime is None or not worker_released(
                        service.runtime, key, op, owner, worker
                    ):
                        return
            if read:
                _settle_read(service, attempt)
            else:
                try:
                    _settle_cleanup(service, attempt)
                except (WorkspaceUnavailable, WorkspaceConflict, OSError, ValueError) as exc:
                    if isinstance(exc, WorkspaceConflict) and exc.code not in {
                        "workspace_root_changed",
                        "workspace_object_changed",
                        "workspace_scan_limit",
                    }:
                        return
                    # The owner and all its workers have ended. An unresolved
                    # disposition still needs its own original object evidence.
                    if attempt.data.get("pending"):
                        return
                    if attempt.kind == "absent":
                        store.finish_absent_cleanup(
                            key,
                            attempt.operation_id,
                            outcome=(
                                "logical_delete_unconfirmed"
                                if attempt.data["phase"] == "logical"
                                else "unverified"
                            ),
                        )
                        return
                    prior, _ = store.cleanup_observation(key, attempt.operation_id, attempt.attempt)
                    if prior and prior.pending:
                        return
                    error = (
                        "session_delete_unconfirmed"
                        if attempt.data["phase"] == "logical"
                        else "workspace_object_changed"
                    )
                    observed = (
                        replace(prior, outcome="failed")
                        if prior
                        else CleanupObservation("failed", attempt.data.get("removed_count", 0))
                    )
                    store.finish_maintenance(
                        key,
                        RootBinding(**attempt.data["binding"]),
                        attempt.operation_id,
                        attempt=attempt.attempt,
                        status="failed",
                        error=error,
                        cleanup=observed,
                        resources_settled=True,
                        expected_intent=attempt,
                    )
    except (
        portalocker.LockException,
        WorkspaceConflict,
        WorkspaceUnavailable,
        OSError,
        ValueError,
    ):
        # Busy owner, unavailable object or changed binding: retain the original fence.
        return


def _settle_read(service: WorkspaceRecoveryService, attempt: WorkspaceIntent) -> None:
    manager = service.manager
    scope = WorkspaceScope(
        attempt.session_key,
        manager.workspaces_root / attempt.session_key,
        RootBinding(**attempt.data["binding"]),
    )
    manager._validate_path(scope.key, scope.path)
    selected = {
        relative_location(name): RootBinding(**identity)
        for name, identity in attempt.data["selected"].items()
    }
    error: str | None = None
    try:
        with native.pin_root(scope.path, expected=scope.binding) as root, ExitStack() as pins:
            for location, identity in selected.items():
                parent, name = Path(location).parent.as_posix(), Path(location).name
                directory = pins.enter_context(native.pin_relative(root, parent, directory=True))
                if native.named_binding(directory, name, directory=False) != identity:
                    raise WorkspaceConflict("workspace_object_changed")
            service._verify(scope, "read", tuple(selected), selected)
    except PermissionError:
        error = "workspace_access_denied"
    except (native.NativeWorkspaceError, WorkspaceConflict, FileNotFoundError, NotADirectoryError):
        error = "workspace_object_changed"
    except OSError:
        error = "workspace_host_verification_failed"
    manager.store.finish_maintenance(
        scope.key,
        scope.binding,
        attempt.operation_id,
        attempt=attempt.attempt,
        status="failed" if error else "verified",
        error=error,
        resources_settled=True,
        expected_intent=attempt,
    )


def _originals_in_parent(
    directory: Path, bindings: set[RootBinding], expected_parent: RootBinding
) -> bool:
    deadline = time.monotonic() + 5

    def check() -> None:
        if time.monotonic() >= deadline:
            raise WorkspaceConflict("workspace_scan_limit")

    if os.name == "nt":
        with (
            native.pin_root(directory, expected=expected_parent) as parent,
            native.pin_relative(parent, ".", directory=True, access="list") as listing,
        ):
            # A pending disposition may have more siblings than a cleanup
            # batch. Only a complete, time-bounded walk proves absence.
            for _, _, found in native.directory_entries(listing, check):
                if found in bindings:
                    return True
            check()
    else:
        with _pin_directory(directory, expected_parent) as anchor:
            assert anchor.fd is not None
            with os.scandir(anchor.fd) as entries:
                for index, entry in enumerate(entries):
                    check()
                    if index >= 4096:
                        raise WorkspaceConflict("workspace_scan_limit")
                    stat = entry.stat(follow_symlinks=False)
                    if (
                        RootBinding(stat.st_dev, stat.st_ino.to_bytes(16, "little").hex())
                        in bindings
                    ):
                        return True
    return False


def _children_settled(pins: ExitStack, root: native.PinnedObject, pending: dict[str, Any]) -> bool:
    """Hold every surviving original. Look for all missing identities in one pass."""
    if "version" in pending:
        parent_path = pending.get("parent_path")
        children = pending.get("children")
        if (
            type(pending["version"]) is not int
            or pending["version"] != 2
            or pending["path"] != PENDING_SIBLINGS
            or pending["directory"] is not True
            or RootBinding(**pending["binding"]) != root.binding
            or not isinstance(parent_path, str)
            or not isinstance(children, list)
            or not 2 <= len(children) <= MAX_PENDING_CHILDREN
            or type(pending.get("child_count")) is not int
            or pending["child_count"] != len(children)
        ):
            return False
    else:
        relative = Path(relative_location(pending["path"]))
        parent_path = relative.parent.as_posix()
        children = [dict(pending, name=relative.name)]
    parent = pins.enter_context(native.pin_relative(root, parent_path, directory=True))
    if parent.binding != RootBinding(**pending["parent"]):
        return False
    seen = {root.binding, parent.binding}
    names: set[str] = set()
    missing: set[RootBinding] = set()
    for child in children:
        if not isinstance(child, dict):
            return False
        name, identity = child.get("name"), child.get("binding")
        if (
            not isinstance(name, str)
            or "/" in name
            or relative_location(name) == "."
            or name in names
            or type(child.get("directory")) is not bool
            or not isinstance(identity, dict)
            or identity.keys() != {"volume", "file_id"}
        ):
            return False
        binding = RootBinding(**identity)
        if binding in seen or binding.volume != parent.binding.volume:
            return False
        names.add(name)
        seen.add(binding)
        try:
            current = pins.enter_context(
                native.pin_relative(parent, name, directory=child["directory"])
            )
        except FileNotFoundError:
            missing.add(binding)
        else:
            if current.binding != binding:
                return False
    return not missing or not _originals_in_parent(parent.path, missing, parent.binding)


def _settle_cleanup(service: WorkspaceRecoveryService, attempt: WorkspaceIntent) -> None:
    data = attempt.data
    key = attempt.session_key
    if workspace_name(data["session_id"]) != key:
        return
    manager = service.manager
    path = manager.workspaces_root / key
    manager._validate_path(key, path)
    depth = data["anchor_depth"]
    if type(depth) is not int or not 1 <= depth <= len(path.parents):
        return
    with ExitStack() as pins:
        anchor = pins.enter_context(
            _pin_directory(path.parents[depth - 1], RootBinding(**data["parent"]))
        )
        # A previously absent intermediate directory must not redirect this lookup.
        for intermediate in reversed(path.parents[: depth - 1]):
            if _missing(intermediate):
                break
            pins.enter_context(_pin_directory(intermediate))
        present = not _missing(path)
        if attempt.kind == "absent":
            if present:
                raise WorkspaceConflict("workspace_object_changed")
            manager.store.finish_absent_cleanup(
                key,
                attempt.operation_id,
                outcome="absent"
                if data["phase"] == "logical_complete"
                else "logical_delete_unconfirmed",
            )
            return
        binding = RootBinding(**data["binding"])
        if depth != 1:
            return
        if present:
            pins.enter_context(_pin_directory(path, binding))
        elif _originals_in_parent(path.parent, {binding}, anchor.binding):
            raise WorkspaceConflict("workspace_object_changed")
        prior, old_error = manager.store.cleanup_observation(
            key, attempt.operation_id, attempt.attempt
        )
        pending = data.get("pending")
        if prior and prior.pending and not pending:
            return
        if pending:
            if "version" not in pending and ("children" in pending or "parent_path" in pending):
                return
            if "version" not in pending and pending["path"] == ".":
                if (
                    RootBinding(**pending["binding"]) != binding
                    or RootBinding(**pending["parent"]) != anchor.binding
                ):
                    return
            else:
                if not present:
                    return
                root = pins.enter_context(native.pin_root(path, expected=binding))
                if not _children_settled(pins, root, pending):
                    return
        logical_unknown = data["phase"] == "logical"
        removed = None if pending else data.get("removed_count", 0)
        status: Literal["verified", "failed", "partial"]
        error: str | None
        if not present and not logical_unknown:
            observed = (
                replace(prior, outcome="absent", removed_count=removed, pending=False)
                if prior
                else CleanupObservation("absent", removed)
            )
            status, error = "verified", None
        else:
            error = (
                "session_delete_unconfirmed"
                if logical_unknown
                else old_error or "workspace_cleanup_incomplete"
            )
            partial = not logical_unknown and (
                removed is None or removed > 0 or data["phase"] == "physical"
            )
            status = "partial" if partial else "failed"
            observed = (
                replace(prior, outcome=status, removed_count=removed, pending=False)
                if prior
                else CleanupObservation(status, removed)
            )
        manager.store.finish_maintenance(
            key,
            binding,
            attempt.operation_id,
            attempt=attempt.attempt,
            status=status,
            error=error,
            cleanup=observed,
            resources_settled=True,
            settle_pending_cleanup=True,
            expected_intent=attempt,
        )
