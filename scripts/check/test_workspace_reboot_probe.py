"""Deterministic Windows restart harness checks. No real boot or logged-in fixture."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from agent.command_runtime.lifecycle import boot
from agent.command_runtime.lifecycle import store as lifecycle
from agent.session_workspaces.recovery import WorkspaceRecoveryService


@pytest.fixture
def probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "command-runtime"))
    module = importlib.import_module("workspace_probe.reboot")
    monkeypatch.setattr(module, "_local", lambda: tmp_path)
    monkeypatch.setattr(module, "_actor", lambda: "fixture-account")
    monkeypatch.setattr(WorkspaceRecoveryService, "_tracks_owned_jobs", True)
    state = {"boot": "A"}

    def relation(old: str, new: str) -> str:
        if old == "alien" or new == "alien":
            return "unknown"
        return "same" if old == new else "changed"

    for owner in (boot, lifecycle):
        monkeypatch.setattr(owner, "capture_boot_observation", lambda: state["boot"])
        monkeypatch.setattr(owner, "compare_boot_observations", relation)
    return module, state


@pytest.mark.skipif(os.name != "nt", reason="Windows empty environment variable inheritance")
def test_probe_preserves_unrelated_empty_variable_for_subprocesses(tmp_path: Path) -> None:
    # Assigning "" via os.environ can itself remove the native Windows variable.
    # Seed it in a fresh process and inspect what its own child actually inherits.
    env = dict(os.environ, AF_UNRELATED_EMPTY="", AGENT_FRIEND_DATA_DIR="original")
    env.pop("AGENT_FRIEND_LOG_DIR", None)
    script = """
import argparse, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from workspace_probe import reboot

root = Path(sys.argv[2])
reboot._local = lambda: root
def stop_before_setup():
    data = Path(os.environ["AGENT_FRIEND_DATA_DIR"])
    assert data.parent.parent == root and data.name == "data"
    assert Path(os.environ["AGENT_FRIEND_LOG_DIR"]) == data.parent / "logs"
    assert os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] == "True"
    raise RuntimeError("fixture stop")

reboot._actor = stop_before_setup
assert os.environ["AF_UNRELATED_EMPTY"] == ""
try:
    reboot._run(argparse.Namespace(case="prepare"))
except RuntimeError as exc:
    assert str(exc) == "fixture stop"
else:
    raise AssertionError("expected fixture stop")
