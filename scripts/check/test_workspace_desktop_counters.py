"""Exercise the fixed desktop fixture commands in a temporary directory as the current user."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(scripts / "command-runtime"))
    monkeypatch.chdir(tmp_path)
    provider = importlib.import_module("workspace_probe.desktop_provider")
    cmd = Path(os.environ.get("SYSTEMROOT", "")) / "System32" / "cmd.exe"
    nonce = uuid4().hex
    return nonce, provider.Scenario(nonce, cmd, lambda *_: True)


def run_fixture(peer, kind):
    phase = "python_healthy" if kind == "python" else kind + "_retry"
    argv = json.loads(peer.calls[phase]["function"]["arguments"])["argv"]
    if kind == "python":
        exec(argv[-1], {})
        return 0
    if os.name != "nt":
        pytest.skip("fixed cmd.exe fixture")
    return subprocess.run(argv, capture_output=True, timeout=10).returncode


@pytest.mark.parametrize("kind", ["host", "exec", "python"])
def test_command_cannot_create_a_missing_counter(scenario, tmp_path, kind):
    _, peer = scenario
    if kind == "python":
        with pytest.raises(FileNotFoundError):
            run_fixture(peer, kind)
    else:
        assert run_fixture(peer, kind) != 0
    assert not (tmp_path / peer.counters[kind]).exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows file identity and sharing")
@pytest.mark.parametrize("kind", ["host", "exec", "python"])
def test_preparing_one_stage_never_counts_as_execution(scenario, tmp_path, kind):
    from agent.session_workspaces import native
    from workspace_probe.desktop_counter import DesktopCounters

    nonce, peer = scenario
    zero = {"host": 0, "exec": 0, "python": 0}
    counter_path = tmp_path / peer.counters[kind]
    with native.pin_root(tmp_path) as pinned:
        with DesktopCounters(nonce, tmp_path, pinned.binding) as counters:
            assert counters.counts(pinned) == zero and not tuple(tmp_path.iterdir())
            counters.prepare(pinned, kind)
            assert counters.counts(pinned) == zero and list(tmp_path.iterdir()) == [counter_path]
            with pytest.raises(ValueError, match="unexpected counter preparation"):
                counters.prepare(pinned, kind)
            with pytest.raises(PermissionError):
                counter_path.rename(tmp_path / "replacement")
            assert run_fixture(peer, kind) == 0
            assert counters.counts(pinned) == zero | {kind: 1}
            assert run_fixture(peer, kind) == 0
            with pytest.raises(ValueError, match="invalid counter or repeated"):
                counters.counts(pinned)
        counter_path.rename(tmp_path / "released")
        with pytest.raises(ValueError, match="scope changed"):
            counters.counts(pinned)


@pytest.mark.skipif(os.name != "nt", reason="Windows file identity and sharing")
def test_counter_rejects_unknown_paths_and_preexisting_files(scenario, tmp_path):
    from agent.session_workspaces import native
    from workspace_probe.desktop_counter import DesktopCounters

    nonce, peer = scenario
    counter = tmp_path / peer.counters["exec"]
    counter.write_bytes(b"")
    other = tmp_path / "another"
    other.mkdir()
    with (
        native.pin_root(tmp_path) as pinned,
        native.pin_root(other) as wrong,
        DesktopCounters(nonce, tmp_path, pinned.binding) as counters,
    ):
        with pytest.raises(ValueError, match="scope changed"):
            counters.prepare(wrong, "exec")
        with pytest.raises(ValueError, match="scope changed"):
            counters.counts(wrong)
        with pytest.raises(ValueError, match="unexpected counter preparation"):
            counters.prepare(pinned, "../elsewhere")
        with pytest.raises(ValueError, match="unexpected existing counter"):
            counters.counts(pinned)
        with pytest.raises(FileExistsError):
            counters.prepare(pinned, "exec")
        assert counter.read_bytes() == b""


@pytest.mark.skipif(os.name != "nt", reason="Windows file identity and sharing")
@pytest.mark.parametrize("invalid", [b"AF191_OK", b"AF191_OK\n", b"AF191_OK\r\n\0"])
def test_cmd_counter_requires_exactly_one_complete_line(scenario, tmp_path, invalid):
    from agent.session_workspaces import native
    from workspace_probe.desktop_counter import DesktopCounters

    nonce, peer = scenario
    with (
        native.pin_root(tmp_path) as pinned,
        DesktopCounters(nonce, tmp_path, pinned.binding) as counters,
    ):
        counters.prepare(pinned, "host")
        (tmp_path / peer.counters["host"]).write_bytes(invalid)
        with pytest.raises(ValueError, match="invalid counter or repeated"):
            counters.counts(pinned)
