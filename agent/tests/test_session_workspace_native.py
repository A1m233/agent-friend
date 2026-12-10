"""Object-binding and descriptor regressions on disposable Windows objects."""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import pytest
from agent.session_workspaces import native
from agent.session_workspaces.host_inspection import HostInspection
from agent.session_workspaces.types import RootBinding

windows = pytest.mark.skipif(sys.platform != "win32", reason="native Windows file object")


@windows
@pytest.mark.parametrize("access", ["list", "remove"])
@pytest.mark.parametrize("relative", [False, True])
def test_directory_enumeration_uses_a_synchronous_handle(
    tmp_path: Path, access: native.Access, relative: bool
) -> None:
    directory = tmp_path / "enumerated"
    directory.mkdir()
    (directory / "body.bin").write_bytes(b"fixture")
    with native.pin_root(tmp_path) as parent, ExitStack() as pins:
        item = pins.enter_context(
            native.pin_relative(parent, directory.name, directory=True, access=access)
            if relative
            else native._pin(directory, directory=True, access=access)
        )
        query = native._bind(
            ctypes.WinDLL("ntdll", use_last_error=True),
            "NtQueryInformationFile",
            ctypes.c_int32,
            native._HANDLE,
            ctypes.POINTER(native._IoStatus),
            native._PTR,
            native._DWORD,
            ctypes.c_int,
        )
        status, mode = native._IoStatus(), native._DWORD()
        native._nt_success(
            query(item._open_handle(), ctypes.byref(status), ctypes.byref(mode), 4, 16)
        )
        # Fail before enumeration on the old asynchronous NtOpenFile handle.
        # The Win32 enumerator has no OVERLAPPED completion object from its caller.
        assert mode.value & 0x20, "directory enumeration requires synchronous I/O"
        wait = native._bind(
            ctypes.WinDLL("kernel32", use_last_error=True),
            "WaitForSingleObject",
            native._DWORD,
            native._HANDLE,
            native._DWORD,
        )
        assert wait(item._open_handle(), 0) in {0, 0x102}
        rows = list(native.directory_entries(item, lambda: None))
        assert [(name, is_directory) for name, is_directory, _ in rows] == [("body.bin", False)]


@windows
def test_host_inspection_excludes_only_fully_host_owned_branches_and_rejects_denies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actor = native.current_identity().sid
    parent = tmp_path / "mixed"
    parent.mkdir()
    known, other = parent / "host", parent / "other"
    known.touch()
    other.touch()
    original = native.read_descriptor
    deny = False

    def descriptor(item: native.PinnedObject) -> native.Descriptor:
        raw = original(item)
        if item.path == other:
            if deny:
                return replace(raw, entries=(b"\x01",))
            return replace(raw, owner="synthetic-other-owner")
        return raw

    monkeypatch.setattr(native, "read_descriptor", descriptor)
    with native.pin_root(tmp_path) as root, ExitStack() as pins:
        inspection = HostInspection(pins, root, actor)
        assert [branch.relative_path for branch in inspection.branches] == ["mixed/host"]
        inspection.verify()
    deny = True
    with (
        native.pin_root(tmp_path) as root,
        ExitStack() as pins,
        pytest.raises(native.NativeWorkspaceError, match="unsupported_acl"),
    ):
        HostInspection(pins, root, actor)


