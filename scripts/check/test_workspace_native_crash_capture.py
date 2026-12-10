"""Only synthetic direct children, no package build, credentials or real doctor."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows debugger events")


@pytest.fixture
def capture(monkeypatch):
    scripts = Path(__file__).resolve().parents[1]
    for folder in (scripts, scripts / "command-runtime", scripts / "package"):
        monkeypatch.syspath_prepend(str(folder))
    return importlib.import_module("workspace_probe.native_crash_capture")


def _run(capture, tmp_path, script, *, dump=True):
    child = subprocess.Popen(
        # The Windows venv redirector spawns a second process. Debug the
        # interpreter itself to keep the fixture inside the single-PID boundary.
        [sys._base_executable, "-I", "-B", "-c", script],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW | capture.DEBUG_ONLY_THIS_PROCESS,
    )
    return capture._observe(child, tmp_path, dump)


def test_native_capture_leaves_first_chance_and_descendants_to_the_child(capture, tmp_path):
    result = _run(
        capture,
        tmp_path,
        """
import ctypes, subprocess, sys
try:
    ctypes.string_at(0)
except OSError:
    pass
else:
    raise AssertionError("expected handled SEH")
subprocess.run([sys.executable, "-I", "-c", "import ctypes; assert not ctypes.windll.kernel32.IsDebuggerPresent()"], check=True)
raise SystemExit(7)
""",
    )
    assert result["exitCode"] == 7
    assert result["firstChanceAccessViolations"] >= 1
    assert result["exception"] is None
    assert result["dump"]["status"] == "not_needed"
    assert not (tmp_path / "doctor.native.dmp").exists()


# Access an invalid address on a dedicated fixture thread outside the ctypes
# caller's SEH wrapper, so this exception is unhandled by the fixture.
_AV = """
import ctypes as c
k = c.WinDLL("kernel32")
k.CreateThread.restype = c.c_void_p
k.SetErrorMode(3)
handle = k.CreateThread(None, 0, c.CDLL("ucrtbase").wcslen, None, 0, None)
assert handle
k.WaitForSingleObject(c.c_void_p(handle), 5000)
raise SystemExit(17)
"""


@pytest.mark.parametrize("dump", [False, True])
def test_native_access_violation_retains_original_exception(capture, tmp_path, dump):
    from _lib.native_symbols import Minidump

    result = _run(capture, tmp_path, _AV, dump=dump)
    exc = result["exception"]
    assert result["exitCode"] == exc["code"] == 0xC0000005
    assert exc["module"].lower() == "ucrtbase.dll" and exc["rva"] > 0
    assert exc["access"] == "read" and exc["target"] == 0
    assert exc["threadId"] > 0 and result["firstChanceAccessViolations"] == 1
    path = tmp_path / "doctor.native.dmp"
    assert path.exists() == dump
    if dump:
        assert result["dump"]["status"] == "verified", result
        observed = Minidump(path)
        assert observed.exception == {k: exc[k] for k in observed.exception}
        assert len(observed.context) >= 1232
    else:
        assert result["dump"]["status"] == "not_requested"


def test_doctor_refuses_unbound_launcher_before_start(capture, tmp_path, monkeypatch):
    doctor = {"captureNative": True, "captureDump": True, "directory": str(tmp_path)}
    for name, payload in {
        "started": {"plan": "x", "inputs": {"doctor": doctor}},
        "ready": {"plan": "x", "shareChecks": 8},
        "host": {"pid": os.getpid()},
    }.items():
        (tmp_path / (name + ".json")).write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected launch"))
    with pytest.raises(ValueError, match="unqualified"):
        capture.run_doctor(
            Path(sys.executable),
            cwd=tmp_path,
            env={},
            stdout=None,
            stderr=None,
            root=tmp_path,
            dump=True,
        )
