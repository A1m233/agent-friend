"""Windows handle-based removal of authorized, identity-bound directory trees."""

from __future__ import annotations

import ctypes
import re
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from itertools import batched as chunks
from itertools import groupby
from pathlib import Path
from typing import Literal

from . import native
from .types import RootBinding, relative_location

MAX_ENTRIES = 4096
MAX_DEPTH = 32
MAX_SECONDS = 15

# A v2 intent describes one pinned parent and at most this many direct
# children. Store the parent path once, even for deeply nested workspaces.
# The legacy reader accepts the envelope but rejects ':' in a relative path,
# leaving this particular attempt fenced until a v2 reader can inspect it.
PENDING_SIBLINGS = "siblings-v2:"
MAX_PENDING_CHILDREN = 64


@dataclass(frozen=True)
class RemovedObject:
    relative_path: str
    binding: RootBinding


@dataclass(frozen=True)
class CleanupFailure:
    code: str
    relative_path: str
    winerror: int | None = None


@dataclass(frozen=True)
class CleanupResult:
    status: Literal["absent", "complete", "partial", "failed"]
    removed: tuple[RemovedObject, ...] = ()
    failure: CleanupFailure | None = None
    # A successful disposition with unverified disappearance must stay visible.
    pending: RemovedObject | None = None
    # Keep per-object details for the current batch only. The durable cleanup
    # receipt consumes the total across all batches.
    previous_count: int = 0

    @property
    def removed_count(self) -> int:
        return self.previous_count + len(self.removed)


@dataclass
class _Node:
    relative: str
    item: native.PinnedObject
    parent: native.PinnedObject
    handles: ExitStack


def _pending(nodes: tuple[_Node, ...], root: RootBinding) -> dict[str, object]:
    first = nodes[0]
    if len(nodes) == 1:
        return {
            "path": first.relative,
            "binding": asdict(first.item.binding),
            "parent": asdict(first.parent.binding),
            "directory": first.item.directory,
        }
    return {
        "version": 2,
        "path": PENDING_SIBLINGS,
        "directory": True,
        "binding": asdict(root),
        "parent": asdict(first.parent.binding),
        "parent_path": Path(first.relative).parent.as_posix(),
        "child_count": len(nodes),
        "children": [
            {
                "name": node.item.path.name,
                "binding": asdict(node.item.binding),
                "directory": node.item.directory,
            }
            for node in nodes
        ],
    }