@windows
@pytest.mark.parametrize("directory", [False, True])
def test_grant_preserves_raw_auto_inherited_state_and_every_original_ace(
    tmp_path: Path, directory: bool
) -> None:
    # Seed this previously unqualified control state on a disposable host-owned
    # object, with its existing ACL intact. The screenshot backend creates such files.
    actor = native.current_identity()
    if actor.elevated:
        pytest.skip("ordinary user required")
    path = tmp_path / "target"
    if directory:
        path.mkdir()
    else:
        path.touch()
    with (
        native.pin_root(tmp_path) as parent,
        native.pin_relative(parent, path.name, directory=directory, access="maintain") as item,
    ):
        win = native._win()
        before = native.read_descriptor(item)
        acl_length = 8 + sum(len(ace) for ace in before.entries)
        acl = ctypes.create_string_buffer(
            native._ACL_HEADER.pack(before.acl_revision, 0, acl_length, len(before.entries), 0)
            + b"".join(before.entries)
        )
        sd = native._AbsoluteDescriptor()
        native._check(win.init_sd(ctypes.byref(sd), 1))
        native._check(win.set_dacl(ctypes.byref(sd), True, acl, bool(before.control & 8)))
        native._check(win.set_control(ctypes.byref(sd), 0x1500, 0x500 | before.control & 0x1000))
        native._nt_success(win.set(item._open_handle(), 4, ctypes.byref(sd)))
        baseline = native.read_descriptor(item)
        assert baseline.control == before.control | 0x0400 and baseline.entries == before.entries
        if directory:
            (path / "child").touch()
            with native.pin_relative(item, "child", directory=False, access="inspect") as child:
                witness = native.read_descriptor(child)
        expected_aces = native._entries_with_grant(
            baseline.entries, native._account_bytes(actor.sid), native._mask("read", directory)
        )
        assert native.grant_host_access(
            item,
            expected=item.binding,
            original_actor_sid=actor.sid,
            host_sid=actor.sid,
            capability="read",
        )
        assert native.read_descriptor(item) == replace(baseline, entries=expected_aces)
        if directory:
            with native.pin_relative(item, "child", directory=False, access="inspect") as child:
                assert native.read_descriptor(child) == witness


def test_explicit_denial_is_preserved() -> None:
    host = native._account_bytes("S-1-5-21-11-22-33-1001")
    deny = struct.pack("<BBHI", 1, 0, 8 + len(host), 0x01) + host
    with pytest.raises(native.NativeWorkspaceError, match="unsupported_acl"):
        native._entries_with_grant((deny,), host, 0x01)


@windows
def test_read_and_reclaim_are_distinct_object_only_grants(tmp_path: Path) -> None:
    actor = native.current_identity()
    if actor.elevated:
        pytest.skip("ordinary user required")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    child = private / "data"
    child.write_bytes(b"existing child")
    with native.pin_root(tmp_path) as root:
        with native.pin_relative(
            root, "private/data", directory=False, access="inspect"
        ) as witness:
            original_child = native.read_descriptor(witness)
        with native.pin_relative(root, "private", directory=True, access="maintain") as subject:
            before = native.read_descriptor(subject)
            assert before.owner == actor.sid
            for capability in ("count", "delete"):
                assert native.grant_host_access(
                    subject,
                    expected=subject.binding,
                    original_actor_sid=actor.sid,
                    host_sid=actor.sid,
                    capability=capability,
                )
                assert not native.grant_host_access(
                    subject,
                    expected=subject.binding,
                    original_actor_sid=actor.sid,
                    host_sid=actor.sid,
                    capability=capability,
                )
            after = native.read_descriptor(subject)
            assert (before.owner, before.group, before.control) == (
                after.owner,
                after.group,
                after.control,
            )
            added = [ace for ace in after.entries if ace not in before.entries]
            assert [struct.unpack_from("<I", ace, 4)[0] for ace in added] == [0x1000A1, 0x10000]
            assert all(ace[1] == 0 for ace in added)
            assert tuple(ace for ace in after.entries if ace not in added) == before.entries
        with native.pin_relative(root, "private/data", directory=False, access="inspect") as later:
            assert native.read_descriptor(later) == original_child


@windows
def test_changed_binding_and_actor_abort_before_write(tmp_path: Path) -> None:
    actor = native.current_identity()
    if actor.elevated:
        pytest.skip("ordinary user required")
    target = tmp_path / "asset"
    target.write_bytes(b"original")
    with native.pin_root(tmp_path) as root:
        with native.pin_relative(root, "asset", directory=False) as item:
            original_id = item.binding
        target.rename(tmp_path / "old")
        target.write_bytes(b"replacement")
        with native.pin_relative(root, "asset", directory=False, access="maintain") as item:
            baseline = native.read_descriptor(item)
            with pytest.raises(native.NativeWorkspaceError, match="object_changed"):
                native.grant_host_access(
                    item,
                    expected=original_id,
                    original_actor_sid=actor.sid,
                    host_sid=actor.sid,
                    capability="read",
                )
            with pytest.raises(native.NativeWorkspaceError, match="actor_mismatch"):
                native.grant_host_access(
                    item,
                    expected=item.binding,
                    original_actor_sid="other",
                    host_sid=actor.sid,
                    capability="read",
                )
            assert native.read_descriptor(item) == baseline
            with pytest.raises(PermissionError):
                target.rename(tmp_path / "displaced")
        with pytest.raises(native.NativeWorkspaceError, match="handle_closed"):
            native.read_descriptor(item)


