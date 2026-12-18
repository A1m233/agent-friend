"""Cross-process writer and supervisor handoff, with no production data or credentials."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import portalocker
import pytest
from runtime_config.cli import main as credentials
from runtime_config.maintenance import OWNER_ENV, DataAccessError, bridge_access, data_access

OPERATION = "1700000000000-0123456789abcdef"


def test_process_ownership_and_crash_release(tmp_path: Path) -> None:
    # Independent interpreters must agree even if a writer never ran its cleanup.
    probe = """
import os
import sys
from pathlib import Path
from runtime_config.maintenance import bridge_access, data_access
root = Path(sys.argv[1])
with bridge_access(root, migration_only=False), data_access(root):
    print("holding", flush=True)
    sys.stdin.readline()
    os._exit(9)
"""
    env = {**os.environ, "AGENT_FRIEND_DATA_DIR": str(tmp_path)}
    env.pop(OWNER_ENV, None)
    with subprocess.Popen(
        [sys.executable, "-B", "-c", probe, str(tmp_path)],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "holding"
        try:
            with data_access(tmp_path):
                pass
            with (
                pytest.raises(DataAccessError, match="bridge_already_running"),
                bridge_access(tmp_path, migration_only=False),
            ):
                pytest.fail("a second production bridge must not open the same profile")
            with (
                pytest.raises(portalocker.exceptions.AlreadyLocked),
                portalocker.Lock(tmp_path / ".maintenance" / "data.lock", "a+b", timeout=0),
            ):
                pytest.fail("the old writer still holds the data root")
        finally:
            child.communicate(input="exit\n", timeout=10)
        assert child.returncode == 9
    with bridge_access(tmp_path, migration_only=False) as owner:
        assert owner is None
    with portalocker.Lock(tmp_path / ".maintenance" / "data.lock", "a+b", timeout=0):
        pass


def test_only_live_supervisor_can_delegate_to_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / ".maintenance"
    directory.mkdir()
    marker = directory / "owner.sha256"
    marker.write_text(hashlib.sha256(b"live").hexdigest(), encoding="ascii")
    held = portalocker.Lock(directory / "data.lock", "a+b", timeout=0)
    with held:
        for management, token in [(False, None), (True, None), (False, "live"), (True, "old")]:
            if token:
                monkeypatch.setenv(OWNER_ENV, token)
            with pytest.raises(DataAccessError), bridge_access(tmp_path, migration_only=management):
                pytest.fail("ordinary or stale process admitted during replacement")
            assert OWNER_ENV not in os.environ
        monkeypatch.setenv(OWNER_ENV, "live")
        with bridge_access(tmp_path, migration_only=True) as authorized:
            assert OWNER_ENV not in os.environ
            assert authorized is not None and authorized()
            marker.write_text(hashlib.sha256(b"new").hexdigest(), encoding="ascii")
            assert not authorized()
            marker.write_text(hashlib.sha256(b"live").hexdigest(), encoding="ascii")
            assert authorized()
            # A crashed supervisor leaves the correct marker but no live exclusive lock.
            held.release()
            assert not authorized()
    monkeypatch.setenv(OWNER_ENV, "live")
    with pytest.raises(DataAccessError), bridge_access(tmp_path, migration_only=True):
        pytest.fail("a marker left after a crash is insufficient")


@pytest.mark.parametrize(
    "payload",
    [
        b'{"schemaVersion":1,"phase":"settingsApplied"}',
        b'{"schemaVersion":1,"phase":"rollingBack","phase":"completed"}',
        b'{"schemaVersion":true,"phase":"completed"}',
        b'{"schemaVersion":2,"phase":"rolledBack"}',
        b'{"schemaVersion":3,"phase":"completed"}',
        b'{"schemaVersion":1,"phase":"other"}',
        b"not json",
    ],
)
def test_unresolved_or_damaged_journal_is_preserved(tmp_path: Path, payload: bytes) -> None:
    journal = tmp_path / "migration" / OPERATION / "journal.json"
    journal.parent.mkdir(parents=True)
    journal.write_bytes(payload)
    with pytest.raises(DataAccessError, match="migration_recovery_required"), data_access(tmp_path):
        pytest.fail("ordinary work started before recovery")
    assert journal.read_bytes() == payload


@pytest.mark.parametrize("phase", ["completed", "rolledBack"])
def test_staging_and_settled_operations_are_harmless(tmp_path: Path, phase: str) -> None:
    root = tmp_path / "migration"
    (root / "staged").mkdir(parents=True)
    step = {"name": "sessions", "incoming": True, "digest": "c" * 64}
    for operation, payload in [
        ("old", {"schemaVersion": 1, "phase": phase}),
        (
            OPERATION,
            {
                "schemaVersion": 2,
                "phase": phase,
                "operationId": OPERATION,
                "backupId": "a" * 64,
                "snapshotId": "b" * 64,
                "review": None,
                "moving": False,
                "cursor": 1 if phase == "completed" else 0,
                "localStep": "verified" if phase == "completed" else "files",
                "steps": [step],
            },
        ),
    ]:
        path = root / operation
        path.mkdir()
        (path / "journal.json").write_text(json.dumps(payload), encoding="utf-8")
    with data_access(tmp_path):
        assert len(list(root.iterdir())) == 3
    # Changing just the terminal label must not turn an unfinished move into
    # an admissible migration. Keep both the source and the backup intact.
    journal = root / OPERATION / "journal.json"
    terminal = json.loads(journal.read_text(encoding="utf-8"))
    for change in (
        {"cursor": 1 - terminal["cursor"]},
        {"moving": True},
        {"operationId": OPERATION + "0"},
        {"backupId": "missing"},
        {"steps": [None]},
        {"localStep": "settings"},
        {"localStep": "files" if phase == "completed" else "verified"},
        {"steps": [{**step, "name": "avatar-models/BUILTIN"}]},
        {"steps": [{**step, "name": "avatar-models/../elsewhere"}]},
        {"steps": [{**step, "name": "unknown"}]},
        {"steps": [step, step], "cursor": 2 if phase == "completed" else 0},
        {
            "steps": [step, {**step, "incoming": False}],
            "cursor": 2 if phase == "completed" else 0,
        },
    ):
        journal.write_text(json.dumps({**terminal, **change}), encoding="utf-8")
        with (
            pytest.raises(DataAccessError, match="migration_recovery_required"),
            data_access(tmp_path),
        ):
            pytest.fail("unconfirmed state must block ordinary writes")


@pytest.mark.parametrize("name", ["old", "recovery-discarded"])
def test_journal_missing_after_move_denies_admission(tmp_path: Path, name: str) -> None:
    original = tmp_path / "migration" / OPERATION / name / "original"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"retained")
    with pytest.raises(DataAccessError, match="migration_recovery_required"), data_access(tmp_path):
        pytest.fail("missing journal does not make a partial swap safe")
    assert original.read_bytes() == b"retained"


@pytest.mark.parametrize(
    ("name", "mode", "attributes"),
    [
        ("migration", stat.S_IFDIR, 0x400),
        (f"migration/{OPERATION}", stat.S_IFLNK, 0),
        (f"migration/{OPERATION}/journal.json", stat.S_IFREG, 0x400),
    ],
)
def test_journal_links_are_never_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, mode: int, attributes: int
) -> None:
    operation = tmp_path / "migration" / OPERATION
    operation.mkdir(parents=True)
    link = tmp_path / name
    real_lstat = Path.lstat

    def lstat(path: Path) -> os.stat_result:
        # Exercise both platform checks even on machines that cannot create links.
        if path == link:
            return Mock(st_mode=mode, st_file_attributes=attributes, spec=os.stat_result)
        return real_lstat(path)

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(DataAccessError, match="migration_recovery_required"), data_access(tmp_path):
        pytest.fail("linked transaction accepted")


def test_credential_writes_require_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path))
    store = Mock()
    monkeypatch.setattr("runtime_config.cli.KeyringSource", store)
    directory = tmp_path / ".maintenance"
    directory.mkdir()
    with portalocker.Lock(directory / "data.lock", "a+b", timeout=0):
        assert credentials(["delete", "DEEPSEEK_API_KEY"]) == 1
        store.assert_not_called()
    assert credentials(["delete", "DEEPSEEK_API_KEY"]) == 0
    store.return_value.delete.assert_called_once_with("DEEPSEEK_API_KEY")
