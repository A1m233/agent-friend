from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from agent.command_runtime.windows_probe import prepare_probe_command


@pytest.mark.skipif(os.name != "nt", reason="requires Windows CMD and directory ACLs")
@pytest.mark.parametrize(
    ("writable", "allow_write", "expected_exit"),
    [(True, True, 0), (False, False, 0), (True, False, 29), (False, True, 30)],
)
def test_real_cmd_proves_access_and_reports_identity(
    tmp_path: Path, writable: bool, allow_write: bool, expected_exit: int
) -> None:
    workdir = tmp_path / "probe with spaces"
    workdir.mkdir()
    system_root = Path(os.environ["SYSTEMROOT"])
    system32 = system_root / "System32"
    argv = prepare_probe_command(workdir, system_root, writable=writable)
    # Only deny FILE_ADD_FILE on this fresh directory; its script stays readable.
    acl = [str(system32 / "icacls.exe"), str(workdir)]
    if not allow_write:
        subprocess.run([*acl, "/deny", "*S-1-1-0:(WD)"], capture_output=True, check=True)
    try:
        result = subprocess.run(argv, cwd=workdir, capture_output=True, timeout=10, check=False)
    finally:
        if not allow_write:
            subprocess.run([*acl, "/remove:d", "*S-1-1-0"], capture_output=True, check=True)

    assert (workdir / "af-probe-write.txt").is_file() == allow_write
    assert result.returncode == expected_exit
    if expected_exit:
        assert b"agent-friend-sandbox-ready" not in result.stdout
    else:
        identity = subprocess.check_output([str(system32 / "whoami.exe")]).strip()
        assert result.stdout.splitlines() == [b"agent-friend-sandbox-ready", identity]
