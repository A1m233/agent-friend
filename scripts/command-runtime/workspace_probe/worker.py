"""Windows-only qualification worker for a disposable, host-owned test fixture.

This is an independent process under the pinned AF sandbox, not a product recovery
command. Its subjects are synthetic objects created expressly by this probe.
The driver supplies a separate, host-owned, read-only request directory and ensures
there are no concurrent writers or other processes using its new fixture.
"""

from __future__ import annotations

import ctypes as c
import hashlib
import json
import os
import stat
import struct
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as w
from pathlib import Path

PAYLOAD = b"af-workspace-native-probe\n"
READ_CONTROL, WRITE_DAC, DELETE = 0x20000, 0x40000, 0x10000
ATTR, LIST_OR_READ, TRAVERSE = 0x80, 0x1, 0x20
GENERIC_READ_MAPPED = 0x120089
CONTROL_BITS = 0x1000 | 0x0400 | 0x0100  # protected, auto-inherited, auto-inherit-request
P, D, H, B, W = c.c_void_p, w.DWORD, w.HANDLE, w.BOOL, w.WORD


class FileInfo(c.Structure):
    _fields_ = [
        ("attrs", D),
        ("created", w.FILETIME),
        ("accessed", w.FILETIME),
        ("written", w.FILETIME),
        ("volume", D),
        ("size_hi", D),
        ("size_lo", D),
        ("links", D),
        ("index_hi", D),
        ("index_lo", D),
    ]


class FileIdInfo(c.Structure):
    _fields_ = [("volume", c.c_uint64), ("id", c.c_ubyte * 16)]


class AbsoluteDescriptor(c.Structure):
    _fields_ = [
        ("revision", c.c_ubyte),
        ("sbz", c.c_ubyte),
        ("control", W),
        ("owner", P),
        ("group", P),
        ("sacl", P),
        ("dacl", P),
    ]


class SecurityAttributes(c.Structure):
    _fields_ = [("size", D), ("descriptor", P), ("inherit_handle", B)]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def require_bound(actual, expected):
    require(actual == expected, "fixture object identities do not match creation evidence")


def require_plain_allows(entries):
    require(all(ace[0] == 0 for ace in entries), "unexpected ACE type in fixture")


def ok(value):
    if not value:
        raise c.WinError(c.get_last_error())
    return value


def bind(dll, name, ret, *args):
    func = getattr(dll, name)
    func.restype, func.argtypes = ret, args
    return func