check = '''import os
assert os.environ["AF_UNRELATED_EMPTY"] == ""
assert os.environ["AGENT_FRIEND_DATA_DIR"] == "original"
assert "AGENT_FRIEND_LOG_DIR" not in os.environ
'''
subprocess.run([sys.executable, "-I", "-c", check], env=None, check=True, timeout=10)
"""
    scripts = Path(__file__).resolve().parents[1]
    subprocess.run(
        [sys.executable, "-I", "-c", script, str(scripts / "command-runtime"), str(tmp_path)],
        env=env,
        check=True,
        timeout=45,
    )


def _synthetic(probe: Any, root: Path) -> tuple[argparse.Namespace, Path]:
    module, _ = probe
    result = module._run(argparse.Namespace(case="prepare"))
    assert result["status"] == "restart_required"
    assert result["facts"]["before"] == result["facts"]["after"] == 4
    assert result["facts"]["dispatches"] == 0 and result["facts"]["execution_result"] == "unknown"
    assert "account" not in result and "boot" not in result
    folder = root / ("agent-friend-reboot-probe-" + result["fixture_id"])
    args = argparse.Namespace(
        case="verify", fixture_id=result["fixture_id"], receipt_sha256=result["receipt_sha256"]
    )
    return args, folder


def test_same_boot_and_foreign_capsule_never_consume_fixture_then_distinct_boot_reconciles(
    tmp_path: Path,
    probe: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, state = probe
    args, folder = _synthetic(probe, tmp_path)
    initial = module._tree(folder)
    assert module._run(args)["status"] == "restart_required"
    state["boot"] = "alien"
    with pytest.raises(RuntimeError, match="boot_unconfirmed"):
        module._run(args)
    assert module._tree(folder) == initial
    state["boot"] = "B"
    verified = module._run(args)
    assert verified["status"] == "verified" and verified["boot_relation"] == "changed"
    assert verified["facts"] == {
        "execution_result": "unknown",
        "resource_evidence": "system_restarted",
        "dispatches": 0,
        "before": 2,
        "after": 0,
        "rechecks": 2,
        "healthy_continuation": True,
    }
    assert json.loads((folder / "verified.json").read_bytes()) == verified
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.rglob("*") if p.is_file()}
    monkeypatch.setattr(module, "_exercise", lambda *a, **kw: pytest.fail("replayed after success"))
    assert module._run(args) == verified
    assert before == {
        p: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.rglob("*") if p.is_file()
    }
    (folder / "verified.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="verification_changed"):
        module._run(args)


def test_verify_rejects_wrong_receipt_user_source_root_or_mutated_sqlite_before_reopen(
    tmp_path: Path,
    probe: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, state = probe
    args, folder = _synthetic(probe, tmp_path)
    state["boot"] = "B"
    monkeypatch.setattr(module, "_exercise", lambda *a, **kw: pytest.fail("unbound fixture opened"))
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.rglob("*") if p.is_file()}
    other_id = "1" * 32
    other_args = argparse.Namespace(**(vars(args) | {"fixture_id": other_id}))
    absent = folder.with_name("agent-friend-reboot-probe-" + other_id)
    with pytest.raises(RuntimeError, match="fixture_missing"):
        module._run(other_args)
    assert not absent.exists()
    absent.mkdir()
    with pytest.raises(RuntimeError, match="fixture_missing"):
        module._run(other_args)
    assert not list(absent.iterdir())
    wrong = argparse.Namespace(**(vars(args) | {"receipt_sha256": "0" * 64}))
    with pytest.raises(RuntimeError, match="receipt_changed"):
        module._run(wrong)
    for method in ("_actor", "_source"):
        with monkeypatch.context() as patch:
            patch.setattr(module, method, lambda: "different")
            with pytest.raises(RuntimeError, match="fixture_changed"):
                module._run(args)
    assert before == {
        p: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.rglob("*") if p.is_file()
    }
    db = folder / "state" / "workspaces.db"
    original = db.read_bytes()
    db.write_bytes(original + b"changed")
    with pytest.raises(RuntimeError, match="fixture_changed"):
        module._run(args)
    assert db.read_bytes() == original + b"changed"
    assert not (folder / "verified.json").exists()
    db.write_bytes(original)
    other = tmp_path / "unrelated"
    other.write_bytes(b"unchanged")
    alias = folder / "state" / "alias"
    os.link(other, alias)
    with pytest.raises(RuntimeError, match="unexpected_fixture_entry"):
        module._run(args)
    assert other.read_bytes() == b"unchanged"
    backup = folder.with_name("original")
    folder.rename(backup)
    from agent.command_runtime.lifecycle.windows import protect_directory

    protect_directory(folder)
    (folder / "prepare.json").write_bytes((backup / "prepare.json").read_bytes())
    with pytest.raises(RuntimeError, match="fixture_changed"):
        module._run(args)


@pytest.mark.parametrize(
    "argv",
    [
        ["--case", "prepare", "--fixture-id", "a" * 32],
        ["--case", "verify", "--fixture-id", "../other", "--receipt-sha256", "0" * 64],
        ["--case", "verify", "--fixture-id", "a" * 32],
        ["--case", "prepare", "--path", "elsewhere"],
    ],
)
def test_command_rejects_ambiguous_or_external_targets(
    probe: Any, argv: list[str], tmp_path: Path
) -> None:
    module, _ = probe
    with pytest.raises(SystemExit) as exc:
        module.main(argv)
    assert exc.value.code == 2 and not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="non-Windows entry")
def test_other_platform_never_creates_a_fixture(
    probe: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module, _ = probe
    assert module.main(["--case", "prepare"]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "not_applicable"}
    assert not list(tmp_path.iterdir())
