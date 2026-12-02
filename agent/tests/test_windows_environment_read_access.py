from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent.command_runtime.lifecycle import helpers
from agent.execution_environment import ManagedEnvironmentError, windows_read_access
from agent.execution_environment.windows_read_access import prepare_read_access

if sys.platform != "win32":
    pytest.skip("Windows ACL provisioning", allow_module_level=True)

_TRUSTEE = "S-1-5-32-545"
_SID = bytes.fromhex("01 02 00 00 00 00 00 05 20 00 00 00 21 02 00 00")
_GRANT = f"(A;OICI;FRFX;;;{_TRUSTEE})"


def _descriptor(aces: str) -> bytes:
    convert = ctypes.WinDLL(
        "advapi32", use_last_error=True
    ).ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    convert.restype = wintypes.BOOL
    pointer = ctypes.c_void_p()
    size = wintypes.DWORD()
    assert convert("D:" + aces, 1, ctypes.byref(pointer), ctypes.byref(size))
    try:
        return ctypes.string_at(pointer, size.value)
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        free(pointer)


@pytest.fixture(autouse=True)
def reset_preparation_cache() -> None:
    windows_read_access._prepared.clear()


@pytest.fixture
def ungranted_root(monkeypatch: pytest.MonkeyPatch) -> None:
    empty = _descriptor("")
    monkeypatch.setattr(windows_read_access, "_read_dacl", lambda _: empty)
    monkeypatch.setattr(windows_read_access, "_sandbox_group_sid", lambda: _SID)


@pytest.mark.parametrize("flags", ["OICI", "OICIID"])
def test_existing_inheritable_rx_in_a_new_process_skips_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: str
) -> None:
    descriptor = _descriptor(f"(A;{flags};FRFX;;;{_TRUSTEE})")
    monkeypatch.setattr(windows_read_access, "_sandbox_group_sid", lambda: _SID)
    monkeypatch.setattr(windows_read_access, "_read_dacl", lambda _: descriptor)
    run = Mock()
    monkeypatch.setattr(helpers, "run_windows_helper", run)
    for _ in range(2):
        windows_read_access._prepared.clear()
        prepare_read_access([tmp_path])
    run.assert_not_called()


@pytest.mark.parametrize(
    "aces",
    [
        "",
        f"(A;OICI;FR;;;{_TRUSTEE})",
        f"(A;OICI;FX;;;{_TRUSTEE})",
        f"(A;OI;FRFX;;;{_TRUSTEE})",
        f"(A;CI;FRFX;;;{_TRUSTEE})",
        f"(A;OICIIO;FRFX;;;{_TRUSTEE})",
        f"(A;OICINP;FRFX;;;{_TRUSTEE})",
        "(A;OICI;FRFX;;;S-1-5-32-544)",
        _GRANT + "(D;OICI;FR;;;WD)",
    ],
    ids=[
        "absent",
        "read-only",
        "execute-only",
        "files-only",
        "directories-only",
        "inherit-only",
        "no-propagate",
        "different-trustee",
        "conflicting-deny",
    ],
)
def test_incomplete_or_uncertain_grant_is_reapplied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, aces: str
) -> None:
    descriptor = _descriptor(aces)
    monkeypatch.setattr(windows_read_access, "_sandbox_group_sid", lambda: _SID)
    monkeypatch.setattr(windows_read_access, "_read_dacl", lambda _: descriptor)
    run = Mock()
    monkeypatch.setattr(helpers, "run_windows_helper", run)
    prepare_read_access([tmp_path])
    run.assert_called_once()


def test_preparation_rechecks_current_dacl_and_current_local_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current_dacl = [_descriptor(_GRANT)]
    sandbox_sid: list[bytes | None] = [_SID]
    monkeypatch.setattr(windows_read_access, "_sandbox_group_sid", lambda: sandbox_sid[0])
    monkeypatch.setattr(windows_read_access, "_read_dacl", lambda _: current_dacl[0])
    run = Mock()
    monkeypatch.setattr(helpers, "run_windows_helper", run)
    prepare_read_access([tmp_path])
    current_dacl[0] = _descriptor("")
    prepare_read_access([tmp_path])
    assert run.call_count == 1
    sandbox_sid[0] = _SID[:-1] + b"\x01"
    prepare_read_access([tmp_path])
    assert run.call_count == 2
    sandbox_sid[0] = None
    prepare_read_access([tmp_path])
    assert run.call_count == 3
    assert not windows_read_access._prepared