class Native:
    def __init__(self):
        k, a, n = (c.WinDLL(lib, use_last_error=True) for lib in ("kernel32", "advapi32", "ntdll"))
        self.open = bind(k, "CreateFileW", H, w.LPCWSTR, D, D, P, D, D, H)
        self.close = bind(k, "CloseHandle", B, H)
        self.info = bind(k, "GetFileInformationByHandle", B, H, c.POINTER(FileInfo))
        self.id_info = bind(k, "GetFileInformationByHandleEx", B, H, c.c_int, P, D)
        self.read = bind(k, "ReadFile", B, H, P, D, c.POINTER(D), P)
        self.free = bind(k, "LocalFree", P, P)
        self.current = bind(k, "GetCurrentProcess", H)
        self.token = bind(a, "OpenProcessToken", B, H, D, c.POINTER(H))
        self.tinfo = bind(a, "GetTokenInformation", B, H, c.c_int, P, D, c.POINTER(D))
        self.restricted = bind(a, "IsTokenRestricted", B, H)
        self.sidtext = bind(a, "ConvertSidToStringSidW", B, P, c.POINTER(P))
        self.sidptr = bind(a, "ConvertStringSidToSidW", B, w.LPCWSTR, c.POINTER(P))
        self.sidlen = bind(a, "GetLengthSid", D, P)
        self.security = bind(
            a, "GetSecurityInfo", D, H, D, D, c.POINTER(P), P, c.POINTER(P), P, c.POINTER(P)
        )
        self.control = bind(a, "GetSecurityDescriptorControl", B, P, c.POINTER(W), c.POINTER(D))
        self.valid_acl = bind(a, "IsValidAcl", B, P)
        self.init_acl = bind(a, "InitializeAcl", B, P, D, D)
        self.add_ace = bind(a, "AddAce", B, P, D, D, P, D)
        self.add_allow = bind(a, "AddAccessAllowedAceEx", B, P, D, D, D, P)
        self.init_sd = bind(a, "InitializeSecurityDescriptor", B, P, D)
        self.set_control = bind(a, "SetSecurityDescriptorControl", B, P, W, W)
        self.set_dacl = bind(a, "SetSecurityDescriptorDacl", B, P, B, P, B)
        self.from_sddl = bind(
            a,
            "ConvertStringSecurityDescriptorToSecurityDescriptorW",
            B,
            w.LPCWSTR,
            D,
            c.POINTER(P),
            P,
        )
        self.set_object = bind(n, "NtSetSecurityObject", c.c_int32, H, D, P)
        self.query_object = bind(n, "NtQuerySecurityObject", c.c_int32, H, D, P, D, c.POINTER(D))
        self.sd_length = bind(a, "GetSecurityDescriptorLength", D, P)
        self.nt_error = bind(n, "RtlNtStatusToDosError", D, c.c_int32)

    def sid(self, ptr):
        value = P()
        ok(self.sidtext(ptr, c.byref(value)))
        try:
            return c.wstring_at(value)
        finally:
            self.free(value)

    def actor(self):
        token, size, elevated = H(), D(), D()
        ok(self.token(self.current(), 0x0008, c.byref(token)))
        try:
            self.tinfo(token, 1, None, 0, c.byref(size))
            require(0 < size.value < 65536, "unexpected token user size")
            user = c.create_string_buffer(size.value)
            ok(self.tinfo(token, 1, user, len(user), c.byref(size)))
            ok(self.tinfo(token, 20, c.byref(elevated), c.sizeof(elevated), c.byref(size)))
            return {
                "sid": self.sid(P.from_buffer(user).value),
                "restricted": bool(self.restricted(token)),
                "elevated": bool(elevated.value),
            }
        finally:
            self.close(token)

    @contextmanager
    def pinned(self, path, rights, directory, *, share=3):
        # No FILE_SHARE_DELETE. Inspect the component itself, including any reparse flag.
        h = self.open(str(path), rights | ATTR, share, None, 3, 0x02000000 | 0x00200000, None)
        if h == P(-1).value:
            error = c.WinError(c.get_last_error())
            error.filename = str(path)
            error.operation = "CreateFileW"
            error.requested_access = rights | ATTR
            error.share = share
            raise error
        try:
            info = FileInfo()
            identity = FileIdInfo()
            try:
                operation = "GetFileInformationByHandle"
                ok(self.info(h, c.byref(info)))
                require(
                    not info.attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT, "reparse point rejected"
                )
                require(
                    bool(info.attrs & stat.FILE_ATTRIBUTE_DIRECTORY) == directory,
                    "object type changed",
                )
                require(directory or info.links == 1, "non-unique file link rejected")
                operation = "GetFileInformationByHandleEx:FileIdInfo"
                ok(self.id_info(h, 18, c.byref(identity), c.sizeof(identity)))
            except OSError as error:
                error.filename, error.operation = str(path), operation
                error.requested_access, error.share = rights | ATTR, share
                raise
            yield h, {"volume": identity.volume, "file_id": bytes(identity.id).hex()}
        finally:
            self.close(h)

    def read_fixed(self, handle, limit):
        buffer, got = c.create_string_buffer(limit + 1), D()
        ok(self.read(handle, buffer, len(buffer), c.byref(got), None))
        require(got.value <= limit, "unexpected file size")
        return buffer.raw[: got.value]

    def raw_parts(self, handle):
        # GetSecurityInfo(SE_FILE_OBJECT) may synthesize inheritance flags based
        # on the current parent. Never write that derived view back as an ACL.
        raw = self.witness_descriptor(handle, "nt")
        _version, _unused, control, owner, group, _sacl, dacl = struct.unpack_from("<BBHIIII", raw)
        require(control & 0x8000 and owner and group and dacl, "self-relative descriptor required")
        require(max(owner, group, dacl) < len(raw), "descriptor offset out of range")
        buffer = c.create_string_buffer(raw)
        owner_sid = self.sid(c.addressof(buffer) + owner)
        group_sid = self.sid(c.addressof(buffer) + group)
        acl_rev, _, size, count, _ = struct.unpack_from("<BBHHH", raw, dacl)
        require(size >= 8 and dacl + size <= len(raw), "invalid raw ACL size")
        entries, pos = [], dacl + 8
        for _ in range(count):
            length = struct.unpack_from("<H", raw, pos + 2)[0]
            require(length >= 4 and pos + length <= dacl + size, "invalid raw ACE size")
            entries.append(raw[pos : pos + length])
            pos += length
        return owner_sid, group_sid, control, acl_rev, entries

    def security_parts(self, handle):
        owner, _group, control, revision, entries = self.raw_parts(handle)
        return owner, control, revision, entries

    def describe(self, handle):
        owner, control, _revision, entries = self.security_parts(handle)
        return {
            "owner": owner,
            "control": control,
            "protected": bool(control & 0x1000),
            "aces_sha256": hashlib.sha256(b"".join(entries)).hexdigest(),
        }

    def safety_snapshot(self, handle):
        owner, group, control, _revision, entries = self.raw_parts(handle)
        return {
            "owner": owner,
            "group": group,
            "control": control,
            "protected": bool(control & 0x1000),
            "aces_sha256": hashlib.sha256(b"".join(entries)).hexdigest(),
        }

    def witness_descriptor(self, handle, source):
        """Read OWNER|GROUP|DACL using one call per snapshot; no security mutation."""
        if source == "nt":
            # Fixture size is bounded. Avoid a separate size-query call so we can
            # distinguish the first observable read after the parent write.
            buffer, used = c.create_string_buffer(128 * 1024), D()
            status = self.query_object(handle, 7, buffer, len(buffer), c.byref(used))
            if status < 0:
                raise c.WinError(self.nt_error(status))
            require(20 <= used.value <= len(buffer), "unexpected native witness descriptor length")
            return buffer.raw[: used.value]
        require(source == "win32", "unknown witness reader")
        sd = P()
        code = self.security(handle, 1, 7, None, None, None, None, c.byref(sd))
        if code:
            raise c.WinError(code)
        try:
            size = self.sd_length(sd)
            require(20 <= size <= 128 * 1024, "unexpected Win32 witness descriptor length")
            return c.string_at(sd, size)
        finally:
            self.free(sd)

    def grant_fixture_access(
        self, handle, host_sid, actor_sid, mask, on_change, *, witness_setup=False
    ):
        owner, control, revision, entries = self.security_parts(handle)
        require(owner == actor_sid, "fixture owner changed")
        host = P()
        ok(self.sidptr(host_sid, c.byref(host)))
        try:
            sid_bytes = c.string_at(host, self.sidlen(host))
            # Only the synthetic fixture's plain allow entries are in scope. Preserve
            # their bytes and order; do not generalize this probe to arbitrary ACLs.
            require_plain_allows(entries)
            require(not witness_setup or mask == ATTR, "only metadata sentinel may be inheritable")
            flags = 3 if witness_setup else 0
            if any(
                ace[1] == flags
                and ace[8:] == sid_bytes
                and struct.unpack_from("<I", ace, 4)[0] & mask == mask
                for ace in entries
            ):
                return False
            new_size = 8 + sum(map(len, entries)) + 8 + len(sid_bytes)
            require(new_size <= 65535, "fixture ACL too large")
            new = c.create_string_buffer(new_size)
            ok(self.init_acl(new, new_size, revision))
            inserted = False
            for ace in entries:
                if not inserted and ace[1] & 0x10:  # place explicit ACE before inherited ACEs
                    ok(self.add_allow(new, revision, flags, mask, host))
                    inserted = True
                ok(self.add_ace(new, revision, 0xFFFFFFFF, c.create_string_buffer(ace), len(ace)))
            if not inserted:
                ok(self.add_allow(new, revision, flags, mask, host))
            ok(self.valid_acl(new))
            descriptor = AbsoluteDescriptor()
            ok(self.init_sd(c.byref(descriptor), 1))
            ok(self.set_dacl(c.byref(descriptor), True, new, bool(control & 8)))
            ok(self.set_control(c.byref(descriptor), CONTROL_BITS, control & CONTROL_BITS))
            # Match the pinned-object pattern in Codex registered_runtime/metadata.rs.
            # SetSecurityInfo can propagate existing inheritable ACEs to descendants.
            status = self.set_object(handle, 4, c.byref(descriptor))
            if status < 0:
                raise c.WinError(self.nt_error(status))
            on_change()  # A failed post-write verification must still report the mutation.
            post_owner, post_control, post_revision, post_entries = self.security_parts(handle)
            new_ace = struct.pack("<BBHI", 0, flags, 8 + len(sid_bytes), mask) + sid_bytes
            index = next((i for i, entry in enumerate(entries) if entry[1] & 0x10), len(entries))
            require(
                post_owner == owner and post_revision == revision and post_control == control,
                "fixture security descriptor identity or control changed",
            )
            require(
                post_entries == [*entries[:index], new_ace, *entries[index:]],
                "fixture DACL differs beyond the one requested host ACE",
            )
            return True
        finally:
            self.free(host)


