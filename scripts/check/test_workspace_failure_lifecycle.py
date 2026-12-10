"""Deterministic failure-probe checks without a real sandbox, account or installed shell."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def probe(monkeypatch):
    scripts = Path(__file__).resolve().parents[1]
    for folder in (scripts, scripts / "command-runtime", scripts / "package"):
        monkeypatch.syspath_prepend(str(folder))
    return SimpleNamespace(
        cli=importlib.import_module("workspace_probe.failure_lifecycle"),
        commands=importlib.import_module("workspace_probe.failure_commands"),
    )


def test_cli_requires_exact_guard_and_forbids_home_or_executable_overrides(probe, monkeypatch):
    monkeypatch.setattr(probe.cli, "_supervise", lambda *_: pytest.fail("unexpected native action"))
    args = [
        "--report",
        "new.json",
        "--smoke-build-report",
        "build-test.json",
        "--release-sha256",
        "b" * 64,
        "--approved-plan",
        "a" * 64,
    ]
    for invalid in (
        args[:-2],
        [*args[:-1], "fake"],
        [*args, "--home", "real"],
        [*args, "--executable", "other"],
    ):
        with pytest.raises(SystemExit):
            probe.cli.main(invalid)


def test_guard_required_before_any_runtime_or_identity_access(probe, tmp_path, monkeypatch):
    guard = SimpleNamespace(is_running=lambda: False)
    monkeypatch.setattr(
        "agent.command_runtime.CommandRuntime", lambda *a, **kw: pytest.fail("started")
    )
    with pytest.raises(probe.cli.ProbeFailure, match="guard_ended"):
        probe.cli._runtime(tmp_path, tmp_path, tmp_path, guard, {})


def test_only_exact_success_frame_can_be_lost_without_replaying_or_blocking_exit(probe):
    sent, received, requests = [], [], []
    client = SimpleNamespace(
        _write=sent.append,
        _dispatch=received.append,
        request=lambda method, params, **kw: requests.append((method, kw)),
    )
    guard = SimpleNamespace(is_running=lambda: True)
    wire = probe.commands._Wire(client, ["fixture"], True, guard)
    frame = {
        "id": 12,
        "method": "process/start",
        "params": {"argv": ["fixture"], "processId": "proc_f"},
    }
    client._write(frame)
    client.request("process/start", {}, timeout_seconds=60)
    client.request("process/read", {}, timeout_seconds=10)
    assert requests == [
        ("process/start", {"timeout_seconds": 8}),
        ("process/read", {"timeout_seconds": 10}),
    ]
    ack = {"id": 12, "result": {"sandboxType": "windowsRestrictedToken"}}
    other = [
        {"id": 12, "error": {"code": -32600}},
        {**ack, "id": 11},
        {**ack, "method": "network/policyRequest"},
        {**ack, "error": {}},
        {"id": 12, "result": {}},
        {"method": "process/exited", "params": {"exitCode": 0}},
        {"method": "process/closed"},
    ]
    for item in other:
        client._dispatch(item)
    assert received == other and not wire.ack.is_set()
    client._dispatch(ack)
    assert wire.ack.is_set() and wire.sandbox_type == "windowsRestrictedToken"
    assert received == other and wire.process_id == "proc_f"
    with pytest.raises(probe.cli.ProbeFailure, match="unexpected_dispatch"):
        client._write(frame)
    assert sent == [frame]
    guard.is_running = lambda: False
    with pytest.raises(probe.cli.ProbeFailure, match="guard_ended"):
        client._write(frame)
    assert sent == [frame]


@pytest.mark.parametrize(
    "bad", ["alive", "inner_job", "idle", "scope", "artifact", "host", "resource_state"]
)
def test_live_descendant_cannot_be_mistaken_for_closed_work(probe, bad):
    row = {
        "host": False,
        "scope": True,
        "alive": True,
        "inner_job": True,
        "idle": False,
        "artifact": False,
        "status": "exited",
        "exit_code": 0,
        "resource_state": "unverified",
        "resource_evidence": "root_closed",
    }
    probe.commands._live(row, False, True)
    row[bad] = "closed" if bad == "resource_state" else not row[bad]
    with pytest.raises(probe.cli.ProbeFailure):
        probe.commands._live(row, False, True)


@pytest.mark.parametrize(
    "case",
    [
        "host-lost-ack",
        "sandbox-lost-ack",
        "sandbox-nonzero",
        "sandbox-cancel",
        "sandbox-timeout",
        "sandbox-server-loss",
        "sandbox-descendant",
    ],
)
def test_a_business_result_cannot_replace_closure_or_authorize_a_retry(probe, case):
    status = {
        "sandbox-timeout": "timed_out",
        "sandbox-cancel": "cancelled",
        "sandbox-server-loss": "runtime_lost",
    }.get(case, "exited")
    lost = status == "runtime_lost"
    final = {
        "status": status,
        "phase": "finished",
        "execution_result": "unknown" if lost else "exited",
        "resource_state": "closed",
        "resource_evidence": "owned_scope_closed" if lost else "observed_exit_owned_scope_empty",
        "exit_code": None if lost else 7 if case == "sandbox-nonzero" else 0,
        "artifact": True,
        "host": False,
        "scope": False,
    }
    result = {
        **final,
        "process_status": status,
        "sandbox_type": "windowsRestrictedToken",
        "is_error": status != "exited" or bool(final["exit_code"]),
    }
    if case.endswith("lost-ack"):
        result = {
            "process_status": "unknown",
            "error": "process_start_outcome_unknown",
            "retryable": False,
            "is_error": True,
        }
    probe.commands._check(case, result, final)
    for change in ({"scope": True}, {"resource_state": "unverified"}, {"artifact": False}):
        with pytest.raises(probe.cli.ProbeFailure):
            probe.commands._check(case, result, final | change)
    with pytest.raises(probe.cli.ProbeFailure):
        probe.commands._check(
            case, result | {"retryable": True, "process_status": "not_started"}, final
        )


def test_artifact_must_match_process_and_directory_identity(probe, tmp_path):
    from agent.session_workspaces.types import RootBinding

    scope = SimpleNamespace(binding=RootBinding(1, "a" * 32))
    manager = SimpleNamespace(store=SimpleNamespace(directory=tmp_path))
    path = tmp_path / "workspace-artifacts-test.json"
    record = {"business_process_id": "proc_bound", "binding": {"volume": 1, "file_id": "a" * 32}}
    path.write_text(json.dumps(record), encoding="utf-8")
    assert probe.commands._artifact(manager, scope, "other") is None
    assert probe.commands._artifact(manager, scope, "proc_bound") == record
    record["binding"]["volume"] = 2
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(probe.cli.ProbeFailure, match="wrong_artifact_binding"):
        probe.commands._artifact(manager, scope, "proc_bound")


@pytest.fixture
def fixture_scope(probe, tmp_path, monkeypatch):
    root = tmp_path / "af-failure-lifecycle-test" / "case" / "command-workspaces" / "session-test"
    root.mkdir(parents=True)
    monkeypatch.chdir(root)
    return root, importlib.import_module("workspace_probe.failure_fixture")


@pytest.mark.parametrize(("mode", "counter"), [("healthy", "healthy"), ("wait", "starts")])
def test_fixture_can_only_append_to_an_existing_host_counter(fixture_scope, mode, counter):
    root, fixture = fixture_scope
    (root / "release").touch()
    with pytest.raises(FileNotFoundError):
        fixture.main(mode)
    assert not (root / counter).exists()


def test_counter_and_private_readiness_are_separate(probe, fixture_scope, monkeypatch):
    root, fixture = fixture_scope
    (root / "release").touch()
    (root / "starts").touch(exist_ok=False)
    initial = (root / "starts").stat()
    assert probe.commands._ready_pid(root) is None
    fixture.main("wait")
    assert os.path.samestat(initial, (root / "starts").stat())
    assert (root / "starts").read_bytes() == b"1"
    marker = root / f"ready-{os.getpid()}"
    assert marker.is_file() and not (root / "pending").exists()

    def private_file(*args, **kwargs):
        raise PermissionError("the host may only use the private marker's directory entry")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", private_file)
        assert probe.commands._ready_pid(root) == os.getpid()
    (root / "ready-0000").touch()
    with pytest.raises(probe.cli.ProbeFailure):
        probe.commands._ready_pid(root)


@pytest.mark.parametrize(
    ("name", "payload"),
    [("ready-42", b"4"), ("ready-0", b"0"), ("ready-4294967296", b"4294967296")],
)
def test_only_a_complete_published_pid_is_evidence(probe, tmp_path, name, payload):
    pending = tmp_path / "pending"
    pending.write_bytes(payload)
    assert probe.commands._ready_pid(tmp_path) is None
    pending.rename(tmp_path / name)
    with pytest.raises(probe.cli.ProbeFailure, match="invalid_ready_marker"):
        probe.commands._ready_pid(tmp_path)
