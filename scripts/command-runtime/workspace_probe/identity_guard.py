"""Windows-only, one-shot installer-smoke sandbox identity guard.

Only for a separately authorized, same-machine desktop qualification. No account setup,
elevation, credential decoding, payload hashing, arbitrary home or recursive cleanup.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import time
from contextlib import ExitStack
from ctypes import wintypes
from pathlib import Path
from typing import Any

from .worker import (
    DELETE,
    LIST_OR_READ,
    READ_CONTROL,
    WRITE_DAC,
    FileInfo,
    Native,
    bind,
    ok,
    require,
)

FILES = (".sandbox/setup_marker.json", ".sandbox-secrets/sandbox_users.json")
HOME = Path("command-runtime/codex-home")


def _digest(metadata: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _actors(api: Native) -> tuple[str, Any]:
    import win32net
    import win32security as ws

    actor = api.actor()
    require(not actor["restricted"] and not actor["elevated"], "ordinary account required")
    sid = actor["sid"]
    group, _, kind = ws.LookupAccountName(None, "CodexSandboxUsers")
    require(kind == ws.SidTypeAlias, "local sandbox group missing")
    rows, total, resume = win32net.NetLocalGroupGetMembers(None, "CodexSandboxUsers", 0)
    members = {ws.ConvertSidToStringSid(row["sid"]) for row in rows}
    require(not resume and len(members) == total and sid not in members, "unexpected group")
    for name in ("CodexSandboxOnline", "CodexSandboxOffline"):
        account, _, kind = ws.LookupAccountName(None, name)
        require(
            kind == ws.SidTypeUser and ws.ConvertSidToStringSid(account) in members,
            "account mismatch",
        )
    return sid, group


def _acl(
    handle: int, sid: str, *, mode: str = "file", group: Any = None, seal: bool = False
) -> None:
    """Set security only on a handle to a fresh test object, then verify the exact descriptor."""
    import win32security as ws

    flags = 0 if mode == "file" else 3
    acl = ws.ACL()
    if mode == "secrets":
        acl.AddAccessDeniedAceEx(ws.ACL_REVISION, flags, 0x1301BF, group)
    trusted = (sid, "S-1-5-18", "S-1-5-32-544")
    for who in trusted:
        acl.AddAccessAllowedAceEx(ws.ACL_REVISION, flags, 0x1F01FF, ws.ConvertStringSidToSid(who))
    if mode in {"work", "bin"}:
        acl.AddAccessAllowedAceEx(
            ws.ACL_REVISION, flags, 0x1301BF if mode == "work" else 0x1200A9, group
        )
    if seal:
        ws.SetSecurityInfo(
            handle,
            ws.SE_FILE_OBJECT,
            ws.DACL_SECURITY_INFORMATION | ws.PROTECTED_DACL_SECURITY_INFORMATION,
            None,
            None,
            acl,
            None,
        )
    sd = ws.GetSecurityInfo(
        handle, ws.SE_FILE_OBJECT, ws.OWNER_SECURITY_INFORMATION | ws.DACL_SECURITY_INFORMATION
    )
    require(ws.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner()) == sid, "unexpected owner")
    actual = sd.GetSecurityDescriptorDacl()
    require(
        sd.GetSecurityDescriptorControl()[0] & 0x1000 and actual is not None, "unprotected copy"
    )
    require(actual.GetAceCount() == acl.GetAceCount(), "unexpected grant")
    if mode == "bin" and not seal:
        # At cleanup Codex 0.147.0 may have applied lock_sandbox_bin_dir. Its four
        # ordinary allow ACEs retain sandbox RX and narrow all three trusted roles to Modify.
        masks = {}
        for index in range(actual.GetAceCount()):
            ace = actual.GetAce(index)
            require(
                len(ace) == 3 and ace[0] == (ws.ACCESS_ALLOWED_ACE_TYPE, flags), "grant changed"
            )
            masks[ws.ConvertSidToStringSid(ace[2])] = ace[1]
        group_sid = ws.ConvertSidToStringSid(group)
        require(
            any(
                masks == (dict.fromkeys(trusted, mask) | {group_sid: 0x1200A9})
                for mask in (0x1F01FF, 0x1301BF)
            ),
            "grant changed",
        )
        return
    for index in range(acl.GetAceCount()):
        a, b = acl.GetAce(index), actual.GetAce(index)
        require(
            a[:2] == b[:2] and ws.ConvertSidToStringSid(a[2]) == ws.ConvertSidToStringSid(b[2]),
            "grant changed",
        )


def _metadata(api: Native, handle: int, binding: dict[str, Any]) -> dict[str, Any]:
    info = FileInfo()
    ok(api.info(handle, ctypes.byref(info)))
    require(info.links == 1, "unexpected hard link")
    return {
        **binding,
        "bytes": info.size_hi << 32 | info.size_lo,
        "mtime": info.written.dwHighDateTime << 32 | info.written.dwLowDateTime,
    }


def _share_probe(api: Native, path: Path) -> None:
    for access in (2, DELETE):
        try:
            with api.pinned(path, access, False, share=7):
                raise ValueError("file write/delete protection missing")
        except OSError as error:
            if error.winerror != 32:
                raise


def _private_copy(
    api: Native, stack: ExitStack, source: Path, target: Path, sid: str, original: dict[str, Any]
) -> dict[str, Any]:
    # The destination parent is still private. Only after *both* files are sealed
    # do we grant the sandbox its normal working-directory access.
    copy = bind(
        ctypes.WinDLL("kernel32", use_last_error=True),
        "CopyFileW",
        wintypes.BOOL,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.BOOL,
    )
    ok(copy(str(source), str(target), True))
    handle, identity = stack.enter_context(
        api.pinned(target, READ_CONTROL | WRITE_DAC | LIST_OR_READ, False, share=1)
    )
    _acl(handle, sid, seal=True)
    current = _metadata(api, handle, identity)
    require(
        current["bytes"] == original["bytes"] and current["file_id"] != original["file_id"],
        "copy mismatch",
    )
    _share_probe(api, target)
    return current


def _remove(api: Native, root: Path, sid: str, expected: dict[str, dict[str, Any]]) -> None:
    """Validate every DELETE handle before disposing any. No path-based delete."""
    require(set(expected) <= set(FILES), "unexpected removal target")
    with ExitStack() as handles:
        verified = []
        for rel, record in expected.items():
            handle, binding = handles.enter_context(
                api.pinned(root / rel, DELETE | READ_CONTROL, False, share=0)
            )
            require(_metadata(api, handle, binding) == record, "copy changed")
            _acl(handle, sid)
            verified.append(handle)
        for handle in verified:
            _dispose(handle)
    for rel in expected:
        require(not os.path.lexists(root / rel), "removal not verified")


def _dispose(handle: int) -> None:
    set_info = bind(
        ctypes.WinDLL("kernel32", use_last_error=True),
        "SetFileInformationByHandle",
        wintypes.BOOL,
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    )
    flags = wintypes.DWORD(0x01 | 0x10)  # FileDispositionInfoEx, ignore read-only bit.
    ok(set_info(handle, 21, ctypes.byref(flags), ctypes.sizeof(flags)))


class _Consumers:
    """Remember observed descendants even if their original parent has already exited."""

    def __init__(self, install: Path, data: Path) -> None:
        self.roots = (install, data)
        self.observed: set[Any] = set()

    def busy(self) -> bool:
        import psutil
        from install_contract import INSTALLER_SMOKE_PROFILE as profile

        for proc in psutil.process_iter(["name"]):
            try:
                image = proc.exe()
                if image and any(Path(image).is_relative_to(root) for root in self.roots):
                    self.observed.add(proc)
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                if (proc.info["name"] or "").casefold() in {
                    f"{profile.main_binary_name}.exe",
                    "agent-friend-workspace-maintenance.exe",
                }:
                    return True
        self.observed = {p for p in self.observed if p.is_running()}
        for proc in tuple(self.observed):
            try:
                self.observed.update(proc.children(recursive=True))
            except psutil.NoSuchProcess:
                continue
        if self.observed:
            return True
        return any(
            row.status == psutil.CONN_LISTEN
            and row.laddr.port in {profile.bridge_port, profile.voice_port}
            for row in psutil.net_connections(kind="tcp")
        )


def _hold(consumer: _Consumers, plan: str) -> None:
    import psutil
    import win32api
    import win32event

    event = win32event.CreateEvent(None, False, False, _event_name(plan))
    require(win32api.GetLastError() != 183, "cleanup event exists")
    print(json.dumps({"status": "guarded", "plan": plan, "shareChecks": 8}), flush=True)
    while True:
        try:
            requested = win32event.WaitForSingleObject(event, 500) == win32event.WAIT_OBJECT_0
            busy = consumer.busy()
            if requested:
                if not busy:
                    return
                print('{"status":"cleanup_rejected_consumers_active"}', flush=True)
        except (KeyboardInterrupt, OSError, psutil.Error):
            # No time-based unlock. The operator must settle consumers first.
            print('{"status":"guard_retained"}', flush=True)
            time.sleep(1)


def _event_name(plan: str) -> str:
    require(re.fullmatch("[0-9a-f]{64}", plan), "invalid plan")
    return "Local\\AFInstallerSmokeGuard-" + plan


def _check_plan(approved: str, observed: str, target: Path) -> None:
    require(approved == observed, "authorization does not match this candidate or source identity")
    require(not os.path.lexists(target), "installer-smoke home must be new")


def _recover_copies(
    api: Native, receipt: Path, target: Path, plan: str, pins: dict[Path, Any]
) -> dict[str, Any]:
    """An interrupt can leave just one copy or an unlink pending. Never adopt an unknown file."""

    def read(name: str) -> dict[str, Any]:
        with api.pinned(receipt / name, LIST_OR_READ, False, share=1) as (handle, _):
            item = json.loads(api.read_fixed(handle, 4096))
        require(isinstance(item, dict), "invalid receipt")
        return item

    started = read("started.json")
    require(
        started.get("plan") == plan
        and started.get("directories")
        == {str(p.relative_to(target)): binding for p, (_, binding) in pins.items()},
        "directory identity changed",
    )
    require(not os.path.lexists(receipt / "closed.json"), "already closed")
    expected = {}
    for index, rel in enumerate(FILES):
        if not os.path.lexists(target / rel):
            continue
        require(read(f"copy-{index}-intent.json") == {"file": rel}, "invalid copy intent")
        # A crash after CopyFileW but before the identity receipt is ambiguous.
        # Refuse automatic disposal even when the path and size look plausible.
        expected[rel] = read(f"copy-{index}.json")
    return expected


def _run(args: argparse.Namespace) -> None:
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    import win32event
    from admin_probe.bootstrap import PROFILE, REPO, candidate
    from admin_probe.scenario import write_new
    from agent.command_runtime.lifecycle.windows import maintenance_mutex, protect_directory
    from agent.session_workspaces import native
    from install_contract import PRODUCTION_PROFILE
    from paths import resolve_package_roots
    from windows_shell_paths import shell_folder

    if args.case == "cleanup":
        event = win32event.OpenEvent(2, False, _event_name(args.approved_plan))
        win32event.SetEvent(event)
        print('{"status":"cleanup_requested"}')
        return

    api = Native()
    sid, group = _actors(api)
    report = args.smoke_build_report.absolute()
    reports = resolve_package_roots(REPO).work_root / "installer-smoke-reports"
    require(
        report.parent == reports and re.fullmatch(r"build-[A-Za-z0-9_-]+\.json", report.name),
        "unexpected report",
    )
    with ExitStack() as stack:
        report_root = stack.enter_context(native.pin_root(reports))
        stack.enter_context(
            native.pin_relative(report_root, report.name, directory=False, access="attest")
        )
        facts: dict[str, Any] = {}
        image, data = stack.enter_context(
            candidate(report, args.release_sha256, facts, native=api, host_sid=sid)
        )
        roaming = shell_folder(26)
        source = roaming / PRODUCTION_PROFILE.data_namespace / HOME
        target = data / HOME
        require(
            data == roaming / PROFILE.data_namespace and not source.is_relative_to(data),
            "profile redirected",
        )
        consumer = _Consumers(image.parent, data)
        require(not consumer.busy(), "installer-smoke consumers still running")
        if args.case != "plan":
            stack.enter_context(maintenance_mutex())
        original: dict[str, Any] = {}
        parents: dict[str, Any] = {}
        for leaf in (data, *((source / rel).parent for rel in FILES)):
            for path in (*reversed(leaf.parents), leaf):
                if str(path) not in parents:
                    _, parents[str(path)] = stack.enter_context(api.pinned(path, 0x20, True))
        for rel in FILES:
            handle, binding = stack.enter_context(
                api.pinned(source / rel, LIST_OR_READ, False, share=1)
            )
            original[rel] = _metadata(api, handle, binding)
        plan = _digest(
            {
                "build": facts["build_id"],
                "release": args.release_sha256,
                "shell": facts["shell_sha256"],
                "files": original,
                "parents": parents,
                "sid": sid,
            }
        )
        if args.case == "plan":
            _check_plan(plan, plan, target)
            print(
                json.dumps(
                    {"status": "plan", "build": facts["build_id"], "plan": plan, "files": FILES}
                )
            )
            return
        recover = args.case == "reconcile"
        if recover:
            require(args.approved_plan == plan and os.path.lexists(target), "unknown guard scope")
        else:
            _check_plan(args.approved_plan, plan, target)
        for rel in FILES:
            _share_probe(api, source / rel)
        if not recover:
            protect_directory(target.parent)
        parent = stack.enter_context(native.pin_root(target.parent))
        # Exclusive creation prevents an earlier, interrupted attempt from being adopted.
        if not recover:
            target.mkdir()
        stack.enter_context(native.pin_root(target))
        folders = {
            target: "home",
            target / ".sandbox": "work",
            target / ".sandbox-secrets": "secrets",
            target / ".sandbox-bin": "bin",
        }
        pins = {}
        for path in folders:
            if not recover and path != target:
                path.mkdir()
            rights = READ_CONTROL | 0x20 | (0 if recover else WRITE_DAC)
            h, binding = stack.enter_context(api.pinned(path, rights, True))
            if not recover:
                _acl(h, sid, mode="home", seal=True)
            pins[path] = h, binding
        receipt = target.parent / ("qualification-" + plan)
        if not recover:
            receipt.mkdir()
        h, receipt_binding = stack.enter_context(api.pinned(receipt, rights, True))
        _acl(h, sid, mode="home", seal=not recover)
        journal_pins = pins | {
            target / "@parent": (
                None,
                {"volume": parent.binding.volume, "file_id": parent.binding.file_id},
            ),
            target / "@receipt": (h, receipt_binding),
        }
        copies: dict[str, Any] = {}
        with ExitStack() as held:
            if recover:
                copies = _recover_copies(api, receipt, target, plan, journal_pins)
            else:
                write_new(
                    receipt / "started.json",
                    {
                        "plan": plan,
                        "build": facts["build_id"],
                        "directories": {
                            str(p.relative_to(target)): b for p, (_, b) in journal_pins.items()
                        },
                    },
                )
                for index, rel in enumerate(FILES):
                    write_new(receipt / f"copy-{index}-intent.json", {"file": rel})
                    copies[rel] = _private_copy(
                        api, held, source / rel, target / rel, sid, original[rel]
                    )
                    write_new(receipt / f"copy-{index}.json", copies[rel])
                for path, mode in folders.items():
                    if path != target:
                        _acl(pins[path][0], sid, mode=mode, group=group, seal=True)
                require(not consumer.busy(), "consumer appeared before guard readiness")
                write_new(receipt / "ready.json", {"pid": os.getpid(), "shareChecks": 8})
                _hold(consumer, plan)
            for path, mode in folders.items():
                try:
                    _acl(pins[path][0], sid, mode=mode, group=group)
                except ValueError:
                    if not recover or os.path.lexists(receipt / "ready.json"):
                        raise
                    # Recovered a private directory before the sandbox grants were published.
                    _acl(pins[path][0], sid, mode="home")
            require(not consumer.busy(), "consumer appeared during cleanup")
        _remove(api, target, sid, copies)
        for rel in FILES:
            handle, binding = stack.enter_context(
                api.pinned(source / rel, LIST_OR_READ, False, share=1)
            )
            require(_metadata(api, handle, binding) == original[rel], "source identity changed")
        write_new(
            receipt / "closed.json", {"removed": list(copies), "sourceMetadataUnchanged": True}
        )
    print(
        json.dumps({"status": "cleaned", "removed": len(copies), "sourceMetadataUnchanged": True})
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="command-runtime workspace-identity-guard")
    parser.add_argument("--case", choices=("plan", "hold", "cleanup", "reconcile"), default="plan")
    parser.add_argument("--smoke-build-report", type=Path)
    parser.add_argument("--release-sha256")
    parser.add_argument(
        "--approved-plan", help="Only after explicit permission for this exact one-shot copy"
    )
    parser.add_argument(
        "--consumers-closed",
        action="store_true",
        help="Operator verified the test process tree and local providers have exited",
    )
    args = parser.parse_args(argv)
    if args.case != "cleanup" and not (args.smoke_build_report and args.release_sha256):
        parser.error(
            "a standard build report and independently retained release digest are required"
        )
    if (args.case != "plan") != bool(args.approved_plan):
        parser.error("hold, cleanup and reconcile require --approved-plan")
    if (args.case in {"cleanup", "reconcile"}) != args.consumers_closed:
        parser.error("only cleanup and reconcile require --consumers-closed")
    if os.name != "nt":
        print('{"status":"not_applicable"}')
        return 0
    try:
        _run(args)
    except Exception as error:
        # Never serialize exceptions, paths, command lines, source bytes or credential digests.
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "errorType": type(error).__name__,
                    "winerror": getattr(error, "winerror", None),
                }
            )
        )
        return 1
    return 0