def local_path(value):
    require(isinstance(value, str), "path must be a string")
    path = Path(value)
    require(
        path.is_absolute()
        and len(path.drive) == 2
        and path.drive[1] == ":"
        and len(path.parts) > 1,
        "local absolute drive path required",
    )
    require(
        all(
            p not in {".", ".."} and ":" not in p and not p.endswith((" ", "."))
            for p in path.parts[1:]
        ),
        "ambiguous path rejected",
    )
    return path


def pin_ancestors(native, stack, path):
    for ancestor in reversed(path.parents):
        stack.enter_context(native.pinned(ancestor, 0, True))


def fixture_binding(root: Path) -> dict[str, dict]:
    """Reopen from the host after maintenance and independently read each file ID."""
    root = local_path(str(root))
    native = Native()
    with ExitStack() as stack:
        pin_ancestors(native, stack, root)
        result = {}
        for name, path, directory in (
            ("root", root, True),
            ("private", root / "private", True),
            ("payload", root / "private" / "payload.bin", False),
        ):
            _, result[name] = stack.enter_context(native.pinned(path, ATTR, directory))
        return result


def expect_refusal(action, reason):
    try:
        action()
    except ValueError as error:
        require(str(error) == reason, f"wrong refusal: {error}")
        return
    raise ValueError(f"expected refusal: {reason}")


