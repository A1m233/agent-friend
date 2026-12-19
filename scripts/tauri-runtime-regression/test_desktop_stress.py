from __future__ import annotations

import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SPEC = importlib.util.spec_from_file_location(
    "af_desktop_stress_test", Path(__file__).with_name("desktop_stress.py")
)
assert SPEC and SPEC.loader
STRESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(STRESS)


def manifest() -> dict:
    return {
        "profile_id": "installer-smoke",
        "build_id": "candidate-123",
        "installer": {"name": "candidate.exe"},
    }


@pytest.mark.parametrize("field,value", [("profile_id", "production"), ("build_id", "other-build")])
def test_candidate_guard_rejects_unrelated_identity(field, value):
    candidate = manifest()
    candidate[field] = value
    with pytest.raises(ValueError):
        STRESS.candidate_guard(candidate, Path("candidate.exe"), "candidate-123")


def test_candidate_guard_requires_exact_installer():
    with pytest.raises(ValueError):
        STRESS.candidate_guard(manifest(), Path("other.exe"), "candidate-123")
    STRESS.candidate_guard(manifest(), Path("candidate.exe"), "candidate-123")


@pytest.mark.parametrize("reclaimed", [True, False])
def test_stress_protects_exact_staging_and_reserves_actual_volumes(
    tmp_path, monkeypatch, reclaimed
):
    roots = SimpleNamespace(state_pinned=False)
    local = tmp_path / "local"
    artifacts = tmp_path / "output"
    candidate = tmp_path / "other-volume" / "candidate-123"
    build = SimpleNamespace(
        build_dir=candidate,
        runtime_stage=candidate / "runtime",
        payload_stage=candidate / "payload",
    )
    if not reclaimed:
        build.runtime_stage.mkdir(parents=True)
        build.payload_stage.mkdir()
    events = []

    def find(checked, build_id, *, smoke, from_report):
        assert checked is roots and build_id == "candidate-123" and smoke and from_report
        return None if reclaimed else build

    @contextmanager
    def reserve(checked, **kwargs):
        assert checked is roots
        assert kwargs == {
            "install_volume": local,
            "install_bytes": 40 if reclaimed else 9,
            "fixtures": set() if reclaimed else {candidate},
            "report_root": artifacts,
        }
        events.append("reserve")
        yield
        events.append("release")

    def protect(checked, *, candidate_build_id):
        assert checked is roots and candidate_build_id == "candidate-123"
        events.append("protect")

    def exercise(*args):
        events.append("install")
        assert args[-1]["requiredBytes"] == (40 if reclaimed else 9)
        return True

    for name, module in {
        "storage_governance": SimpleNamespace(find_build=find, smoke_storage=reserve),
        "release_retention": SimpleNamespace(protect_smoke_use=protect),
        "workspace_gc": SimpleNamespace(PACKAGE_MIN_FREE_BYTES=40),
        "installer_smoke": SimpleNamespace(_smoke_disk_need=lambda *_: 9),
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(
        STRESS, "shutil", SimpleNamespace(disk_usage=lambda _: SimpleNamespace(free=42))
    )
    monkeypatch.setattr(STRESS, "_exercise_stress", exercise)
    assert STRESS._admit_stress(
        roots, Path("candidate.exe"), manifest(), {"local": local}, artifacts, 60
    )
    assert events == ["reserve", "protect", "install", "release"]


def test_environment_removes_provider_secrets_and_runtime_overrides():
    original = {
        "PATH": "bin",
        "DEEPSEEK_API_KEY": "dummy",
        "OPENROUTER_API_KEY": "dummy",
        "AGENT_FRIEND_DATA_DIR": "real-user-data",
        "VOICE_BRIDGE_VOLC_ACCESS_KEY": "dummy",
        "VOLC_SPEECH_ACCESS_TOKEN": "dummy",
        "OTHER_ACCESS_TOKEN": "dummy",
    }
    cleaned = STRESS.clean_environment(original)
    assert cleaned == {
        "PATH": "bin",
        "AGENT_BRIDGE_IM_ENABLED": "false",
        "AGENT_FRIEND_CONFIG_MODE": "desktop",
    }
    assert original["AGENT_FRIEND_DATA_DIR"] == "real-user-data"


def test_runtime_identity_requires_exact_process_and_build(tmp_path):
    class Process:
        pid = 321

        def poll(self):
            return None

    identity = {
        "runtimeKind": "installer-smoke",
        "profileId": "installer-smoke",
        "buildIdentity": {"buildId": "candidate-123"},
    }
    event = {"processId": 321, "kind": "identity-resolved", "details": identity}
    journal = tmp_path / "runtime.jsonl"
    journal.write_text(json.dumps(event), encoding="utf-8")
    assert STRESS.wait_runtime_identity(Process(), journal, "candidate-123") == event
    with pytest.raises(RuntimeError, match="identity does not match"):
        STRESS.wait_runtime_identity(Process(), journal, "another-candidate")


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    import psutil

    shell = tmp_path / "isolated.exe"
    process = SimpleNamespace(create_time=lambda: 10, exe=lambda: str(shell))
    monkeypatch.setattr(psutil, "Process", lambda _pid: process)
    user = Mock()
    monkeypatch.setattr(STRESS.ctypes, "WinDLL", lambda *_a, **_k: user, raising=False)
    monkeypatch.setattr(STRESS.ctypes, "WINFUNCTYPE", lambda *_: lambda fn: fn, raising=False)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        STRESS,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock.now, sleep=lambda n: setattr(clock, "now", clock.now + n)
        ),
    )
    titles = {1: "agent-friend-bubble", 2: "", 3: "agent-friend", 4: "agent-friend"}
    owners = {1: 321, 2: 321, 3: 321, 4: 987}
    visible = {1, 2, 4}
    calls = []

    def identify(hwnd, pointer):
        pointer._obj.value = owners[hwnd]
        return hwnd + 100

    def hide(hwnd, state):
        calls.append(("hide", hwnd, state))
        visible.remove(hwnd)
        return True

    def close(hwnd, msg, *_):
        calls.append(("close", hwnd, msg))
        owners.pop(hwnd)
        visible.add(3)
        return True

    user.EnumWindows.side_effect = lambda collect, arg: all(collect(h, arg) for h in owners)
    user.GetWindowThreadProcessId.side_effect = identify
    user.GetWindowTextW.side_effect = lambda hwnd, text, limit: setattr(text, "value", titles[hwnd])
    user.IsWindowVisible.side_effect = visible.__contains__
    user.ShowWindowAsync.side_effect = hide
    user.PostMessageW.side_effect = close
    user.IsWindow.side_effect = owners.__contains__
    user.PostThreadMessageW.side_effect = lambda thread, msg, *_: (
        calls.append(("quit", thread, msg)) or True
    )
    return SimpleNamespace(
        run=lambda: STRESS.native_teardown(321, shell, 10),
        user=user,
        calls=calls,
        visible=visible,
        process=process,
        clock=clock,
        owners=owners,
    )


