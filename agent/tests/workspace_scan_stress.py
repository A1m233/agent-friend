"""Explicit workspace growth regression: scripts/test/run.* agent/tests/workspace_scan_stress.py -q -s -x."""

from __future__ import annotations

import multiprocessing
import os
import tempfile
import time
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any

import pytest

from .test_workspace_command_integration import SESSION, _Harness


def _append(path: Path, ready: Event, stop: Event) -> None:
    # One visible size increment per close. No replacements, truncation or partial records.
    deadline = time.monotonic() + 180
    while not stop.is_set() and time.monotonic() < deadline:
        with path.open("ab") as stream:
            stream.write(b"a")
        ready.set()
        stop.wait(0.01)


def test_workspace_growth_during_concurrent_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    with tempfile.TemporaryDirectory(dir=tmp_path) as scratch:
        harness = _Harness(Path(scratch), monkeypatch)
        try:
            scope = harness.workspaces.ensure(harness.workspaces.plan(SESSION))
            history = scope.path / "history"
            history.mkdir()
            data = history / "growing"
            data.touch()
            context = multiprocessing.get_context("spawn")
            ready, stop = context.Event(), context.Event()
            writer = context.Process(target=_append, args=(data, ready, stop))
            original = os.scandir
            reads: list[Path] = []

            def scan(path: Any = ".") -> Any:
                if isinstance(path, (str, Path)) and Path(path).is_relative_to(scope.path):
                    reads.append(Path(path))
                return original(path)

            writer.start()
            try:
                assert ready.wait(20)
                created = 0
                for size in (2_000, 10_000, 50_000):
                    for index in range(created, size):
                        (history / str(index)).touch()
                    created = size
                    with monkeypatch.context() as patch:
                        patch.setattr(os, "scandir", scan)
                        for host in (False, True):
                            result = harness.invoke(host=host, call_id=f"{size}-{host}")
                            assert not result.is_error, result.text
                    assert not reads and writer.is_alive()
                    print(f"history={size} calls=2 scans={len(reads)}")
            finally:
                stop.set()
                writer.join(10)
                if writer.is_alive():
                    writer.terminate()
                    writer.join(10)
            assert writer.exitcode == 0 and data.stat().st_size > 1
            # Exercise both former byte thresholds independently of the file count.
            budget = harness.workspaces.ensure(harness.workspaces.plan("large"))
            for index in range(11):
                with (budget.path / str(index)).open("xb") as stream:
                    stream.truncate(96 * 1024 * 1024)
            harness.workspaces.preflight(budget)
            assert not harness.invoke(workdir=str(budget.path), call_id="total").is_error
            oversized = harness.workspaces.ensure(harness.workspaces.plan("oversized"))
            with (oversized.path / "recording").open("xb") as stream:
                stream.truncate(100 * 1024 * 1024 + 1)
            assert not harness.invoke(workdir=str(oversized.path), call_id="large").is_error
        finally:
            harness.close()