def inspect_fixture(native, path, directory):
    with native.pinned(path, READ_CONTROL, directory) as (handle, binding):
        return binding, native.safety_snapshot(handle)


def safety_hardlink(native, root):
    target, second_name = root / "link-witness.bin", root / "link-second-name.bin"
    with ExitStack() as cleanup:
        target.write_bytes(PAYLOAD)
        cleanup.callback(target.unlink)
        baseline = inspect_fixture(native, target, False)
        os.link(target, second_name)
        with ExitStack() as link_cleanup:
            link_cleanup.callback(second_name.unlink)
            expect_refusal(
                lambda: inspect_fixture(native, second_name, False), "non-unique file link rejected"
            )
        require(
            inspect_fixture(native, target, False) == baseline and target.read_bytes() == PAYLOAD,
            "hard-link witness changed",
        )
        return {"status": "passed", "binding": baseline[0], "descriptor_unchanged": True}


def safety_reparse(native, root):
    target, link = root / "reparse-witness", root / "reparse-directory-link"
    with ExitStack() as cleanup:
        target.mkdir()
        cleanup.callback(target.rmdir)
        baseline = inspect_fixture(native, target, True)
        try:
            os.symlink(target, link, target_is_directory=True)
        except OSError as error:
            if error.winerror not in (5, 50, 1314):
                raise
            return {
                "status": "unverified",
                "stage": "create_directory_symlink",
                "winerror": error.winerror,
            }
        cleanup.callback(link.unlink)
        expect_refusal(lambda: inspect_fixture(native, link, True), "reparse point rejected")
        require(
            inspect_fixture(native, target, True) == baseline, "directory-link witness was changed"
        )
        return {"status": "passed", "kind": "directory_symlink", "descriptor_unchanged": True}


