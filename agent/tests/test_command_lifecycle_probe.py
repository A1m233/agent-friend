from __future__ import annotations

import importlib
import os
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(ROOT / "scripts/command-runtime"))
    return importlib.import_module("lifecycle_probe.probe")


def test_probe_environment_does_not_inherit_credentials_or_product_state(
    probe: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-child")
    monkeypatch.setenv("HTTPS_PROXY", "http://private-proxy")
    monkeypatch.setenv("CODEX_HOME", "existing-product-state")
    monkeypatch.setenv("PYTHONPATH", "untrusted-python-path")
    monkeypatch.setenv("PYTHONHOME", "untrusted-python-home")
    env = probe.isolated_environment(tmp_path)
    for key in ("OPENAI_API_KEY", "HTTPS_PROXY", "PYTHONPATH", "PYTHONHOME"):
        assert key not in env
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "CODEX_HOME", "TEMP", "TMP"):
        assert Path(env[key]).is_relative_to(tmp_path)
        assert Path(env[key]).is_dir()


def test_probe_preserves_existing_report_before_starting_any_process(
    probe: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = tmp_path / "report.json"
    report.write_text("previous evidence", encoding="utf-8")

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("report collision must be rejected before any process launch")

    monkeypatch.setattr(probe.subprocess, "Popen", unexpected)
    with pytest.raises(ValueError, match="report_exists"):
        probe.run(tmp_path / "missing.exe", report)
    assert report.read_text(encoding="utf-8") == "previous evidence"


@pytest.mark.skipif(os.name != "nt", reason="Windows native Job qualification")
def test_failed_native_worker_is_cleaned_without_existing_sandbox(
    probe: ModuleType, tmp_path: Path
) -> None:
    result = probe.run_case("server-loss", tmp_path / "missing.exe", tmp_path)
    assert result["status"] == "failed"
    assert "exec_server_start_failed" in result["failure"]
    assert result["remaining_job_processes"] == 0


def test_host_probe_profile_and_worker_allowlist(
    probe: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in (
        "AGENT_FRIEND_DATA_DIR",
        "AGENT_FRIEND_LOG_DIR",
        "OPENAI_API_KEY",
        "CODEX_HOME",
        "USERPROFILE",
        "PYTHONPATH",
        "HTTPS_PROXY",
    ):
        monkeypatch.setenv(key, "private-value")
    monkeypatch.setenv("USERNAME", "test-host")
    env = probe.host_environment(tmp_path)
    assert env["USERNAME"] == "test-host" and "private-value" not in env.values()
    assert env["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"
    for key in (
        "HOME",
        "USERPROFILE",
        "CODEX_HOME",
        "AGENT_FRIEND_DATA_DIR",
        "AGENT_FRIEND_LOG_DIR",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
    ):
        assert Path(env[key]).is_relative_to(tmp_path)


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("host", False),
        ("scope", False),
        ("inner_job", False),
        ("idle", True),
        ("alive", False),
        ("resource_state", "closed"),
        ("resource_evidence", "start_acknowledged"),
        ("status", "running"),
    ],
)
def test_live_descendant_needs_native_and_lease_evidence(
    probe: ModuleType, field: str, bad: object
) -> None:
    host = importlib.import_module("lifecycle_probe.host")
    row = dict(
        host=True,
        scope=True,
        inner_job=True,
        idle=False,
        alive=True,
        resource_state="unverified",
        resource_evidence="root_closed",
        status="exited",
        exit_code=0,
    )
    host.check_live(row, descendant=True)
    with pytest.raises(host.ProbeFailure):
        host.check_live({**row, field: bad}, descendant=True)


@pytest.mark.parametrize(
    ("case", "status", "exit_code"),
    [
        ("host-zero", "exited", 0),
        ("host-nonzero", "exited", 7),
        ("host-timeout", "timed_out", -1),
        ("host-cancel", "cancelled", -1),
        ("host-server-loss", "runtime_lost", None),
        ("host-descendant", "exited", 0),
    ],
)
def test_host_probe_does_not_conflate_cleanup_and_business_success(
    probe: ModuleType, case: str, status: str, exit_code: int | None
) -> None:
    host = importlib.import_module("lifecycle_probe.host")
    lost = case == "host-server-loss"
    tool = dict(
        status=status,
        phase="finished",
        execution_result="unknown" if lost else "exited",
        exit_code=exit_code,
        process_status=status,
        sandbox_type="none",
        is_error=exit_code != 0,
    )
    final = dict(
        **tool,
        host=False,
        scope=False,
        resource_state="closed",
        resource_evidence="owned_scope_closed" if lost else "observed_exit_owned_scope_empty",
    )
    host.check_result(case, tool, final)
    for change in (
        {"exit_code": 123},
        {"resource_evidence": "root_closed"},
        {"host": True},
        {"scope": True},
        {"resource_state": "unverified"},
    ):
        with pytest.raises(host.ProbeFailure):
            host.check_result(case, tool, {**final, **change})
    with pytest.raises(host.ProbeFailure):
        host.check_result(case, {**tool, "is_error": not tool["is_error"]}, final)


@pytest.fixture
def isolation_targets() -> list[dict[str, Any]]:
    def step(index: int, *, timeout: bool = False) -> dict[str, Any]:
        status = "timed_out" if timeout else "exited"
        process = dict(
            status=status,
            phase="finished",
            execution_result="exited",
            exit_code=-1 if timeout else 0,
        )
        released = dict(
            **process,
            host=False,
            scope=False,
            resource_state="closed",
            resource_evidence="observed_exit_owned_scope_empty",
        )
        return {
            "case": "host-timeout" if timeout else "host-healthy",
            "tool": dict(
                **process,
                process_id=f"proc_{index}",
                process_status=status,
                sandbox_type="none",
                is_error=timeout,
            ),
            "before_release": released.copy(),
            "final": released.copy(),
        }

    return [step(i) for i in range(12)] + [step(12, timeout=True)]


def test_both_isolation_cases_require_twelve_commands_and_a_distinct_timeout(
    probe: ModuleType, isolation_targets: list[dict[str, Any]]
) -> None:
    host = importlib.import_module("lifecycle_probe.host")
    assert {"host-isolation-control", "host-isolation-descendant"} <= set(host.HOST_CASES)
    host.check_independent_results(isolation_targets)
    with pytest.raises(host.ProbeFailure, match="missing_isolation_targets"):
        host.check_independent_results(isolation_targets[:-1])
    isolation_targets[8]["tool"]["process_id"] = isolation_targets[0]["tool"]["process_id"]
    with pytest.raises(host.ProbeFailure, match="duplicate_process"):
        host.check_independent_results(isolation_targets)


def test_releasing_peer_must_not_hide_stalled_commands(
    probe: ModuleType, isolation_targets: list[dict[str, Any]]
) -> None:
    host = importlib.import_module("lifecycle_probe.host")
    for target in isolation_targets[:-1]:
        target["before_release"].update(
            resource_state="unverified", resource_evidence="root_closed", host=True, scope=True
        )
    timeout = isolation_targets[-1]
    timeout["before_release"].update(
        status="stopping",
        phase="stopping",
        resource_state="unverified",
        resource_evidence="closure_unconfirmed",
        host=True,
        scope=True,
    )
    timeout["tool"].update(status="failed", error="process_termination_unconfirmed")
    with pytest.raises(host.ProbeFailure, match="command_isolation_failed"):
        host.check_independent_results(isolation_targets)
    assert all(t["failure"].startswith("before_release:") for t in isolation_targets)
    assert timeout["final"]["status"] == "timed_out"


@pytest.mark.parametrize("phase", ["before_release", "final"])
@pytest.mark.parametrize("guard", ["host", "scope"])
def test_single_unreleased_guard_fails_isolation(
    probe: ModuleType, isolation_targets: list[dict[str, Any]], phase: str, guard: str
) -> None:
    host = importlib.import_module("lifecycle_probe.host")
    isolation_targets[7][phase][guard] = True
    with pytest.raises(host.ProbeFailure, match="command_isolation_failed"):
        host.check_independent_results(isolation_targets)
    assert isolation_targets[7]["failure"] == f"{phase}:reservation_not_released"
    assert sum(t["status"] == "failed" for t in isolation_targets) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows native Job qualification")
def test_failed_host_case_cannot_qualify_via_worker_exit_or_outer_cleanup(
    probe: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailedWorker:
        returncode = 0

        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def poll(self) -> int:
            return 0

        def communicate(self, timeout: int) -> tuple[bytes, bytes]:
            return b'{"status": "failed", "failure": "premature_release"}', b""

    monkeypatch.setattr(probe.subprocess, "Popen", FailedWorker)
    result = probe.run_case("host-descendant", tmp_path / "unused.exe", tmp_path)
    assert result["status"] == "failed"
    assert result["observation"]["failure"] == "premature_release"
    assert result["remaining_job_processes"] == 0
