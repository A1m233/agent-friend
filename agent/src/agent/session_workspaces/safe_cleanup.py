"""Windows handle-based removal of authorized, identity-bound directory trees."""

from __future__ import annotations

import ctypes
import re
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import native
from .types import RootBinding

MAX_ENTRIES = 4096
MAX_DEPTH = 32
MAX_SECONDS = 15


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

    @property
    def removed_count(self) -> int:
        return len(self.removed)


@dataclass
class _Node:
    relative: str
    item: native.PinnedObject
    parent: native.PinnedObject
    handles: ExitStack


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
    before_dispose: Callable[[str, RootBinding, RootBinding, bool, int], None] | None = None,
) -> CleanupResult:
    """Caller holds a durable cleanup receipt and exclusive authorization for expected."""
    if not re.fullmatch("session-[0-9a-f]{64}", path.name):
        return CleanupResult("failed", failure=CleanupFailure("workspace_invalid_root", "."))
    return _remove_bound_tree(path, expected, before_dispose=before_dispose)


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
    before_dispose: Callable[[str, RootBinding, RootBinding, bool, int], None] | None = None,
) -> CleanupResult:
    current = "."
    removed: list[RemovedObject] = []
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
            nodes = [_Node(".", root, parent, root_handles)]
            seen = {expected}
            directories = [nodes[0]]
            while directories:
                directory = directories.pop()
                current = directory.relative
                for name, is_directory, enumerated in _entries(directory.item, deadline):
                    if empty_only:
                        raise native.NativeWorkspaceError("command_container_not_empty")
                    current = name if directory.relative == "." else f"{directory.relative}/{name}"
                    _check_time(deadline)
                    if len(nodes) >= MAX_ENTRIES or len(current.split("/")) > MAX_DEPTH:
                        raise native.NativeWorkspaceError("workspace_cleanup_limit")
                    if enumerated in seen:
                        raise native.NativeWorkspaceError("workspace_unsafe_object")
                    handles = stack.enter_context(ExitStack())
                    item = handles.enter_context(
                        native.pin_relative(
                            directory.item, name, directory=is_directory, access="remove"
                        )
                    )
                    if item.binding != enumerated:
                        raise native.NativeWorkspaceError("workspace_object_changed")
                    node = _Node(current, item, directory.item, handles)
                    nodes.append(node)
                    seen.add(enumerated)
                    if is_directory:
                        directories.append(node)
            # Every child has a higher list index than its parent. Keep all
            # remaining parent and sibling handles live until their own turn.
            for node in reversed(nodes):
                current = node.relative
                _check_time(deadline)
                if before_dispose is not None:
                    before_dispose(
                        current,
                        node.item.binding,
                        node.parent.binding,
                        node.item.directory,
                        len(removed),
                    )
                _dispose(node.item)
                pending = RemovedObject(current, node.item.binding)
                node.handles.close()
                _confirm_removed(node)
                removed.append(pending)
                pending = None
        return CleanupResult("complete", tuple(removed))
    except (OSError, ValueError) as error:
        return CleanupResult(
            "partial" if pending or removed else "failed",
            tuple(removed),
            _failure(error, current),
            pending,
        )