def _check_time(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise native.NativeWorkspaceError("workspace_cleanup_timeout")


def _entries(
    directory: native.PinnedObject, deadline: float
) -> Iterator[tuple[str, bool, RootBinding]]:
    return native.directory_entries(directory, lambda: _check_time(deadline))


def _dispose(item: native.PinnedObject) -> None:
    handle = item._open_handle()
    if item._access != "remove" or native._binding(handle, item.directory) != item.binding:
        raise native.NativeWorkspaceError("workspace_object_changed")
    # FileDispositionInfoEx: mark for deletion, including a read-only input
    # copy. Relies on DELETE rights and does not change DOS attributes or ACLs.
    flags = ctypes.c_uint32(0x1 | 0x10)
    native._check(
        native._win().set_file_info(handle, 21, ctypes.byref(flags), ctypes.sizeof(flags))
    )


def _confirm_removed(node: _Node) -> None:
    # Hold the original parent. A replacement at the same name is a separate
    # object and must neither be deleted nor recorded as absent.
    try:
        with native.pin_relative(
            node.parent, node.item.path.name, directory=node.item.directory, access="remove"
        ) as current:
            if current.binding != node.item.binding:
                raise native.NativeWorkspaceError("workspace_cleanup_name_replaced")
            raise native.NativeWorkspaceError("workspace_cleanup_still_present")
    except FileNotFoundError:
        return


def _failure(error: Exception, relative: str) -> CleanupFailure:
    if isinstance(error, native.NativeWorkspaceError):
        code = error.code
    elif isinstance(error, FileNotFoundError):
        code = "workspace_object_changed"
    elif isinstance(error, PermissionError):
        code = "workspace_cleanup_access_denied"
    elif isinstance(error, OSError):
        code = "workspace_cleanup_io_error"
    else:
        code = "workspace_cleanup_unsafe_path"
    return CleanupFailure(code, relative, getattr(error, "winerror", None))


def remove_workspace(
    path: Path,
    expected: RootBinding,
    *,
    expected_parent: RootBinding | None = None,
    record_pending: Callable[[dict[str, object], int], bool] | None = None,
) -> CleanupResult:
    """Caller holds a durable cleanup receipt and exclusive authorization for expected."""
    if not re.fullmatch("session-[0-9a-f]{64}", path.name):
        return CleanupResult("failed", failure=CleanupFailure("workspace_invalid_root", "."))
    return _remove_bound_tree(
        path,
        expected,
        expected_parent=expected_parent,
        batched=True,
        record_pending=record_pending,
    )


def remove_command_resource(
    path: Path, expected: RootBinding, *, parent: RootBinding
) -> CleanupResult:
    """Only the allocating run may retire a captured temporary object.

    The run and skills containers can hold unrelated replacements. Never
    recurse through these parents, even when their own identities still match.
    """
    if not re.fullmatch(r"(?:run-|skill-|\.staging-)[0-9a-f]{32}|temp|skills", path.name):
        return CleanupResult("failed", failure=CleanupFailure("command_invalid_root", "."))
    return _remove_bound_tree(
        path,
        expected,
        expected_parent=parent,
        empty_only=path.name.startswith("run-") or path.name == "skills",
    )


def _remove_bound_tree(
    path: Path,
    expected: RootBinding,
    *,
    expected_parent: RootBinding | None = None,
    empty_only: bool = False,
    batched: bool = False,
    record_pending: Callable[[dict[str, object], int], bool] | None = None,
) -> CleanupResult:
    current = "."
    removed: list[RemovedObject] = []
    previous_count = 0
    pending: RemovedObject | None = None
    try:
        if sys.platform != "win32":
            raise native.NativeWorkspaceError("workspace_native_unsupported")
        native._local_path(path)
        deadline = time.monotonic() + MAX_SECONDS
        with ExitStack() as stack:
            root_handles = stack.enter_context(ExitStack())
            try:
                parent = stack.enter_context(native.pin_root(path.parent, expected=expected_parent))
                root = root_handles.enter_context(
                    native.pin_relative(parent, path.name, directory=True, access="remove")
                )
            except FileNotFoundError:
                return CleanupResult("absent")
            if root.binding != expected:
                raise native.NativeWorkspaceError("workspace_object_changed")
            batch = stack.enter_context(ExitStack())
            ready: list[_Node] = []
            seen = {expected}

            def dispose_siblings(nodes: tuple[_Node, ...]) -> None:
                nonlocal current, pending
                current = nodes[0].relative
                _check_time(deadline)
                if record_pending is not None and not record_pending(
                    _pending(nodes, expected), previous_count + len(removed)
                ):
                    if len(nodes) == 1:
                        raise native.NativeWorkspaceError("workspace_cleanup_limit")
                    middle = len(nodes) // 2
                    dispose_siblings(nodes[:middle])
                    dispose_siblings(nodes[middle:])
                    return
                for node in nodes:
                    current = node.relative
                    _check_time(deadline)
                    _dispose(node.item)
                    pending = RemovedObject(current, node.item.binding)
                    node.handles.close()
                    _confirm_removed(node)
                    removed.append(pending)
                    pending = None
                    seen.remove(node.item.binding)

            def dispose_batch() -> None:
                nonlocal previous_count
                previous_count += len(removed)
                removed.clear()
                # Preserve per-object intents for small trees. For larger
                # batches, never include a child and its parent in one intent.
                size = MAX_PENDING_CHILDREN if len(ready) > MAX_PENDING_CHILDREN else 1
                for _, siblings in groupby(ready, key=lambda n: n.parent.binding):
                    for nodes in chunks(siblings, size):
                        dispose_siblings(nodes)
                batch.close()
                ready.clear()

            def stage(node: _Node, depth: int) -> None:
                nonlocal current
                if node.item.directory:
                    current = node.relative
                    for name, is_dir, identity in _entries(node.item, deadline):
                        if empty_only:
                            raise native.NativeWorkspaceError("command_container_not_empty")
                        if batched and len(ready) >= MAX_ENTRIES:
                            dispose_batch()
                        current = name if not depth else f"{node.relative}/{name}"
                        _check_time(deadline)
                        if depth >= MAX_DEPTH or (not batched and len(seen) >= MAX_ENTRIES):
                            raise native.NativeWorkspaceError("workspace_cleanup_limit")
                        if record_pending is not None:
                            relative_location(current)
                        if identity in seen:
                            raise native.NativeWorkspaceError("workspace_unsafe_object")
                        with ExitStack() as handles:
                            item = handles.enter_context(
                                native.pin_relative(
                                    node.item, name, directory=is_dir, access="remove"
                                )
                            )
                            if item.binding != identity:
                                raise native.NativeWorkspaceError("workspace_object_changed")
                            seen.add(identity)
                            stage(_Node(current, item, node.item, handles), depth + 1)
                        current = node.relative
                # An active directory and its cursor stay pinned until all its
                # children have been staged. Only completed subtrees transfer
                # to the batch so flushing cannot reopen an ancestor by name.
                if batched and len(ready) >= MAX_ENTRIES:
                    dispose_batch()
                node.handles = batch.enter_context(node.handles.pop_all())
                ready.append(node)

            stage(_Node(".", root, parent, root_handles), 0)
            dispose_batch()
        return CleanupResult("complete", tuple(removed), previous_count=previous_count)
    except (OSError, ValueError) as error:
        return CleanupResult(
            "partial" if pending or removed or previous_count else "failed",
            tuple(removed),
            _failure(error, current),
            pending,
            previous_count,
        )
