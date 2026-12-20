from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent.computer_use import transport, vendor

sys.path.insert(0, str(Path(__file__).parent))
import runtime_entry
from vendor import cua_driver


def test_official_windows_driver_pin_and_notices() -> None:
    lock = cua_driver.load_lock()
    assert vendor.DRIVER_VERSION == lock["version"] == "0.77.1"
    assert lock["archive"]["sha256"] == (
        "4c2aeeac1e755e955a9f361be066b3c731438ab617344736199e7e8bb6961f7b"
    )
    assert lock["archive"]["url"].endswith(
        "/cua-driver-rs-v0.77.1/cua-driver-rs-0.77.1-windows-x86_64-binary.zip"
    )
    assert vendor.DRIVER_SHA256 == (
        "87f39b2c08dae07ef3e4a228666942a90e96d7cb63ca5e884d4a1d1fece4aee8"
    )
    for entry in lock["notices"]:
        assert "/d1e7dc7e4111cf2eaab6a021a9e7ea72574e6558/" in entry["url"]
        assert len(bytes.fromhex(entry["sha256"])) == 32


@pytest.fixture
def payload(tmp_path: Path, monkeypatch):
    lock = cua_driver.load_lock()
    cache = tmp_path / f"cua-driver-downloads-{vendor.DRIVER_VERSION}"
    cache.mkdir()
    archive = cache / lock["archive"]["filename"]
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(vendor.DRIVER_FILENAME, b"binary")
        z.writestr("cua-driver-uia.exe", b"do not stage")
        z.writestr("../extra.exe", b"do not extract")
    for entry in lock["notices"]:
        (cache / entry["filename"]).write_bytes(b"test notices")
    for entry in [lock["archive"], *lock["notices"]]:
        data = (cache / entry["filename"]).read_bytes()
        entry.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
    lock_path = tmp_path / "fixture.json"
    lock_path.write_bytes((json.dumps(lock) + "\n").encode())
    monkeypatch.setattr(cua_driver, "LOCK_PATH", lock_path)
    monkeypatch.setattr(vendor, "DRIVER_SIZE", 6)
    monkeypatch.setattr(vendor, "DRIVER_SHA256", hashlib.sha256(b"binary").hexdigest())
    monkeypatch.setattr(vendor, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(vendor.platform, "machine", lambda: "AMD64")
    monkeypatch.setenv("AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT", str(tmp_path))
    return archive


def test_offline_preparation_checks_download_and_extracted_driver(
    tmp_path: Path, payload: Path, monkeypatch
) -> None:
    destination = vendor.source_payload(tmp_path)
    original = payload.read_bytes()
    payload.write_bytes(b"!" + original[1:])
    with pytest.raises(RuntimeError, match="offline"):
        cua_driver.stage_for_package(destination, cache_base=tmp_path, offline=True)
    assert not destination.exists() and not vendor.driver_available()
    payload.write_bytes(original)
    monkeypatch.setattr(vendor, "DRIVER_SHA256", "a" * 64)
    with pytest.raises(RuntimeError, match="invalid"):
        cua_driver.stage_for_package(destination, cache_base=tmp_path, offline=True)
    assert not destination.exists()


def test_source_has_no_path_fallback_and_rechecks_integrity(
    tmp_path: Path, payload: Path, monkeypatch
) -> None:
    (tmp_path / vendor.DRIVER_FILENAME).write_bytes(b"binary")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert not vendor.driver_available() and vendor.driver_executable() is None
    destination = vendor.source_payload(tmp_path)
    cua_driver.stage_for_package(destination, cache_base=tmp_path, offline=True)
    assert {f.name for f in destination.iterdir()} == {
        "vendor-lock.json",
        "LICENSE.md",
        "THIRD_PARTY_NOTICES.md",
        vendor.DRIVER_FILENAME,
    }
    assert not (tmp_path / "extra.exe").exists()
    executable = destination / vendor.DRIVER_FILENAME
    assert vendor.driver_available() and vendor.driver_executable() == executable
    lock = cua_driver.LOCK_PATH
    lock.write_bytes(lock.read_bytes().replace(b"\n", b"\r\n"))
    cua_driver.verify(destination)
    (destination / "LICENSE.md").write_bytes(b"wrong")
    with pytest.raises(RuntimeError, match="SHA-256"):
        cua_driver.verify(destination)
    executable.write_bytes(b"broken")
    assert vendor.driver_executable() is None
    with pytest.raises(RuntimeError, match="invalid"):
        cua_driver.verify(destination)


def test_frozen_doctor_requires_own_driver_and_exercises_protocol(
    tmp_path: Path, payload: Path, monkeypatch
) -> None:
    cua_driver.stage_for_package(vendor.source_payload(tmp_path), cache_base=tmp_path, offline=True)
    runtime = tmp_path / "runtime"
    launcher = runtime / "python" / "agent-friend-runtime.exe"
    frozen = SimpleNamespace(platform="win32", frozen=True, executable=str(launcher))
    monkeypatch.setattr(vendor, "sys", frozen)
    monkeypatch.setattr(runtime_entry, "sys", frozen)
    with pytest.raises(RuntimeError, match="Cua Driver"):
        runtime_entry._smoke_computer_driver()

    destination = runtime / "vendor" / "cua-driver"
    cua_driver.stage_for_package(destination, cache_base=tmp_path, offline=True)
    calls = []
    monkeypatch.setattr(transport, "check_driver", calls.append)
    assert runtime_entry._smoke_computer_driver() == {
        "version": vendor.DRIVER_VERSION,
        "stdio_discovery": True,
    }
    assert calls == [destination / vendor.DRIVER_FILENAME]
    monkeypatch.setattr(vendor.platform, "machine", lambda: "arm64")
    assert not vendor.driver_available() and vendor.driver_executable() is None