def safety_replacement(native, root):
    # Sequential replacement is deliberately distinct from the concurrent-writer gate.
    facts = {}
    for label, directory in (("root", True), ("file", False)):
        subject = root / ("replace-directory" if directory else "replace-file.bin")
        original = subject.with_name(subject.name + "-original")
        if directory:
            subject.mkdir()
        else:
            subject.write_bytes(PAYLOAD)
        try:
            original_id, _ = inspect_fixture(native, subject, directory)
            subject.rename(original)
            if directory:
                subject.mkdir()
            else:
                subject.write_bytes(PAYLOAD)
            new_id, before = inspect_fixture(native, subject, directory)
            require(
                new_id["volume"] == original_id["volume"] and new_id != original_id,
                "non-discriminating identity fixture",
            )
            expect_refusal(
                lambda new_id=new_id, original_id=original_id: require_bound(new_id, original_id),
                "fixture object identities do not match creation evidence",
            )
            require(
                inspect_fixture(native, subject, directory) == (new_id, before),
                "replacement changed on refusal",
            )
            facts[label] = {"original": original_id, "replacement": new_id}
        finally:
            for candidate in (subject, original):
                if candidate.exists():
                    candidate.rmdir() if directory else candidate.unlink()
    return {"status": "passed", "mode": "sequential", "bindings": facts}


def witness_facts(raw, host_sid, actor_sid):
    """Expose ACE bytes in order with each variable SID replaced by a stable label."""
    revision, _, control, owner, group, _, dacl = struct.unpack_from("<BBHIIII", raw)
    require(
        revision == 1 and control & 0x8000 and dacl >= 20, "expected self-relative witness DACL"
    )

    def trustee(data, pos):
        require(pos >= 0 and pos + 8 <= len(data), "truncated witness SID")
        ver, count = data[pos : pos + 2]
        length = 8 + count * 4
        require(ver == 1 and count <= 15 and pos + length <= len(data), "invalid witness SID")
        sid = f"S-{ver}-{int.from_bytes(data[pos + 2 : pos + 8], 'big')}"
        for rid in struct.unpack_from(f"<{count}I", data, pos + 8):
            sid += f"-{rid}"
        label = {
            host_sid: "HOST",
            actor_sid: "ACTOR",
            "S-1-3-4": "OWNER_RIGHTS",
            "S-1-5-18": "SYSTEM",
            "S-1-5-32-544": "ADMINISTRATORS",
        }.get(sid)
        return label or "SID#" + hashlib.sha256(data[pos : pos + length]).hexdigest()[:16], length

    acl_rev, _, size, count, _ = struct.unpack_from("<BBHHH", raw, dacl)
    require(dacl + size <= len(raw) and size >= 8, "invalid witness ACL extent")
    pos, entries, aces = dacl + 8, [], []
    for _ in range(count):
        kind, flags, length = struct.unpack_from("<BBH", raw, pos)
        require(length >= 4 and pos + length <= dacl + size, "invalid witness ACE extent")
        ace = raw[pos : pos + length]
        entries.append(ace)
        if kind in (0, 1):
            label, sidlen = trustee(ace, 8)
            aces.append(f"{ace[:8].hex()}<{label}>{ace[8 + sidlen :].hex()}")
        else:
            aces.append(
                f"type={kind},flags={flags},length={length},sha256={hashlib.sha256(ace).hexdigest()}"
            )
        pos += length
    return {
        "owner": trustee(raw, owner)[0] if owner else None,
        "group": trustee(raw, group)[0] if group else None,
        "control": control,
        "acl_revision": acl_rev,
        "ace_bytes_sid_redacted": aces,
        "aces_sha256": hashlib.sha256(b"".join(entries)).hexdigest(),
    }


