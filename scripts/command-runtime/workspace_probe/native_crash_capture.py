"""Collect a second-chance exception from a single guard-owned x64 doctor child."""

from __future__ import annotations

import ctypes as c
import json
import os
import subprocess
from pathlib import Path
from typing import Any, BinaryIO

from .worker import B, D, H, P, bind, ok, require

DEBUG_ONLY_THIS_PROCESS = 0x2
DBG_CONTINUE, DBG_EXCEPTION_NOT_HANDLED = 0x10002, 0x80010001
BREAKPOINT, ACCESS_VIOLATION = 0x80000003, 0xC0000005


class _Record(c.Structure):
    _fields_ = [
        ("code", D),
        ("flags", D),
        ("nested", P),
        ("address", P),
        ("count", D),
        ("parameters", c.c_uint64 * 15),
    ]


class _Exception(c.Structure):
    _fields_ = [("record", _Record), ("first", D)]


class _Data(c.Union):
    # Only the leading members are needed for create/load/exit events.
    _fields_ = (("exception", _Exception), ("handles", H * 3), ("exit_code", D))


class _Event(c.Structure):
    _fields_ = [("kind", D), ("pid", D), ("tid", D), ("data", _Data)]


class _DumpException(c.Structure):
    _pack_ = 4  # minidumpapiset.h
    _fields_ = [("tid", D), ("pointers", P), ("client_pointers", B)]


def _dump(kernel: Any, process: int, thread: int, event: _Event, path: Path) -> dict[str, Any]:
    import msvcrt

    from _lib.native_symbols import Minidump, sha256

    # AMD64 CONTEXT is 16-byte aligned. All debuggee threads are stopped
    # until ContinueDebugEvent. Both EXCEPTION_POINTERS members are local.
    storage = c.create_string_buffer(1232 + 15)
    context = (c.addressof(storage) + 15) & ~15
    D.from_address(context + 48).value = 0x10000B  # CONTEXT_FULL
    ok(bind(kernel, "GetThreadContext", B, H, P)(thread, context))
    record = event.data.exception.record
    pointers = (P * 2)(c.addressof(record), context)
    info = _DumpException(event.tid, c.addressof(pointers), False)
    dbg = c.WinDLL("dbghelp", winmode=0x800, use_last_error=True)  # System32 only
    write = bind(dbg, "MiniDumpWriteDump", B, H, D, H, D, P, P, P)
    with path.open("xb") as stream:
        handle = msvcrt.get_osfhandle(stream.fileno())
        ok(write(process, event.pid, handle, 0, c.byref(info), None, None))  # MiniDumpNormal
        os.fsync(stream.fileno())
    observed = Minidump(path)
    exception = observed.exception
    require(
        observed.architecture == 9
        and exception is not None
        and exception["code"] == record.code
        and exception["threadId"] == event.tid
        and exception["address"] == (record.address or 0)
        and bool(observed.context),
        "dump does not match native event",
    )
    return {"status": "verified", "sha256": sha256(path), "bytes": path.stat().st_size}


def _fault(kernel: Any, process: int, event: _Event) -> dict[str, Any]:
    record = event.data.exception.record
    address = record.address or 0
    report = dict(code=record.code, threadId=event.tid, address=address, module=None, rva=None)
    if record.code == ACCESS_VIOLATION and record.count >= 2:
        report["access"] = {0: "read", 1: "write", 8: "execute"}.get(record.parameters[0], "other")
        report["target"] = record.parameters[1]
    # Query this event's process handle only. An execute fault can be outside any module.
    name = c.create_unicode_buffer(32768)
    mapped = bind(kernel, "K32GetMappedFileNameW", D, H, P, P, D)
    query = bind(kernel, "VirtualQueryEx", c.c_size_t, H, P, P, c.c_size_t)
    region = (c.c_uint64 * 6)()  # MEMORY_BASIC_INFORMATION on x64
    if mapped(process, address, name, len(name)) and query(
        process, address, c.byref(region), c.sizeof(region)
    ):
        report.update(module=Path(name.value).name, rva=address - region[1])
    return report


