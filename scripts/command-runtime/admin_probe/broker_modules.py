"""Optional loader observations for this qualification run's unelevated broker only."""

from __future__ import annotations

import ctypes
import json
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any

MAX_MODULES = 256
MAX_SNAPSHOTS = 16


def journal_state(
    raw: bytes, ticket: dict[str, Any], host: tuple[int, int]
) -> tuple[int, int, str] | None:
    # Only complete lines. The final full journal is verified by the scenario separately.
    rows = [json.loads(line) for line in raw.split(b"\n")[:-1]]
    if len(rows) < 2:
        return None
    if any(
        any(
            row.get(k) != ticket[k]
            for k in ("schema_version", "request_id", "operation_id", "attempt")
        )
        for row in rows
    ):
        raise ValueError("journal_identity_mismatch")
    first, broker = rows[:2]
    if (
        first.get("kind") != "host_started"
        or (first.get("host_pid"), first.get("host_creation")) != host
    ):
        raise ValueError("journal_host_mismatch")
    if broker.get("kind") != "broker_started":
        return None
    pid, created = broker.get("broker_pid"), broker.get("broker_creation")
    if (
        type(pid) is not int
        or not 0 < pid <= 0xFFFFFFFF
        or type(created) is not int
        or not 0 < created < 2**64
    ):
        raise ValueError("journal_broker_mismatch")
    phase = next((r["phase"] for r in reversed(rows[2:]) if "phase" in r), "broker_started")
    if phase not in {
        "broker_started",
        "broker_ready",
        "awaiting_elevation",
        "planning",
        "awaiting_confirmation",
        "before_change",
        "changed",
        "finished",
    }:
        raise ValueError("unexpected_phase")
    return pid, created, phase


class ModuleEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("module_id", wintypes.DWORD),
        ("pid", wintypes.DWORD),
        ("global_usage", wintypes.DWORD),
        ("process_usage", wintypes.DWORD),
        ("base", ctypes.c_void_p),
        ("size_bytes", wintypes.DWORD),
        ("module", wintypes.HMODULE),
        ("name", wintypes.WCHAR * 256),
        ("path", wintypes.WCHAR * 260),
    ]


def read_modules(
    pid: int, created: int, parent_pid: int, expected_image: Path, sid: str
) -> set[str]:
    import psutil
    from agent.session_workspaces.admin_resources import _created
    from workspace_probe.worker import Native, bind, ok

    api = Native()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = bind(
        kernel, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
    )
    handle = open_process(0x101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    ok(handle)
    try:
        if _created(handle) != created:
            raise ValueError("broker_pid_reused")
        proc = psutil.Process(pid)
        if proc.ppid() != parent_pid or Path(proc.exe()) != expected_image:
            raise ValueError("broker_image_or_parent_mismatch")
        token = wintypes.HANDLE()
        ok(api.token(handle, 8, ctypes.byref(token)))  # TOKEN_QUERY
        try:
            size = wintypes.DWORD()
            api.tinfo(token, 1, None, 0, ctypes.byref(size))
            if not 0 < size.value <= 64 * 1024:
                raise ValueError("broker_token_unavailable")
            user = ctypes.create_string_buffer(size.value)
            ok(api.tinfo(token, 1, user, len(user), ctypes.byref(size)))
            if api.sid(ctypes.c_void_p.from_buffer(user).value) != sid or api.restricted(token):
                raise ValueError("broker_not_original_user")
            for field in (20, 29):  # TokenElevation, TokenIsAppContainer
                value = wintypes.DWORD()
                ok(
                    api.tinfo(
                        token, field, ctypes.byref(value), ctypes.sizeof(value), ctypes.byref(size)
                    )
                )
                if value.value:
                    raise ValueError("broker_not_ordinary")
        finally:
            api.close(token)
        take = bind(
            kernel, "CreateToolhelp32Snapshot", wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD
        )
        shot = take(0x8 | 0x10, pid)  # SNAPMODULE | SNAPMODULE32, no process memory reads.
        if shot == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            mod = ModuleEntry(size=ctypes.sizeof(ModuleEntry))
            args = (wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(ModuleEntry))
            first, following = (
                bind(kernel, "Module32FirstW", *args),
                bind(kernel, "Module32NextW", *args),
            )
            ok(first(shot, ctypes.byref(mod)))
            paths = set()
            for _ in range(MAX_MODULES):
                if mod.pid != pid or not mod.path:
                    raise ValueError("module_path_unavailable")
                paths.add(mod.path)
                if not following(shot, ctypes.byref(mod)):
                    if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                        raise ctypes.WinError(ctypes.get_last_error())
                    return paths
            raise ValueError("module_limit")
        finally:
            api.close(shot)
    finally:
        api.close(handle)


class BrokerModules:
    def __init__(self, facts: dict[str, Any]):
        self.start = time.monotonic()
        self.due = self.start
        self.last: set[str] | None = None
        self.phase: str | None = None
        self.stopped = False
        self.facts = facts
        facts.update(status="not_observed", attempts=0, gaps=[], snapshots=[])

    def poll(
        self, journal: Path, ticket: dict[str, Any], host: tuple[int, int], image: Path, sid: str
    ) -> None:
        now = time.monotonic()
        if self.stopped or now < self.due:
            return
        self.due = now + (0.1 if now - self.start < 3 else 0.4)
        try:
            if not journal.exists():
                return
            with journal.open("rb") as f:
                raw = f.read(64 * 1024)
            result = journal_state(raw, ticket, host)
            if result is None:
                return
            pid, created, phase = result
            known = self.facts.setdefault("broker", {"pid": pid, "creation": created})
            if known != {"pid": pid, "creation": created}:
                raise ValueError("broker_identity_changed")
            self.facts["attempts"] += 1
            modules = read_modules(pid, created, host[0], image, sid)
            if modules != self.last or phase != self.phase:
                event: dict[str, Any] = {
                    "elapsed_ms": round((now - self.start) * 1000),
                    "phase": phase,
                }
                if self.last is None:
                    event["modules"] = sorted(modules)
                else:
                    event.update(
                        added=sorted(modules - self.last), removed=sorted(self.last - modules)
                    )
                self.facts["snapshots"].append(event)
                self.last, self.phase = modules, phase
            self.facts["status"] = "observed"
            if len(self.facts["snapshots"]) >= MAX_SNAPSHOTS:
                self.facts["snapshot_limit_reached"] = self.stopped = True
        except Exception as error:
            # Observational only. Keep bounded reasons even if the broker is already gone.
            gaps = self.facts["gaps"]
            cause = str(error) if isinstance(error, ValueError) else type(error).__name__
            entry = {"reason": cause[:100], "winerror": getattr(error, "winerror", None)}
            if entry not in gaps and len(gaps) < 8:
                gaps.append(entry)