@windows
def test_host_retains_ancestors_until_worker_releases_root(tmp_path: Path) -> None:
    ancestor = tmp_path / "container"
    root_path = ancestor / "workspace"
    root_path.mkdir(parents=True)
    with (
        native.pin_root(root_path) as host,
        native.open_bound_root(root_path, host.binding) as worker,
        native.pin_relative(worker, ".", directory=True, access="inspect") as inspected,
    ):
        assert inspected.binding == host.binding
        assert native.read_descriptor(inspected).owner
        with pytest.raises(PermissionError):
            root_path.rename(ancestor / "changed")
        with pytest.raises(PermissionError):
            ancestor.rename(tmp_path / "changed")
    ancestor.rename(tmp_path / "released")


@windows
def test_alias_rejected_before_grant(tmp_path: Path) -> None:
    original = tmp_path / "asset"
    original.write_bytes(b"original")
    other = tmp_path / "linked"
    os.link(original, other)
    with native.pin_root(tmp_path) as root:
        with (
            pytest.raises(native.NativeWorkspaceError, match="unsafe_object"),
            native.pin_relative(root, "asset", directory=False, access="maintain"),
        ):
            pytest.fail("two names for a file must not enter maintenance")
        with (
            pytest.raises(native.NativeWorkspaceError, match="object_changed"),
            native.open_bound_root(
                tmp_path, RootBinding(root.binding.volume ^ 1, root.binding.file_id)
            ),
        ):
            pytest.fail("worker must check host-held root identity")


@windows
def test_refuse_directory_link_in_ancestry(tmp_path: Path) -> None:
    original = tmp_path / "directory"
    original.mkdir()
    (original / "data").write_bytes(b"child")
    link = tmp_path / "link"
    try:
        link.symlink_to(original, target_is_directory=True)
    except OSError as error:
        if error.winerror == 1314:
            pytest.skip("OS disabled unprivileged symlink creation")
        raise
    with (
        native.pin_root(tmp_path) as root,
        pytest.raises(native.NativeWorkspaceError, match="unsafe_object"),
        native.pin_relative(root, "link/data", directory=False, access="maintain"),
    ):
        pytest.fail("link traversal must stop before opening the target")


@pytest.mark.skipif(sys.platform == "win32", reason="tests non-Windows result")
def test_unsupported_platform() -> None:
    with pytest.raises(native.NativeWorkspaceError, match="unsupported"):
        native.current_identity()


@windows
@pytest.mark.parametrize(
    ("count_only", "directory", "mask", "accepted"),
    [
        (True, False, 0x20, True),
        (False, False, 0x20, False),
        (True, True, 0x20, False),
        (True, False, 0x80, False),
        (True, False, 0xA0, False),
    ],
)
def test_host_exclusion_preserves_only_count_compatible_file_denies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    count_only: bool,
    directory: bool,
    mask: int,
    accepted: bool,
) -> None:
    actor = native.current_identity().sid
    target = tmp_path / "protected"
    target.mkdir() if directory else target.touch()
    original = native.read_descriptor
    # Simple ACCESS_DENIED_ACE for Everyone.
    ace = (
        bytes.fromhex("01001400")
        + mask.to_bytes(4, "little")
        + bytes.fromhex("010100000000000100000000")
    )

    def descriptor(item: native.PinnedObject) -> native.Descriptor:
        d = original(item)
        return replace(d, entries=(ace, *d.entries)) if item.path == target else d

    monkeypatch.setattr(native, "read_descriptor", descriptor)
    with native.pin_root(tmp_path) as root, ExitStack() as pins:
        if accepted:
            inspection = HostInspection(pins, root, actor, count_only=count_only)
            assert [b.relative_path for b in inspection.branches] == ["protected"]
            inspection.verify()
        else:
            with pytest.raises(native.NativeWorkspaceError, match="unsupported_acl"):
                HostInspection(pins, root, actor, count_only=count_only)