def _observe(child: subprocess.Popen[bytes], root: Path, dump: bool) -> dict[str, Any]:
    kernel = c.WinDLL("kernel32", use_last_error=True)
    wait = bind(kernel, "WaitForDebugEvent", B, P, D)
    resume = bind(kernel, "ContinueDebugEvent", B, D, D, D)
    close = bind(kernel, "CloseHandle", B, H)
    report: dict[str, Any] = {
        "pid": child.pid,
        "exception": None,
        "firstChanceAccessViolations": 0,
        "dump": {"status": "not_requested" if not dump else "not_needed"},
    }
    process = None
    threads: dict[int, int] = {}
    initial_breakpoint = True
    while True:
        event = _Event()
        ok(wait(c.byref(event), 0xFFFFFFFF))
        require(event.pid == child.pid, "unexpected debuggee")
        continuation = DBG_CONTINUE
        data = event.data
        try:
            if event.kind == 1:  # EXCEPTION_DEBUG_EVENT
                exc = data.exception
                if initial_breakpoint and exc.first and exc.record.code == BREAKPOINT:
                    initial_breakpoint = False
                    continue
                continuation = DBG_EXCEPTION_NOT_HANDLED
                if exc.first:
                    if exc.record.code == ACCESS_VIOLATION:
                        report["firstChanceAccessViolations"] += 1
                    continue
                require(process is not None, "missing process event")
                report["exception"] = _fault(kernel, process, event)
                if dump:
                    try:
                        report["dump"] = _dump(
                            kernel, process, threads[event.tid], event, root / "doctor.native.dmp"
                        )
                    except Exception as error:
                        # Preserve the native exit and fault even if crash recording fails.
                        report["dump"] = {
                            "status": "failed",
                            "errorType": type(error).__name__,
                            "winerror": getattr(error, "winerror", None),
                        }
            elif event.kind in (3, 6):  # CREATE_PROCESS / LOAD_DLL
                if data.handles[0]:
                    ok(close(data.handles[0]))
                if event.kind == 3:
                    process, threads[event.tid] = data.handles[1], data.handles[2]
            elif event.kind == 2:  # CREATE_THREAD
                threads[event.tid] = data.handles[0]
            elif event.kind == 4:  # EXIT_THREAD
                threads.pop(event.tid, None)
            elif event.kind == 5:  # EXIT_PROCESS
                report["exitCode"] = data.exit_code
                break
        finally:
            # The system releases process/thread debug handles on continued exit events.
            ok(resume(event.pid, event.tid, continuation))
    require(child.wait(timeout=10) == report["exitCode"], "inconsistent native process exit")
    return report


def run_doctor(
    executable: Path,
    *,
    cwd: Path,
    env: dict[str, str],
    stdout: BinaryIO,
    stderr: BinaryIO,
    root: Path,
    dump: bool = False,
) -> int:
    """Called only inside build_guard's one-shot Job, after the identity handshake."""
    from admin_probe.scenario import bounded_json, write_new

    from .build_guard import LAUNCHER

    start = bounded_json(root / "started.json")
    ready = bounded_json(root / "ready.json")
    doctor = start["inputs"]["doctor"]
    require(
        c.sizeof(P) == 8
        and c.sizeof(_Event) == 176
        and ready == {"plan": start["plan"], "shareChecks": 8}
        and not (root / "closed.json").exists()
        and bounded_json(root / "host.json")["pid"] == os.getpid()
        and doctor.get("captureNative") is True
        and doctor["captureDump"] is dump
        and executable == Path(doctor["directory"]) / LAUNCHER
        and Path(env["AGENT_FRIEND_DATA_DIR"]) == root / "data"
        and json.loads((root / "build-identity.stdout.bin").read_bytes())
        == {"ok": True, "identity": doctor["identity"]},
        "unqualified native capture",
    )
    child = subprocess.Popen(
        [str(executable), "doctor"],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        creationflags=subprocess.CREATE_NO_WINDOW | DEBUG_ONLY_THIS_PROCESS,
    )
    # No attach or descendant debugging. On monitor failure the dedicated
    # guard worker exits and its outer Job accounts for any remaining child.
    report = _observe(child, root, dump)
    write_new(root / "doctor.native.json", report)
    return int(report["exitCode"])