def test_read_access_cache_checks_identity_acl_and_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ungranted_root: None
) -> None:
    clock = [0.0]
    acl = [b"original"]
    identity = [1, 2, 3]
    monkeypatch.setattr(windows_read_access, "_identity", lambda _root: (*identity, acl[0]))
    monkeypatch.setattr(
        "agent.execution_environment.windows_read_access.time.monotonic", lambda: clock[0]
    )
    run = Mock()
    monkeypatch.setattr(helpers, "run_windows_helper", run)
    prepare_read_access([tmp_path])
    prepare_read_access([tmp_path])
    assert run.call_count == 1
    acl[0] = b"revoked"
    prepare_read_access([tmp_path])
    assert run.call_count == 2
    identity[1] += 1
    prepare_read_access([tmp_path])
    assert run.call_count == 3
    identity[2] += 1
    prepare_read_access([tmp_path])
    assert run.call_count == 4
    clock[0] += windows_read_access._CACHE_SECONDS
    prepare_read_access([tmp_path])
    assert run.call_count == 5


def test_failed_or_replaced_grant_is_never_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ungranted_root: None
) -> None:
    run = Mock(
        side_effect=[
            subprocess.CalledProcessError(5, ["icacls"]),
            subprocess.CompletedProcess([], 0),
        ]
    )
    monkeypatch.setattr(helpers, "run_windows_helper", run)
    with pytest.raises(ManagedEnvironmentError):
        prepare_read_access([tmp_path])
    assert not windows_read_access._prepared
    prepare_read_access([tmp_path])
    assert run.call_count == 2
    windows_read_access._prepared.clear()
    monkeypatch.setattr(
        windows_read_access, "_identity", Mock(side_effect=[(1, 2, 0, b"acl"), (1, 3, 0, b"acl")])
    )
    monkeypatch.setattr(helpers, "run_windows_helper", Mock())
    with pytest.raises(ManagedEnvironmentError):
        prepare_read_access([tmp_path])
    assert not windows_read_access._prepared


def test_read_access_prepares_concurrent_requests_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ungranted_root: None
) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor

    def complete(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        time.sleep(0.02)
        return subprocess.CompletedProcess([], 0, b"", b"")

    run = Mock(side_effect=complete)
    monkeypatch.setattr(helpers, "run_windows_helper", run)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: prepare_read_access([tmp_path]), range(4)))
    assert run.call_count == 1


def test_dacl_read_is_stable_and_does_not_grant_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Mock()
    monkeypatch.setattr(helpers, "run_windows_helper", run)
    first = windows_read_access._read_dacl(tmp_path)
    assert first == windows_read_access._read_dacl(tmp_path)
    assert len(first) >= 20
    run.assert_not_called()


def test_read_access_waits_for_rx_grant_without_resetting_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ungranted_root: None
) -> None:
    first = tmp_path / "python"
    second = tmp_path / "native"
    first.mkdir()
    second.mkdir()
    run = Mock()
    monkeypatch.setattr(helpers, "run_windows_helper", run)
    prepare_read_access((first, second, first))
    assert run.call_count == 2
    for call, root in zip(run.call_args_list, (first, second), strict=True):
        assert call.args[0] == [
            str(Path(os.environ["SYSTEMROOT"]) / "System32/icacls.exe"),
            str(root),
            "/grant",
            "CodexSandboxUsers:(OI)(CI)(RX)",
            "/Q",
        ]
        assert callable(call.kwargs["check_cancelled"])
        assert call.kwargs["timeout"] == 60


def test_read_access_failure_stops_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ungranted_root: None
) -> None:
    run = Mock(side_effect=subprocess.CalledProcessError(5, ["icacls"]))
    monkeypatch.setattr(helpers, "run_windows_helper", run)
    with pytest.raises(ManagedEnvironmentError) as error:
        prepare_read_access((tmp_path, tmp_path / "next"))
    assert error.value.code == "managed_environment_read_access_failed"
    assert run.call_count == 1
