"""Explicit 191 stress suite: scripts/test/run.* agent/tests/workspace_scan_stress.py -q -s -x."""

from __future__ import annotations

import multiprocessing
import time
from collections import Counter
from multiprocessing.synchronize import Event
from pathlib import Path

import pytest


def _append(path: Path, ready: Event, stop: Event) -> None:
    # One visible size increment per close. No replacements, truncation or partial records.
    deadline = time.monotonic() + 60
    while not stop.is_set() and time.monotonic() < deadline:
        with path.open("ab") as stream:
            stream.write(b"a")
        ready.set()
        stop.wait(0.01)


@pytest.mark.parametrize("round_number", range(1, 4))
def test_scan_while_an_independent_process_writes(tmp_path: Path, round_number: int) -> None:
    from agent.session_workspaces.usage import scan_usage

    root = tmp_path / "workspace"
    child = root / "outputs"
    child.mkdir(parents=True)
    for index in range(10):
        (child / str(index)).write_bytes(b"abc")
    data = child / "growing"
    data.touch()
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    stop = ctx.Event()
    writer = ctx.Process(target=_append, args=(data, ready, stop))
    writer.start()
    results: Counter[str] = Counter()
    try:
        assert ready.wait(30)
        start = time.monotonic()
        while time.monotonic() < start + 30:
            before = data.stat().st_size
            observed = scan_usage(root)
            after = data.stat().st_size
            if observed.failure:
                assert observed.status == "unknown" and observed.failure.kind == "changed"
                results["changed"] += 1
            else:
                assert observed.status == "compliant" and observed.files == 11
                assert before + 30 <= observed.bytes <= after + 30
                results["complete"] += 1
            time.sleep(0.01)
        assert writer.is_alive()
    finally:
        stop.set()
        writer.join(10)
        if writer.is_alive():
            writer.terminate()
            writer.join(10)
    assert writer.exitcode == 0 and results["complete"] > 0
    written = data.stat().st_size
    assert written > 1
    final = scan_usage(root)
    assert (final.status, final.files, final.bytes) == ("compliant", 11, written + 30)
    print(
        f"round={round_number} elapsed={time.monotonic() - start:.2f}s "
        f"writes={written} scans={dict(results)} final={final.files}/{final.bytes}"
    )
