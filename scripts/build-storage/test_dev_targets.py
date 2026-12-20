"""Exercise dev preparation and native entry points with isolated volumes and fake binaries."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / "_lib"))
sys.path.append(str(Path(__file__).resolve().parents[1] / "dev"))

import dependency_storage
from build_storage import Storage
from build_storage.execution import cargo_target
from build_storage.files import GIB, MARKER

SCRIPTS = Path(__file__).resolve().parents[1]


def runner(script):
    spec = importlib.util.spec_from_file_location(script, SCRIPTS / script / "run.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    repo = tmp_path / "source"
    (repo / ".git").mkdir(parents=True)
    storage = Storage(repo, control=tmp_path / "control", common=repo / ".git")
    storage.configure(
        {"buildRoot": str(tmp_path / "primary"), "fallbackRoots": [str(tmp_path / "alternate")]}
    )

    def volume(path):
        if path.is_relative_to(tmp_path / "primary"):
            return "primary", GIB
        return "other", 160 * GIB

    monkeypatch.setattr("build_storage.policy.volume", volume)
    monkeypatch.setattr("build_storage.store.volume", volume)
    monkeypatch.setattr(dependency_storage, "Storage", lambda root: storage)
    return storage


@pytest.mark.parametrize("mode", ["web", "tauri"])
def test_launcher_survives_build_cache_collection_until_lease_release(
    storage, tmp_path, monkeypatch, capsys, mode
):
    launcher = runner("desktop-application")
    guard = launcher.runtime_guard
    state = tmp_path / "lease"
    monkeypatch.setattr(guard, "runtime_state_dir", lambda: state)
    monkeypatch.setattr(guard, "process_start_id", lambda pid: f"owner-{pid}")
    monkeypatch.setattr(
        guard, "list_processes", lambda: [SimpleNamespace(pid=os.getpid(), ppid=42)]
    )
    manager = guard.RuntimeManager(guard.RuntimeContext(launcher.ROOT, mode, [], "repo", "main"))
    manager._write_lease(42)
    # The Tauri override is not a shared target for the launcher.
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "tauri"))

    def compile_binary(command, **kwargs):
        target = Path(command[command.index("--target-dir") + 1])
        assert target.is_relative_to(tmp_path / "alternate")
        assert (target / MARKER).exists()
        inventory = storage.inventory()
        assert inventory["objects"][0]["state"] == "running"
        volumes = inventory["reservations"][0]["volumes"]
        assert {p["role"] for v in volumes for p in v["paths"]} == {
            "dev-launcher",
            "desktop-launcher",
        }
        (target / "debug").mkdir()
        (target / "debug" / guard.LAUNCHER_NAME).write_bytes(b"fixture")

    monkeypatch.setattr(
        launcher, "subprocess", SimpleNamespace(run=compile_binary, check_output=lambda _: b"{}")
    )
    assert launcher.build_launcher(storage, "ensure", 42) == 0
    executable = Path(capsys.readouterr().out.strip())
    assert executable.is_relative_to(state)
    (record,) = storage.inventory()["objects"]
    assert record["category"] == "dev"
    assert record["purpose"] == "desktop-launcher"
    assert manager._load_lease()["storageOperationId"] == record["operationId"]
    if mode == "tauri":
        with cargo_target(storage, "dev") as (target, runtime):
            assert target == tmp_path / "tauri"
            guard.bind_storage_operation(launcher.ROOT, 42, runtime["operationId"])
            assert manager._load_lease()["storageOperationId"] == runtime["operationId"]
            assert manager._load_lease()["launcher"]
    storage.delete(record)
    assert executable.read_bytes() == b"fixture"
    manifest = executable.with_suffix(".identity.json")
    assert json.loads(manifest.read_text(encoding="utf-8"))["identity"] == {}
    assert manager.release(999).code == 0
    assert executable.exists() and manifest.exists()
    if mode == "web":
        manifest.write_bytes(b"modified")
    assert manager.release(42).code == 0
    assert executable.exists() == (mode == "web")
    assert manifest.exists() == (mode == "web")


def test_launcher_refuses_foreign_owner_before_compilation(storage, tmp_path, monkeypatch):
    launcher = runner("desktop-application")
    guard = launcher.runtime_guard
    monkeypatch.setattr(guard, "runtime_state_dir", lambda: tmp_path)
    monkeypatch.setattr(guard, "process_start_id", lambda pid: f"owner-{pid}")
    monkeypatch.setattr(guard, "list_processes", lambda: [])
    ctx = guard.RuntimeContext(launcher.ROOT, "web", [], "repo", "main")
    guard.RuntimeManager(ctx)._write_lease(111)
    monkeypatch.setattr(launcher, "compile_and_verify", lambda *a: pytest.fail("unexpected build"))
    with pytest.raises(RuntimeError, match="active runtime lease"):
        launcher.build_launcher(storage, "ensure", 112)
    assert not storage.inventory()["reservations"]


def test_fixed_dependency_reserves_only_a_cold_cache(storage, tmp_path, monkeypatch):
    module = runner("command-runtime")
    cold = True

    def verify(root):
        if cold:
            raise RuntimeError("cache miss")
        return tmp_path / "fixture"

    def prepare(root, *, cache_base):
        nonlocal cold
        (reservation,) = storage.inventory()["reservations"]
        assert reservation["volumes"][0]["paths"][0]["role"] == "command-runtime"
        assert cache_base == tmp_path / "dependency"
        cold = False
        return tmp_path / "fixture"

    monkeypatch.setattr(module, "_source_cache_base", lambda: tmp_path / "dependency")
    monkeypatch.setattr(module, "_verify_source_runtime", verify)
    monkeypatch.setattr(module, "prepare", prepare)
    assert module.ensure_source_runtime(storage.repo, dev_storage=True) == tmp_path / "fixture"
    assert not storage.inventory()["reservations"]
    monkeypatch.setattr(dependency_storage, "Storage", lambda *_: pytest.fail("unexpected growth"))
    assert module.ensure_source_runtime(storage.repo, dev_storage=True) == tmp_path / "fixture"


def test_dev_execution_environment_accounts_for_fixed_cache_and_probe(
    storage, tmp_path, monkeypatch
):
    module = runner("execution-environment")
    monkeypatch.setattr(
        module, "os", SimpleNamespace(name="nt", environ={"LOCALAPPDATA": str(tmp_path)})
    )
    monkeypatch.setattr(sys, "argv", ["run.py", "prepare", "--dev-storage"])

    def stage(*args, **kwargs):
        (reservation,) = storage.inventory()["reservations"]
        roles = {item["role"] for v in reservation["volumes"] for item in v["paths"]}
        assert roles == {"managed-python", "native-tools", "managed-python-probe"}
        args[-1].mkdir(parents=True)

    monkeypatch.setattr(module.managed_python, "stage_for_package", stage)
    monkeypatch.setattr(module.native_tools, "stage_for_package", stage)
    monkeypatch.setattr(module.cua_driver, "stage_for_package", stage)
    monkeypatch.setattr(module.managed_python, "verify_prepared", lambda *_: None)
    monkeypatch.setattr(module.native_tools, "verify", lambda *_: None)
    monkeypatch.setattr(module.cua_driver, "verify", lambda *_: None)
    module.main()
    assert not storage.inventory()["reservations"]
    monkeypatch.setattr(dependency_storage, "Storage", lambda *_: pytest.fail("unexpected growth"))
    module.main()


def test_pre_driver_cache_only_needs_the_driver(storage, tmp_path, monkeypatch, capsys):
    module = runner("execution-environment")
    monkeypatch.setattr(
        module, "os", SimpleNamespace(name="nt", environ={"LOCALAPPDATA": str(tmp_path)})
    )
    identity = hashlib.sha256(
        module.managed_python.LOCK_PATH.read_bytes() + module.native_tools.LOCK_PATH.read_bytes()
    ).hexdigest()
    root = tmp_path / "agent-friend" / "dev-cache" / "execution-environment" / identity
    (root / "python").mkdir(parents=True)
    (root / "native").mkdir()

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected replacement of an existing Python/native cache")

    def stage(destination, *, cache_base, offline):
        (reservation,) = storage.inventory()["reservations"]
        (entry,) = reservation["volumes"][0]["paths"]
        assert entry["role"] == "native-tools" and entry["requiredBytes"] == GIB // 8
        assert destination == module.source_payload(root)
        destination.mkdir()

    monkeypatch.setattr(module.managed_python, "stage_for_package", unexpected)
    monkeypatch.setattr(module.native_tools, "stage_for_package", unexpected)
    monkeypatch.setattr(module.managed_python, "verify_prepared", lambda *_: None)
    monkeypatch.setattr(module.native_tools, "verify", lambda *_: None)
    monkeypatch.setattr(module.cua_driver, "stage_for_package", stage)
    monkeypatch.setattr(module.cua_driver, "verify", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["run.py", "prepare", "--dev-storage"])
    module.main()
    assert Path(capsys.readouterr().out.strip()) == root


def test_optional_driver_download_does_not_abort_dev_or_pass_explicit_verification(
    storage, tmp_path, monkeypatch, capsys
):
    module = runner("execution-environment")
    monkeypatch.setattr(
        module, "os", SimpleNamespace(name="nt", environ={"LOCALAPPDATA": str(tmp_path)})
    )

    def stage(*args, **kwargs):
        args[-1].mkdir(parents=True, exist_ok=True)

    def download(*args, **kwargs):
        raise OSError("network unavailable")

    monkeypatch.setattr(module.managed_python, "stage_for_package", stage)
    monkeypatch.setattr(module.native_tools, "stage_for_package", stage)
    monkeypatch.setattr(module.managed_python, "verify_prepared", lambda *_: None)
    monkeypatch.setattr(module.native_tools, "verify", lambda *_: None)
    monkeypatch.setattr(module.cua_driver, "stage_for_package", download)
    monkeypatch.setattr(sys, "argv", ["run.py", "prepare", "--dev-storage"])
    module.main()
    output = capsys.readouterr()
    assert "Computer use disabled" in output.err
    assert Path(output.out.strip()).is_dir()
    monkeypatch.setattr(sys, "argv", ["run.py", "prepare"])
    with pytest.raises(OSError, match="network unavailable"):
        module.main()
    monkeypatch.setattr(sys, "argv", ["run.py", "verify"])
    with pytest.raises(RuntimeError, match="missing or invalid"):
        module.main()


def test_rust_check_honors_override_for_both_stages(storage, tmp_path, monkeypatch):
    module = runner("rust-check")
    target = tmp_path / "explicit"
    monkeypatch.setenv("CARGO_TARGET_DIR", str(target))
    monkeypatch.setattr(module, "Storage", lambda *_: storage)
    observed = []

    def run(command, *, env, **kwargs):
        assert env["CARGO_TARGET_DIR"] == str(target)
        assert storage.inventory()["objects"][0]["state"] == "running"
        observed.append(command[1])

    monkeypatch.setattr(module, "subprocess", SimpleNamespace(run=run))
    monkeypatch.setattr(sys, "argv", ["run.py", "--target-dir=ignored"])
    with pytest.raises(ValueError, match="CARGO_TARGET_DIR"):
        module.main()
    assert not storage.inventory()["objects"]
    monkeypatch.setattr(sys, "argv", ["run.py"])
    assert module.main() == 0
    assert observed == ["fmt", "test", "check"]
    assert storage.inventory()["objects"][0]["state"] == "idle"


@pytest.mark.parametrize("explicit", [True, False])
def test_runtime_units_keep_the_selected_target_through_both_runs(
    storage, tmp_path, monkeypatch, explicit
):
    module = runner("tauri-runtime-regression")
    target = tmp_path / "explicit"
    if explicit:
        monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "ignored"))
    monkeypatch.setattr(module, "Storage", lambda *_: storage)
    observed = []

    def run(command, **kwargs):
        if command[1] == "metadata":
            package = {
                "name": "tauri-runtime-wry",
                "version": "2.11.2",
                "manifest_path": str(module.VENDOR),
            }
            return SimpleNamespace(returncode=0, stdout=json.dumps({"packages": [package]}))
        assert storage.inventory()["objects"][0]["state"] == "running"
        observed.append(Path(command[command.index("--target-dir") + 1]))

    monkeypatch.setattr(module, "subprocess", SimpleNamespace(run=run))
    monkeypatch.setattr(
        sys, "argv", ["run.py", "unit", *(["--target-dir", str(target)] if explicit else [])]
    )
    module.main()
    assert len(observed) == 2 and observed[0] == observed[1]
    if explicit:
        assert observed[0] == target
    else:
        assert observed[0].is_relative_to(tmp_path / "alternate")
