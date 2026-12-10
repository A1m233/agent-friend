"""One bounded workspace operation under the original Windows sandbox identity."""

from __future__ import annotations

import json
import os
import re
import struct
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, cast

# The source runtime invokes this exact host-controlled file using python -I.
# Load only its adjacent stdlib-based modules. Importing the agent package here
# would initialize unrelated providers under a restricted command identity.
if __name__ == "__main__" and not __package__:
    __package__ = "_af_workspace_maintenance"
    _local_package = ModuleType(__package__)
    _local_package.__path__ = [str(Path(__file__).resolve().parent)]
    sys.modules[__package__] = _local_package

from . import native
from .types import HostExclusion, RootBinding, relative_location

MAX_ENTRIES = 4096
MAX_DEPTH = 32
MAX_SECONDS = 15
MAX_REQUEST = 64 * 1024
# Keep the complete mutation list inside the existing 256 KiB process output tail.
MAX_CHANGE_REPORT = 192 * 1024
_NAME = re.compile(r"session-[a-f0-9]{64}")
_OPERATION = re.compile(r"[a-zA-Z0-9_.-]{1,96}")


def _require(ok: bool, code: str) -> None:
    if not ok:
        raise native.NativeWorkspaceError(code)


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        _require(name not in result, "workspace_request_duplicate_field")
        result[name] = value
    return result


def _root_id(value: Any) -> RootBinding:
    _require(
        isinstance(value, dict) and value.keys() == {"volume", "file_id"},
        "workspace_invalid_binding",
    )
    return RootBinding(value["volume"], value["file_id"])


@dataclass(frozen=True)
class Request:
    operation_id: str
    host_sid: str
    workspace: Path
    binding: RootBinding
    supplier: RootBinding
    capability: native.Capability
    selected: tuple[str, ...]
    expires_at: float
    time_budget: float
    expected_selected: dict[str, RootBinding] = field(default_factory=dict)
    exclusions: dict[str, HostExclusion] = field(default_factory=dict)
    stream_count: bool = False


def _parse(raw: bytes, *, now: float) -> Request:
    _require(0 < len(raw) <= MAX_REQUEST, "workspace_invalid_request_size")
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_object)
    required = {
        "schema_version",
        "operation_id",
        "host_sid",
        "workspace_path",
        "workspace_binding",
        "request_parent_binding",
        "capability",
        "expires_at",
    }
    _require(
        isinstance(value, dict)
        and required <= value.keys()
        and not (
            value.keys()
            - required
            - {
                "time_budget_seconds",
                "selected_relative_paths",
                "expected_selected",
                "host_exclusions",
                "count_journal",
            }
        ),
        "workspace_invalid_request_fields",
    )
    _require(
        type(value["schema_version"]) is int and value["schema_version"] == 1,
        "workspace_request_version",
    )
    op = value["operation_id"]
    _require(isinstance(op, str) and bool(_OPERATION.fullmatch(op)), "workspace_invalid_operation")
    capability = value["capability"]
    _require(capability in ("count", "read", "delete"), "workspace_unknown_capability")
    stream_count = value.get("count_journal", False)
    _require(
        type(stream_count) is bool and (not stream_count or capability == "count"),
        "workspace_invalid_request_fields",
    )
    host_sid = value["host_sid"]
    _require(isinstance(host_sid, str), "workspace_invalid_host_identity")
    native._account_bytes(host_sid)
    _require(isinstance(value["workspace_path"], str), "workspace_invalid_root")
    workspace = Path(value["workspace_path"])
    native._local_path(workspace)
    _require(
        workspace.parent.name == "command-workspaces" and bool(_NAME.fullmatch(workspace.name)),
        "workspace_invalid_root",
    )
    expires_at = value["expires_at"]
    budget = value.get("time_budget_seconds", MAX_SECONDS)
    _require(
        type(expires_at) in (float, int) and now < expires_at <= now + 120,
        "workspace_request_expired",
    )
    _require(
        type(budget) in (float, int) and 0 < budget <= MAX_SECONDS, "workspace_invalid_time_budget"
    )
    selected = value.get("selected_relative_paths")
    paths: tuple[str, ...] = ()
    expected: dict[str, RootBinding] = {}
    exclusions: dict[str, HostExclusion] = {}
    root_id = _root_id(value["workspace_binding"])
    if capability == "read":
        _require(
            isinstance(selected, list) and 0 < len(selected) <= MAX_ENTRIES,
            "workspace_invalid_selection",
        )
        _require(all(isinstance(path, str) for path in selected), "workspace_invalid_selection")
        paths = tuple(relative_location(path) for path in selected)
        _require(
            "." not in paths
            and len(set(paths)) == len(paths)
            and all(len(path.split("/")) <= MAX_DEPTH for path in paths),
            "workspace_invalid_selection",
        )
        supplied = value.get("expected_selected")
        _require(
            isinstance(supplied, dict) and set(supplied) == set(paths),
            "workspace_selection_identity_required",
        )
        expected = {loc: _root_id(identity) for loc, identity in supplied.items()}
        _require(
            all(i.volume == root_id.volume for i in expected.values()), "workspace_object_changed"
        )
        _require("host_exclusions" not in value, "workspace_unexpected_exclusion")
    else:
        _require(
            not {"selected_relative_paths", "expected_selected"} & value.keys(),
            "workspace_unexpected_selection",
        )
        branches = value.get("host_exclusions", [])
        _require(
            isinstance(branches, list) and len(branches) <= MAX_ENTRIES,
            "workspace_invalid_exclusion",
        )
        for branch in branches:
            _require(
                isinstance(branch, dict)
                and branch.keys() == {"relative_path", "binding", "directory", "entries"},
                "workspace_invalid_exclusion",
            )
            loc = relative_location(branch["relative_path"])
            identity = _root_id(branch["binding"])
            directory, entries = branch["directory"], branch["entries"]
            _require(
                loc != "."
                and loc not in exclusions
                and len(loc.split("/")) <= MAX_DEPTH
                and identity.volume == root_id.volume
                and type(directory) is bool
                and type(entries) is int
                and 1 <= entries <= MAX_ENTRIES
                and (directory or entries == 1),
                "workspace_invalid_exclusion",
            )
            exclusions[loc] = HostExclusion(loc, identity, directory, entries)
        _require(
            sum(i.entries for i in exclusions.values()) <= MAX_ENTRIES,
            "workspace_maintenance_limit",
        )
        for loc in exclusions:
            parts = loc.split("/")
            _require(
                all("/".join(parts[:end]) not in exclusions for end in range(1, len(parts))),
                "workspace_invalid_exclusion",
            )
    return Request(
        op,
        host_sid,
        workspace,
        root_id,
        _root_id(value["request_parent_binding"]),
        cast(native.Capability, capability),
        paths,
        float(expires_at),
        float(budget),
        expected,
        exclusions,
        stream_count,
    )


