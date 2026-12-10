"""Fixed, offline command fixture. Only the probe's new managed cwd is writable."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path


def main(mode: str) -> None:
    root = Path.cwd()
    if (
        not root.name.startswith("session-")
        or root.parent.name != "command-workspaces"
        or not root.parents[2].name.startswith("af-failure-lifecycle-")
    ):
        raise ValueError("unexpected fixture directory")
    if mode != "child":
        name = "healthy" if mode == "healthy" else "starts"
        with os.fdopen(os.open(name, os.O_WRONLY | os.O_APPEND), "ab") as stream:
            stream.write(b"1")
    if mode == "healthy":
        return
    if mode == "descendant":
        child = subprocess.Popen(
            [sys.executable, "-I", "-B", __file__, "child"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        ready = Path(f"ready-{child.pid}")
        deadline = time.monotonic() + 8
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        if not ready.exists():
            raise RuntimeError("no child")
        return
    if mode not in {"child", "wait", "nonzero"}:
        raise ValueError("unexpected action")
    pid = str(os.getpid())
    with Path("pending").open("xb") as pending:
        pending.write(pid.encode("ascii"))
    Path("pending").rename(f"ready-{pid}")
    deadline = time.monotonic() + 25
    while not Path("release").exists():
        if time.monotonic() >= deadline:
            raise SystemExit(99)
        time.sleep(0.025)
    if mode == "nonzero":
        raise SystemExit(7)


if __name__ == "__main__":
    main(sys.argv[1])