def test_teardown_hides_untitled_windows_and_rechecks_after_close(desktop):
    evidence = desktop.run()
    assert desktop.calls == [
        ("hide", 1, 0),
        ("hide", 2, 0),
        ("close", 1, 0x10),
        ("hide", 3, 0),
        ("quit", 103, 0x12),
    ]
    assert desktop.visible == {4}
    assert evidence["hiddenWindows"] == 3 and evidence["noVisibleWindows"]


def test_teardown_never_quits_with_unconfirmed_visibility(desktop):
    desktop.user.ShowWindowAsync.side_effect = lambda *_: True
    with pytest.raises(RuntimeError, match="still visible"):
        desktop.run()
    assert 2 <= desktop.clock.now < 2.1
    assert desktop.user.ShowWindowAsync.call_count == 2
    desktop.user.PostThreadMessageW.assert_not_called()


@pytest.mark.parametrize("changed", ["pid", "image", "window"])
def test_teardown_refuses_changed_identity_before_hiding(desktop, changed):
    if changed == "pid":
        desktop.process.create_time = lambda: 11
    elif changed == "image":
        desktop.process.exe = lambda: "foreign.exe"
    else:

        def enumerate_and_replace(collect, arg):
            collect(1, arg)
            desktop.owners[1] = 987
            return True

        desktop.user.EnumWindows.side_effect = enumerate_and_replace
    with pytest.raises(RuntimeError, match="changed"):
        desktop.run()
    assert not desktop.calls