def _trusted_supplier(descriptor: native.Descriptor, host: str) -> None:
    _require(descriptor.owner == host, "workspace_request_owner_mismatch")
    # A request and its containing directory must be host-owned and read-only
    # to the sandbox. Explicit deny/conditional ACLs require separate evaluation.
    trusted = {host, "S-1-5-18", "S-1-5-32-544", "S-1-3-4"}
    for entry in descriptor.entries:
        _require(entry[0] == 0 and len(entry) >= 16, "workspace_request_acl_unsupported")
        # An inherit-only ACE cannot authorize editing the current object.
        if entry[1] & 0x08 or native._sid_text(entry, 8) in trusted:
            continue
        mask = struct.unpack_from("<I", entry, 4)[0]
        _require(mask & ~0xA01200A9 == 0, "workspace_request_writable")  # regular read/execute


def _read_bound_request(file: native.PinnedObject) -> bytes:
    if sys.platform != "win32":
        raise native.NativeWorkspaceError("workspace_native_unsupported")
    import ctypes
    import msvcrt

    # Open a synchronous read handle with no write/delete sharing and compare
    # against the already pinned directory entry before reading any bytes.
    win = native._win()
    handle = win.open(str(file.path), 0x81, 1, None, 3, native._OPEN_FLAGS, None)
    if handle == ctypes.c_void_p(-1).value:
        native._check(False)
    try:
        _require(native._binding(handle, False) == file.binding, "workspace_request_changed")
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        win.close(handle)
        raise
    with os.fdopen(fd, "rb") as stream:
        return stream.read(MAX_REQUEST + 1)