def safety_propagation(native, root, host_sid, actor_sid, evidence):
    parent = root / "nonpropagation-parent"
    child = parent / "existing-witness.bin"
    with ExitStack() as cleanup:
        parent.mkdir(mode=0o700)
        cleanup.callback(parent.rmdir)
        child.write_bytes(PAYLOAD)
        cleanup.callback(child.unlink)
        child_id, witness = inspect_fixture(native, child, False)
        require(not witness["protected"], "protected witness cannot detect inheritance propagation")
        states, samples = evidence["states"], evidence["samples"]

        def observe(label, handle, identity, source):
            state = witness_facts(native.witness_descriptor(handle, source), host_sid, actor_sid)
            state["identity"] = identity
            if state not in states:
                states.append(state)
            samples[label] = states.index(state)

        # An observation handle with all shares preserves the original check's
        # ability to reopen the file, without denying another operation delete access.
        with (
            native.pinned(child, READ_CONTROL, False, share=7) as (observed, kept_id),
            native.pinned(parent, READ_CONTROL | WRITE_DAC, True) as (selected, parent_id),
        ):
            require(kept_id == child_id, "witness identity changed before parent write")

            def observations(phase):
                for reader, suffix in (
                    ("nt", "nt_first"),
                    ("win32", "win32"),
                    ("nt", "nt_after_win32"),
                ):
                    observe(f"{phase}:held:{suffix}", observed, kept_id, reader)

            def reopened(phase):
                with native.pinned(child, READ_CONTROL, False) as (fresh, fresh_id):
                    observe(f"{phase}:reopened:nt_first", fresh, fresh_id, "nt")
                    observe(f"{phase}:reopened:win32", fresh, fresh_id, "win32")

            observations("before_sentinel")
            reopened("before_sentinel")
            observe("parent:before_sentinel:nt", selected, parent_id, "nt")
            # Make a difference that a propagating setter would expose on the
            # unprotected witness. Never alter that witness during either write.
            require(
                native.grant_fixture_access(
                    selected,
                    host_sid,
                    actor_sid,
                    ATTR,
                    lambda: observations("sentinel_write_returned"),
                    witness_setup=True,
                ),
                "inheritable sentinel already present",
            )
            reopened("after_sentinel")
            observe("parent:after_sentinel:nt", selected, parent_id, "nt")

            def changed_fields(old, new):
                return [k for k in old if old.get(k) != new.get(k)]

            after_id, snapshot = inspect_fixture(native, child, False)
            evidence["setup_gate_changed_fields"] = changed_fields(witness, snapshot)
            if after_id != child_id:
                evidence["setup_gate_changed_fields"].append("identity")
            require((after_id, snapshot) == (child_id, witness), "sentinel propagated during setup")
            before = native.safety_snapshot(selected)
            require(
                native.grant_fixture_access(
                    selected,
                    host_sid,
                    actor_sid,
                    GENERIC_READ_MAPPED | TRAVERSE,
                    lambda: observations("normal_write_returned"),
                ),
                "selected directory already had requested permission",
            )
            reopened("after_normal_write")
            observe("parent:after_normal_write:nt", selected, parent_id, "nt")
            after = native.safety_snapshot(selected)
            require(
                all(before[k] == after[k] for k in ("owner", "group", "control")),
                "unrelated descriptor fields changed",
            )
            require(before["aces_sha256"] != after["aces_sha256"], "selected DACL did not change")
        require(
            inspect_fixture(native, child, False) == (child_id, witness)
            and child.read_bytes() == PAYLOAD,
            "unselected child changed after selected parent mutation",
        )
        return {
            "status": "passed",
            "parent_before": before,
            "parent_after": after,
            "unprotected_witness": witness,
            "witness_unchanged": True,
        }


def safety_deny(native, root, host_sid):
    # Establish a harmless explicit denial as the initial descriptor of a NEW,
    # empty synthetic object. Only inspect it thereafter, never override a deny.
    path = root / "explicit-deny-witness.bin"
    sd = P()
    ok(
        native.from_sddl(
            f"D:P(D;;0x1;;;{host_sid})(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)", 1, c.byref(sd), None
        )
    )
    try:
        attributes = SecurityAttributes(c.sizeof(SecurityAttributes), sd, False)
        handle = native.open(str(path), ATTR, 3, c.byref(attributes), 1, 0x80, None)  # CREATE_NEW
        if handle == P(-1).value:
            raise c.WinError(c.get_last_error())
        native.close(handle)
    finally:
        native.free(sd)
    try:
        with native.pinned(path, READ_CONTROL, False) as (handle, _):
            before = native.safety_snapshot(handle)
            entries = native.security_parts(handle)[3]
            require(
                any(ace[0] == 1 and ace[1] == 0 for ace in entries),
                "initial explicit denial absent",
            )
            expect_refusal(lambda: require_plain_allows(entries), "unexpected ACE type in fixture")
            require(native.safety_snapshot(handle) == before, "explicit-deny descriptor changed")
        return {
            "status": "passed",
            "refusal": "explicit_deny",
            "descriptor": before,
            "unchanged": True,
        }
    finally:
        path.unlink()


