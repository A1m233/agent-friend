"""Pin host-owned branches that the maintenance worker must leave alone."""

from __future__ import annotations

import time
from contextlib import ExitStack
from dataclasses import dataclass, field

from . import native
from .maintenance_worker import MAX_DEPTH, MAX_ENTRIES, MAX_SECONDS
from .types import HostExclusion, RootBinding


@dataclass
class _Inspected:
    item: native.PinnedObject
    descriptor: native.Descriptor
    listing: native.PinnedObject | None = None
    children: set[tuple[str, bool, RootBinding]] = field(default_factory=set)


class HostInspection:
    def __init__(
        self, pins: ExitStack, root: native.PinnedObject, host_sid: str, *, count_only: bool = False
    ) -> None:
        self._count_only = count_only
        self.branches: list[HostExclusion] = []
        self._objects: list[_Inspected] = []
        self._visited = 0
        self._deadline = time.monotonic() + MAX_SECONDS
        with native.pin_relative(root, ".", directory=True, access="list") as listing:
            for name, directory, binding in native.directory_entries(listing, self._check_time):
                self._inspect(pins, host_sid, root, name, name, directory, binding)

    def _check_time(self) -> None:
        if time.monotonic() >= self._deadline:
            raise native.NativeWorkspaceError("workspace_maintenance_limit")

    def _inspect(
        self,
        pins: ExitStack,
        host: str,
        parent: native.PinnedObject,
        name: str,
        relative: str,
        directory: bool,
        expected: RootBinding,
    ) -> int:
        self._check_time()
        self._visited += 1
        if self._visited > MAX_ENTRIES or len(relative.split("/")) > MAX_DEPTH:
            raise native.NativeWorkspaceError("workspace_maintenance_limit")
        try:
            item = pins.enter_context(
                native.pin_relative(parent, name, directory=directory, access="attest")
            )
            if item.binding != expected:
                raise native.NativeWorkspaceError("workspace_object_changed")
            before = native.read_descriptor(item)
        except PermissionError:
            return 0  # Only the worker may be able to inspect this part.
        # An attest handle proves attribute access. Keep the host-owned file
        # pinned and verify its complete descriptor again after the count.
        preserved_file = self._count_only and not directory and before.owner == host
        if any(
            ace[0] != 0
            and not (
                preserved_file
                and ace[0] == 1
                and len(ace) >= 16
                and int.from_bytes(ace[4:8], "little") == 0x20
            )
            for ace in before.entries
        ):
            raise native.NativeWorkspaceError("workspace_unsupported_acl")
        if before.owner != host:
            return 0
        inspected = _Inspected(item, before)
        start = len(self.branches)
        count = 1
        if directory:
            try:
                listing = pins.enter_context(
                    native.pin_relative(item, ".", directory=True, access="list")
                )
                inspected.listing = listing
                for child, is_dir, identity in native.directory_entries(listing, self._check_time):
                    inspected.children.add((child, is_dir, identity))
                    size = self._inspect(
                        pins, host, item, child, f"{relative}/{child}", is_dir, identity
                    )
                    count = count + size if count and size else 0
            except PermissionError:
                return 0
        if count:
            self._objects.append(inspected)
            self.branches[start:] = [HostExclusion(relative, item.binding, directory, count)]
        return count

    def verify(self) -> None:
        """Directory pins prevent replacement but allow additions. Recheck the entire observed membership."""
        self._deadline = time.monotonic() + MAX_SECONDS
        for record in self._objects:
            self._check_time()
            item = record.item
            if (
                native._binding(item._open_handle(), item.directory) != item.binding
                or native.read_descriptor(item) != record.descriptor
            ):
                raise native.NativeWorkspaceError("workspace_host_branch_changed")
            if record.listing is not None:
                actual = native.directory_entries(record.listing, self._check_time)
                # Bound the second walk even when another process adds members.
                remaining = record.children.copy()
                for entry in actual:
                    if entry not in remaining:
                        raise native.NativeWorkspaceError("workspace_host_branch_changed")
                    remaining.remove(entry)
                if remaining:
                    raise native.NativeWorkspaceError("workspace_host_branch_changed")
