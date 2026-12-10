"""Only local source Python, a fresh directory and a fake command server. No sandbox setup."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent.approvals import ApprovalBroker
from agent.command_runtime import CommandApprovalDecision, CommandRuntime, ExecCommandTool
from agent.execution_environment import ExecutionEnvironmentManager, PythonEnvironmentProvider
from agent.session_workspaces.manager import WorkspaceManager

SCRIPTS = Path(__file__).resolve().parents[1]


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.delenv("AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT", raising=False)
    monkeypatch.syspath_prepend(str(SCRIPTS / "command-runtime"))
    monkeypatch.syspath_prepend(str(SCRIPTS / "package"))
    return importlib.import_module("workspace_probe.managed_recovery")


def test_lost_guard_stops_before_any_environment_or_credential_access(probe, tmp_path):
    with pytest.raises(probe.ProbeFailure, match="inactive_guard"):
        probe.run(None, tmp_path, tmp_path, SimpleNamespace(is_running=lambda: False), {})
    assert not tuple(tmp_path.iterdir())


def test_real_overlay_rebuild_after_shared_cancellation_and_timeout_with_no_launch(probe, tmp_path):
    uv = shutil.which("uv")
    assert uv
    data = tmp_path / "env"
    source = PythonEnvironmentProvider.from_runtime(data_root=data, uv_executable=Path(uv))
    overlay = probe._invalidate_private_overlay(source, data)
    old = overlay.stat()
    provider = probe._DelayedPython.from_runtime(data_root=data, uv_executable=Path(uv))
    provider.arm()
    manager = ExecutionEnvironmentManager((provider,), prepare_timeout_seconds=0.65)
    runtime = CommandRuntime(
        None,
        codex_home=tmp_path / "codex-home",
        execution_root=tmp_path / "execution",
        exec_server_command=[
            sys.executable,
            str(SCRIPTS.parent / "agent/tests/fixtures/fake_exec_server.py"),
        ],
    )
    broker = ApprovalBroker()
    requests = []

    def deny(event):
        if event["status"] == "pending":
            requests.append(broker.pending()[0])
            broker.decide(event["request_id"], CommandApprovalDecision(False))

    broker.add_listener(deny)
    workspaces = WorkspaceManager(tmp_path / "workspaces", tmp_path / "state")
    scope = workspaces.ensure(workspaces.plan(probe.SESSION))
    tool = ExecCommandTool(
        runtime,
        broker,
        base_env=probe._child_env(tmp_path),
        workspace_manager=workspaces,
        execution_environment_manager=manager,
        personal_skills_root=tmp_path / "skills",
    )
    try:
        manager.snapshot_for_tool("warm", "warm", timeout_seconds=30)
        probe._interrupt(tool, provider)
        assert not runtime.snapshots() and not requests
        assert not (scope.path / probe.COUNTER).exists()
        restored = manager.snapshot_for_tool(probe.SESSION, "retry", timeout_seconds=30)
        assert not os.path.samestat(old, overlay.stat())
        assert provider.calls == 1
        manifest = json.loads((overlay / "manifest.json").read_bytes())
        assert "invalidReason" not in manifest
        executable = restored.provider("python").executable_aliases["python"]
        assert executable.is_file() and executable.is_relative_to(overlay)
        result = probe._invoke(tool, "retry", "retry")
        assert result.is_error and not runtime.snapshots()
        (request,) = requests
        assert probe._approvable(request, executable, scope.path)
        assert not probe._approvable(request, executable, scope.path.parent)
        assert not probe._approvable(request, Path(sys.executable), scope.path)
        for change in (
            {"network_access": "enabled"},
            {"execution": "host_user"},
            {"launch_argv": (str(executable), "-V")},
            {"argv": ("pip", "install", "demo")},
        ):
            modified = replace(request, details=replace(request.details, **change))
            assert not probe._approvable(modified, executable, scope.path)
    finally:
        provider.release.set()
        tool._workspace_recovery.close()
        manager.close()
        runtime.close()


def test_managed_counter_only_appends_to_the_host_file(probe, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace())
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "private-venv"))
    counter = tmp_path / probe.COUNTER
    with pytest.raises(FileNotFoundError):
        exec(probe.ARGV[-1], {})
    counter.touch(exist_ok=False)
    original = counter.stat()
    for index in (1, 2):
        exec(probe.ARGV[-1], {})
        assert os.path.samestat(original, counter.stat())
        assert counter.read_bytes() == b"OK\n" * index


def test_an_outcome_must_prove_restricted_private_interpreter_execution(probe):
    identity = "b" * 64
    payload = {
        "status": "exited",
        "execution_result": "exited",
        "execution": "sandboxed",
        "exit_code": 0,
        "sandbox_type": "windowsRestrictedToken",
        "stdout": "PRIVATE_OK\r\n",
        "execution_environment": {
            "provider": "python",
            "identity": identity[:16],
            "environment_revision": 1,
            "package_operation": False,
        },
    }
    probe._verify_result(payload, identity, 1)
    for change in (
        {"execution_result": "unknown"},
        {"exit_code": False},
        {"exit_code": 7},
        {"execution": "host_user"},
        {"sandbox_type": "none"},
        {"stdout": ""},
        {"execution_environment": None},
        *(
            {"execution_environment": {**payload["execution_environment"], **override}}
            for override in (
                {"identity": "another"},
                {"environment_revision": True},
                {"environment_revision": 0},
                {"package_operation": True},
            )
        ),
    ):
        with pytest.raises(probe.ProbeFailure, match="managed_command_failed"):
            probe._verify_result({**payload, **change}, identity, 1)