def qualify_safety(native, root, host_sid, actor_sid, report):
    require(not any(root.iterdir()), "safety action requires its own empty fixture")
    tests = report["tests"] = {}
    evidence = {"states": [], "samples": {}}
    for name, check in (
        ("hardlink", lambda: safety_hardlink(native, root)),
        ("reparse", lambda: safety_reparse(native, root)),
        ("replacement", lambda: safety_replacement(native, root)),
        ("no_propagation", lambda: safety_propagation(native, root, host_sid, actor_sid, evidence)),
        ("deny", lambda: safety_deny(native, root, host_sid)),
    ):
        report["stage"] = "qualify_safety:" + name
        try:
            tests[name] = check()
        except (ValueError, OSError) as error:
            tests[name] = {
                "status": "failed",
                "error": str(error),
                "winerror": getattr(error, "winerror", None),
            }
        if name == "no_propagation":
            tests[name]["evidence"] = evidence
    require(not any(root.iterdir()), "synthetic cleanup incomplete")
    require(
        all(v["status"] == "passed" for v in tests.values()),
        "native safety scenarios not all verified",
    )


def run(action, request_name, report):
    native = Native()
    actor = report["actor"] = native.actor()
    require(actor["restricted"] and not actor["elevated"], "restricted non-admin worker required")
    require(
        action in {"create", "grant_read", "grant_delete", "qualify_safety"},
        "unknown fixture action",
    )
    with ExitStack() as stack:
        report["stage"] = "request_anchor"
        request_path = local_path(request_name)
        require(
            request_path.name == f"{action}.json"
            and request_path.parent.name == "requests"
            and request_path.parent.parent.name.startswith("af-workspace-qualification-"),
            "unexpected request layout",
        )
        _, requests_id = stack.enter_context(native.pinned(request_path.parent, 0, True))
        report["stage"] = "request_handle"
        req_file, _ = stack.enter_context(
            native.pinned(request_path, READ_CONTROL | LIST_OR_READ, False, share=1)
        )
        report["stage"] = "request_owner"
        req_owner, *_ = native.security_parts(req_file)
        report["stage"] = "request_read"
        request = json.loads(native.read_fixed(req_file, 64 * 1024))
        root, host_sid = local_path(request["root"]), request["host_sid"]
        require(
            request_path != root and not request_path.is_relative_to(root),
            "request inside writable fixture",
        )
        require(
            root.name == "workspace"
            and root.parent.name.startswith("af-workspace-qualification-")
            and request_path == root.parent / "requests" / f"{action}.json",
            "unexpected probe layout",
        )
        require(
            req_owner == host_sid and host_sid != actor["sid"] and host_sid.startswith("S-1-5-21-"),
            "request must be owned by the distinct host user",
        )
        report["root"] = str(root)
        # In host-held mode, the host pins and retains every ancestor above the
        # two authorized roots until the workers exit. The worker does not need
        # FILE_READ_ATTRIBUTES on the host's profile or private temp directory.
        anchors = request.get("anchor_ids")
        if anchors is None:
            report["stage"] = "request_ancestor"
            pin_ancestors(native, stack, request_path)
            report["stage"] = "root_ancestor"
            pin_ancestors(native, stack, root)
        else:
            require(
                set(anchors) == {"requests", "workspace"} and anchors["requests"] == requests_id,
                "host-pinned request root identity mismatch",
            )
        report["stage"] = "open_root"
        root_h, root_id = stack.enter_context(native.pinned(root, READ_CONTROL, True))
        if anchors is not None:
            require(root_id == anchors["workspace"], "host-pinned workspace identity mismatch")
        report["stage"] = "root_owner"
        root_sd = native.describe(root_h)
        require(root_sd["owner"] == host_sid, "fixture root must be owned by request owner")
        if action == "qualify_safety":
            require(anchors is not None, "safety action requires host-bound independent roots")
            qualify_safety(native, root, host_sid, actor["sid"], report)
            report["stage"], report["ok"] = "complete", True
            return
        private, payload = root / "private", root / "private" / "payload.bin"
        if action == "create":
            report["stage"] = "create_fixture"
            require(not any(root.iterdir()), "fixture root is not empty")
            staging = Path(tempfile.mkdtemp(prefix="probe-staging-", dir=root))
            report["staging"] = str(staging)
            candidate = staging / "artifact"
            candidate.mkdir()
            (candidate / "payload.bin").write_bytes(PAYLOAD)
            report["stage"] = "bind_before_move"
            with (
                native.pinned(candidate, ATTR, True) as (_, dir_id),
                native.pinned(candidate / "payload.bin", ATTR, False) as (_, file_id),
            ):
                report["pre_move"] = {"private": dir_id, "payload": file_id}
            report["stage"] = "move_fixture"
            candidate.rename(private)
            staging.rmdir()
        else:
            expected = request["expected"]
            require(root_id == expected["root"], "fixture root identity mismatch")
        require(
            {p.name for p in root.iterdir()} == {"private"}, "unexpected entries in fixture root"
        )
        report["stage"] = "open_private"
        access = READ_CONTROL | (WRITE_DAC if action != "create" else 0)
        dir_h, dir_id = stack.enter_context(native.pinned(private, access | LIST_OR_READ, True))
        require(
            {p.name for p in private.iterdir()} == {"payload.bin"},
            "unexpected contents of private fixture",
        )
        report["stage"] = "open_payload"
        file_h, file_id = stack.enter_context(
            native.pinned(payload, access | LIST_OR_READ, False, share=1)
        )
        binding = {"root": root_id, "private": dir_id, "payload": file_id}
        report["binding"] = binding
        require(
            all(v["volume"] == root_id["volume"] for v in binding.values()), "cross-volume fixture"
        )
        if action == "create":
            require(
                report["pre_move"] == {"private": dir_id, "payload": file_id},
                "fixture replaced during move",
            )
        require(native.read_fixed(file_h, len(PAYLOAD)) == PAYLOAD, "unexpected fixture payload")
        before = report["before"] = {
            "root": root_sd,
            "private": native.describe(dir_h),
            "payload": native.describe(file_h),
        }
        require(
            all(before[k]["owner"] == actor["sid"] for k in ("private", "payload")),
            "unexpected fixture owner",
        )
        if action != "create":
            require_bound(binding, expected)
            changes = report["changed"] = []
            for name, handle, mask in (
                ("private", dir_h, GENERIC_READ_MAPPED | TRAVERSE),
                ("payload", file_h, GENERIC_READ_MAPPED),
            ):
                report["stage"] = f"{action}:{name}"
                native.grant_fixture_access(
                    handle,
                    host_sid,
                    actor["sid"],
                    DELETE if action == "grant_delete" else mask,
                    lambda name=name: changes.append(name),
                )
            report["after"] = {
                "private": native.describe(dir_h),
                "payload": native.describe(file_h),
            }
        report["stage"], report["ok"] = "complete", True


def main(argv):
    report = {"ok": False, "action": argv[0] if argv else None, "stage": "startup"}
    try:
        require(
            os.name == "nt" and len(argv) == 2, "expected Windows worker action and request path"
        )
        run(argv[0], argv[1], report)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, struct.error) as err:
        report.update(
            error=type(err).__name__, message=str(err), winerror=getattr(err, "winerror", None)
        )
        for key in ("filename", "operation", "requested_access", "share"):
            if (detail := getattr(err, key, None)) is not None:
                report[key] = detail
    report["status"] = "ok" if report["ok"] else "failed"
    print(json.dumps(report, ensure_ascii=True, separators=(",", ":")), flush=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
