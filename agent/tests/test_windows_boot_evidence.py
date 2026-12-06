from __future__ import annotations

import base64
import subprocess
import sys
from types import SimpleNamespace

import pytest
from agent.command_runtime.lifecycle import boot


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stand-in for DPAPI so comparison policy is exercised on every platform."""
    monkeypatch.setattr(boot, "sys", SimpleNamespace(platform="win32"))

    def local_only(data: bytes, *, protect: bool) -> bytes:
        if protect:
            return b"fixture-computer:" + data
        if not data.startswith(b"fixture-computer:"):
            raise OSError("foreign machine")
        return data.removeprefix(b"fixture-computer:")

    monkeypatch.setattr(boot, "_machine_dpapi", local_only)


def observe(monkeypatch: pytest.MonkeyPatch, loader_id: int, creation: int) -> str:
    monkeypatch.setattr(boot, "_loader_boot_id", lambda: loader_id)
    monkeypatch.setattr(boot, "_system_creation_time", lambda: creation)
    value = boot.capture_boot_observation()
    assert value is not None
    return value


@pytest.mark.parametrize(
    ("loader_id", "creation", "relation"),
    [(11, 888, "same"), (12, 888, "unknown"), (11, 444, "unknown"), (12, 444, "changed")],
)
def test_kernel_lifetime_requires_both_observations(
    monkeypatch: pytest.MonkeyPatch, machine: None, loader_id: int, creation: int, relation: str
) -> None:
    previous = observe(monkeypatch, 11, 888)
    current = observe(monkeypatch, loader_id, creation)
    assert boot.compare_boot_observations(previous, current) == relation


@pytest.mark.parametrize(
    ("api", "failure"),
    [
        ("_loader_boot_id", OSError("information class unavailable")),
        ("_system_creation_time", subprocess.TimeoutExpired("CIM", 5)),
        ("_system_creation_time", ValueError("missing creation date")),
        ("_machine_dpapi", OSError("DPAPI unavailable")),
    ],
)
def test_capture_with_missing_evidence(
    monkeypatch: pytest.MonkeyPatch, machine: None, api: str, failure: Exception
) -> None:
    observe(monkeypatch, 4, 123)

    def fail(*args: object, **kwargs: object) -> int:
        raise failure

    monkeypatch.setattr(boot, api, fail)
    assert boot.capture_boot_observation() is None


@pytest.mark.parametrize(("loader_id", "creation"), [(0, 22), (1, 0)])
def test_capture_rejects_zero_fields(
    monkeypatch: pytest.MonkeyPatch, machine: None, loader_id: int, creation: int
) -> None:
    monkeypatch.setattr(boot, "_loader_boot_id", lambda: loader_id)
    monkeypatch.setattr(boot, "_system_creation_time", lambda: creation)
    assert boot.capture_boot_observation() is None


def test_non_windows_never_attempts_to_capture_or_unseal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(boot, "sys", SimpleNamespace(platform="linux"))
    assert boot.capture_boot_observation() is None
    assert boot.compare_boot_observations("unavailable", "unavailable") == "unknown"


def test_copied_foreign_or_damaged_capsules_cannot_prove_reboot(
    monkeypatch: pytest.MonkeyPatch, machine: None
) -> None:
    current = observe(monkeypatch, 9, 66)
    for invalid in (
        "different-version",
        "dpapi-v1:?",
        "dpapi-v1:" + "A" * 65536,
        "dpapi-v1:" + base64.b64encode(b"other-machine").decode(),
        "dpapi-v1:" + base64.b64encode(b"fixture-computer:bad-payload").decode(),
    ):
        assert boot.compare_boot_observations(invalid, current) == "unknown"
        assert boot.compare_boot_observations(invalid, invalid) == "unknown"


def test_wmi_creation_is_independent_of_timezone_and_rejects_unspecified_fields() -> None:
    expected = boot._creation_microseconds(b"20261101083000.123456+000")
    assert boot._creation_microseconds(b"20261101013000.123456-420") == expected
    for malformed in (b"", b"20261101******.123456+000", b"20990231000000.000000+000"):
        with pytest.raises(ValueError):
            boot._creation_microseconds(malformed)


@pytest.mark.skipif(sys.platform != "win32", reason="uses local Windows CIM and machine DPAPI")
def test_new_process_on_same_windows_boot_can_validate_previous_observation() -> None:
    previous = boot.capture_boot_observation()
    assert previous is not None
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from agent.command_runtime.lifecycle import boot; "
            "now=boot.capture_boot_observation(); "
            "print(boot.compare_boot_observations(sys.stdin.read(), now) if now else 'unknown')",
        ],
        input=previous,
        capture_output=True,
        text=True,
        check=True,
        timeout=45,
    )
    assert child.stdout.strip() == "same"
