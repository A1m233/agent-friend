"""Bind the short-lived native coordinator to the launched qualification client."""

from __future__ import annotations

import ctypes
import hashlib
import json
import re
from contextlib import ExitStack
from ctypes import wintypes
from pathlib import Path
from typing import Any

from .broker_modules import BrokerModules, read_modules


def _rows(raw: bytes, ticket: dict[str, Any]) -> list[dict[str, Any]]:
    rows = [json.loads(line) for line in raw.split(b"\n")[:-1]]
    keys = ("schema_version", "request_id", "operation_id", "attempt")
    if any(any(r.get(k) != ticket[k] for k in keys) for r in rows):
        raise ValueError("journal_identity_mismatch")
    return rows


def coordinator_identity(first: dict[str, Any], client: tuple[int, int]) -> tuple[int, int]:
    pid, born = first.get("host_pid"), first.get("host_creation")
    if (
        first.get("kind") != "host_started"
        or type(pid) is not int
        or not 0 < pid < 2**32
        or pid == client[0]
        or type(born) is not int
        or not client[1] < born < 2**64
    ):
        raise ValueError("invalid coordinator identity")
    return pid, born


def _process_handle(pid: int, stack: ExitStack) -> int:
    from workspace_probe.worker import Native, bind, ok

    api = Native()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = bind(
        kernel, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
    )
    handle = open_process(0x101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
    ok(handle)
    stack.callback(api.close, handle)
    return handle


def bind_coordinator(
    pair: tuple[int, int],
    client: tuple[int, int],
    image: Path,
    sid: str,
    system32: Path,
    pins: ExitStack,
) -> tuple[int, dict[str, str]]:
    import psutil
    from agent.session_workspaces.admin_resources import _created

    pid, born = pair
    proc = psutil.Process(pid)
    handle = _process_handle(pid, pins)
    if _created(handle) != born:
        raise ValueError("coordinator PID was reused")
    # read_modules verifies the same creation time, original account, non-elevation,
    # non-restriction, exact parent PID and installed image before enumeration.
    paths = {Path(p) for p in read_modules(pid, born, client[0], image, sid)}
    args = proc.cmdline()
    if (
        len(args) != 3
        or Path(args[0]) != image
        or args[1] != "--workspace-recovery-coordinator"
        or not re.fullmatch("[0-9a-f]{32}", args[2])
    ):
        raise ValueError("unexpected coordinator invocation")
    if image not in paths or any(
        p != image
        and not (p.is_relative_to(system32) or p.is_relative_to(system32.parent / "WinSxS"))
        for p in paths
    ):
        raise ValueError("unexpected coordinator image mappings")
    mapped = {}
    for p in sorted(paths):
        with p.open("rb") as library:
            mapped[str(p)] = hashlib.file_digest(library, "sha256").hexdigest()
    return handle, mapped


class RecoveryProcesses:
    def __init__(
        self,
        facts: dict[str, Any],
        client: tuple[int, int],
        image: Path,
        sid: str,
        system32: Path,
        pins: ExitStack,
    ):
        self.facts, self.client, self.image, self.sid = facts, client, image, sid
        self.system32, self.pins = system32, pins
        self.host = None
        self.handle = None
        self.modules = BrokerModules(facts.setdefault("broker_module_observation", {}))

    def poll(self, journal: Path, ticket, helper: Path) -> None:
        if not journal.is_file():
            return
        with journal.open("rb") as stream:
            raw = stream.read(65536)
        rows = _rows(raw, ticket)
        if not rows:
            return
        pair = coordinator_identity(rows[0], self.client)
        if self.host is None:
            self.handle, mappings = bind_coordinator(
                pair, self.client, self.image, self.sid, self.system32, self.pins
            )
            self.host = pair
            self.facts.update(host_pid=pair[0], host_creation=pair[1], observed_images=mappings)
        elif pair != self.host:
            raise ValueError("coordinator identity changed")
        self.modules.poll(journal, ticket, self.host, helper, self.sid)

    def exit_code(self) -> int | None:
        from workspace_probe.worker import bind, ok

        if self.handle is None:
            return None
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        wait = bind(kernel, "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
        if wait(self.handle, 1000) != 0:
            return None
        code = wintypes.DWORD()
        get = bind(
            kernel,
            "GetExitCodeProcess",
            wintypes.BOOL,
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        )
        ok(get(self.handle, ctypes.byref(code)))
        return code.value