@contextmanager
def _request_file(path: Path, actor: native.ProcessIdentity) -> Iterator[Request]:
    _require(actor.restricted and not actor.elevated, "workspace_original_identity_required")
    native._local_path(path)
    _require(path.name == "request.json", "workspace_invalid_request_name")
    with (
        native._pin(path.parent, directory=True, access="inspect") as supplier,
        native.pin_relative(supplier, path.name, directory=False, access="inspect") as file,
    ):
        descriptor = native.read_descriptor(file)
        _require(descriptor.owner != actor.sid, "workspace_request_owner_mismatch")
        _trusted_supplier(descriptor, descriptor.owner)
        _trusted_supplier(native.read_descriptor(supplier), descriptor.owner)
        request = _parse(_read_bound_request(file), now=time.time())
        _require(
            request.host_sid == descriptor.owner and request.supplier == supplier.binding,
            "workspace_request_binding_mismatch",
        )
        _require(
            not path.is_relative_to(request.workspace)
            and not request.workspace.is_relative_to(supplier.path),
            "workspace_request_overlap",
        )
        yield request


@dataclass
class _Operation:
    request: Request
    actor: native.ProcessIdentity
    deadline: float
    inspected: int = 0
    receipt_bytes: int = 0
    current: str = "."
    seen: set[RootBinding] = field(default_factory=set)
    grants: list[tuple[str, native.PinnedObject, native.Descriptor]] = field(default_factory=list)

    def check_time(self) -> None:
        _require(
            time.monotonic() < self.deadline and time.time() < self.request.expires_at,
            "workspace_maintenance_timeout",
        )

    def plan(
        self, stack: ExitStack, parent: native.PinnedObject, path: str, *, directory: bool
    ) -> native.PinnedObject:
        self.current = path
        self.check_time()
        _require(
            self.inspected < MAX_ENTRIES and len(path.split("/")) <= MAX_DEPTH,
            "workspace_maintenance_limit",
        )
        self.inspected += 1
        name = path.rsplit("/", 1)[-1]
        item = stack.enter_context(
            native.pin_relative(parent, name, directory=directory, access="inspect")
        )
        if path in self.request.expected_selected:
            _require(
                item.binding == self.request.expected_selected[path], "workspace_object_changed"
            )
        _require(
            item.binding.volume == self.request.binding.volume and item.binding not in self.seen,
            "workspace_unsafe_object",
        )
        self.seen.add(item.binding)
        before = native.read_descriptor(item)
        _require(all(entry[0] == 0 for entry in before.entries), "workspace_unsupported_acl")
        if before.owner == self.request.host_sid:
            return item
        _require(before.owner == self.actor.sid, "workspace_unknown_owner")
        entries = native._entries_with_grant(
            before.entries,
            native._account_bytes(self.request.host_sid),
            native._mask(self.request.capability, directory),
        )
        if entries == before.entries:
            return item
        writable = stack.enter_context(
            native.pin_relative(parent, name, directory=directory, access="maintain")
        )
        _require(
            writable.binding == item.binding and native.read_descriptor(writable) == before,
            "workspace_object_changed",
        )
        if not self.request.stream_count:
            self.receipt_bytes += (
                len(json.dumps(_change(path, item.binding), ensure_ascii=True)) + 2
            )
            _require(self.receipt_bytes <= MAX_CHANGE_REPORT, "workspace_maintenance_report_limit")
        self.grants.append((path, writable, before))
        return item

    def plan_tree(self, stack: ExitStack, root: native.PinnedObject) -> None:
        pending = [(".", root)]
        excluded: set[str] = set()
        while pending:
            relative, parent = pending.pop()
            self.current = relative
            self.check_time()
            # All traversed ancestors remain pinned. Each opened child is
            # resolved relative to parent.handle and independently checked.
            with native.pin_relative(parent, ".", directory=True, access="list") as listing:
                for name, directory, binding in native.directory_entries(listing, self.check_time):
                    location = name if relative == "." else f"{relative}/{name}"
                    self.current = relative_location(location)
                    branch = self.request.exclusions.get(location)
                    if branch is not None:
                        _require(
                            branch.binding == binding
                            and branch.directory == directory
                            and location not in excluded
                            and binding not in self.seen,
                            "workspace_object_changed",
                        )
                        self.inspected += branch.entries
                        _require(self.inspected <= MAX_ENTRIES, "workspace_maintenance_limit")
                        self.seen.add(binding)
                        excluded.add(location)
                        continue
                    item = self.plan(stack, parent, location, directory=directory)
                    _require(item.binding == binding, "workspace_object_changed")
                    if directory:
                        pending.append((location, item))
        _require(excluded == self.request.exclusions.keys(), "workspace_object_changed")

    def plan_read(self, stack: ExitStack, root: native.PinnedObject) -> None:
        parents = {".": root}
        for selected in self.request.selected:
            prefix = "."
            parts = selected.split("/")
            for idx, part in enumerate(parts):
                loc = part if prefix == "." else prefix + "/" + part
                directory = idx < len(parts) - 1
                if not directory or loc not in parents:
                    item = self.plan(stack, parents[prefix], loc, directory=directory)
                    if directory:
                        parents[loc] = item
                prefix = loc


def _change(path: str, binding: RootBinding) -> dict[str, Any]:
    return {"relative_path": path, "binding": asdict(binding)}


def _error_code(error: Exception) -> str:
    if isinstance(error, native.NativeWorkspaceError):
        return error.code
    if isinstance(error, PermissionError):
        return "workspace_access_denied"
    if isinstance(error, FileNotFoundError):
        return "workspace_object_changed"
    if isinstance(error, OSError):
        return "workspace_io_error"
    return "workspace_invalid_request"


def _await_count_receipt(ack: Path, expected: int, operation: _Operation) -> None:
    # The host alone can write this file in the read-only request directory.
    while True:
        operation.check_time()
        size = ack.stat().st_size
        if size == expected:
            return
        _require(size < expected, "workspace_count_receipt_mismatch")
        time.sleep(0.005)


def maintain(request_path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "schema_version": 1,
        "operation_id": None,
        "status": "failed",
        "phase": "request",
        "inspected": 0,
        "changed": [],
        "first_error": None,
    }
    change_list: list[dict[str, Any]] = result["changed"]
    operation = None
    streamed = False
    changed_count = 0
    emitted = 0

    def record_change(location: str, item: native.PinnedObject, seq: int) -> None:
        nonlocal changed_count
        changed_count += 1
        if streamed:
            print(json.dumps({"changed": seq}))
        else:
            change_list.append(_change(location, item.binding))

    try:
        actor = native.current_identity()
        with _request_file(request_path, actor) as request, ExitStack() as pins:
            streamed = request.stream_count
            result["operation_id"] = request.operation_id
            result["phase"] = "preflight"
            operation = _Operation(request, actor, time.monotonic() + request.time_budget)
            root = pins.enter_context(native.open_bound_root(request.workspace, request.binding))
            top = pins.enter_context(
                native.pin_relative(root, ".", directory=True, access="inspect")
            )
            root_descriptor = native.read_descriptor(top)
            _require(root_descriptor.owner == request.host_sid, "workspace_root_owner_mismatch")
            _require(
                all(ace[0] == 0 for ace in root_descriptor.entries), "workspace_unsupported_acl"
            )
            operation.seen.add(top.binding)
            if request.capability == "read":
                operation.plan_read(pins, top)
            else:
                operation.plan_tree(pins, top)
            result["phase"] = "applying"
            for seq, (location, item, before) in enumerate(operation.grants):
                operation.current = location
                operation.check_time()
                _require(native.read_descriptor(item) == before, "workspace_object_changed")
                if streamed and seq == emitted:
                    # Limit both event bursts and bytes in flight. The worker
                    # cannot mutate the batch until the host journals its plan.
                    rows = []
                    size = 0
                    for pos in range(seq, min(seq + 32, len(operation.grants))):
                        target, obj, _ = operation.grants[pos]
                        row = json.dumps({"intent": pos, **_change(target, obj.binding)})
                        rows.append(row)
                        size += len(row) + 1
                        if size >= 8192:
                            break
                    emitted += len(rows)
                    rows.append(json.dumps({"checkpoint": emitted}))
                    print("\n".join(rows), flush=True)
                    _await_count_receipt(request_path.with_name("count.ack"), emitted, operation)
                try:
                    changed = native.grant_host_access(
                        item,
                        expected=item.binding,
                        original_actor_sid=actor.sid,
                        host_sid=request.host_sid,
                        capability=request.capability,
                    )
                except native.NativeWorkspaceError as error:
                    if error.changed:
                        record_change(location, item, seq)
                    raise
                if changed:
                    record_change(location, item, seq)
                elif streamed:
                    print(json.dumps({"unchanged": seq}))
            result.update(phase="complete", status="verified")
    except (OSError, ValueError, TypeError, OverflowError, KeyError, RecursionError) as error:
        result["status"] = "partial" if changed_count else "failed"
        result["first_error"] = {
            "code": _error_code(error),
            "relative_path": operation.current if operation else None,
            "winerror": getattr(error, "winerror", None),
        }
    finally:
        if streamed:
            result["journal_intents"] = emitted
            result["changed_count"] = changed_count
        if operation is not None:
            result["inspected"] = operation.inspected
    return result


def main(argv: Sequence[str] | None = None) -> int:
    args = tuple(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        return 2
    result = maintain(Path(args[0]))
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")), flush=True)
    return 0 if result["status"] == "verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
