from __future__ import annotations

import hashlib
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO

import pytest
from agent.execution_environment import EnvironmentStatus, ManagedEnvironmentError, validation
from agent.execution_environment import PythonEnvironmentProvider as Provider
from agent.execution_environment import python as provider_module


def _inventory(path: Path) -> dict[str, object]:
    path.mkdir()
    (path / "example.py").write_bytes(b"VERSION = 1\n")
    return {
        "files": [{"path": "example.py", "sha256": hashlib.sha256(b"VERSION = 1\n").hexdigest()}]
    }


def test_receipt_is_bound_to_content_identity_and_location(tmp_path: Path) -> None:
    root, cache = tmp_path / "payload", tmp_path / "cache"
    manifest = _inventory(root)
    verify = validation.verify_files
    assert verify(root, manifest, "one", cache) == (1, 0)
    with (root / "example.py").open("rb") as stream:
        reusable = validation._fingerprint(stream) is not None
    assert verify(root, manifest, "one", cache) == ((0, 1) if reusable else (1, 0))
    assert verify(root, manifest, "two", cache) == (1, 0)
    assert verify(root, dict(manifest, version=2), "two", cache) == (1, 0)
    second = tmp_path / "second-installation"
    _inventory(second)
    assert verify(second, dict(manifest, version=2), "two", cache) == (1, 0)


def test_changed_bytes_fail_even_when_size_and_modification_time_match(tmp_path: Path) -> None:
    root, cache = tmp_path / "payload", tmp_path / "cache"
    manifest = _inventory(root)
    assert validation.verify_files(root, manifest, "one", cache) == (1, 0)
    script = root / "example.py"
    original = script.stat()
    script.write_bytes(b"VERSION = 2\n")
    os.utime(script, ns=(original.st_atime_ns, original.st_mtime_ns))
    with pytest.raises(ManagedEnvironmentError):
        validation.verify_files(root, manifest, "one", cache)


def test_incomplete_or_unusable_receipt_rechecks_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, cache = tmp_path / "payload", tmp_path / "cache"
    manifest = _inventory(root)
    verify = validation.verify_files
    assert verify(root, manifest, "one", cache) == (1, 0)
    receipt = cache / "verified.json"
    receipt.write_bytes(receipt.read_bytes().replace(b"example.py", b"example.zz"))
    assert verify(root, manifest, "one", cache) == (1, 0)
    monkeypatch.setattr(validation, "_fingerprint", lambda _: None)
    assert verify(root, manifest, "one", cache) == (1, 0)
    assert verify(root, manifest, "one", cache) == (1, 0)


def test_changed_during_hash_does_not_publish_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, cache = tmp_path / "payload", tmp_path / "cache"
    manifest = _inventory(root)
    fingerprints = iter([[1, 1], [1, 2]])
    monkeypatch.setattr(validation, "_fingerprint", lambda _: next(fingerprints))
    with pytest.raises(ManagedEnvironmentError):
        validation.verify_files(root, manifest, "one", cache)
    assert not (cache / "verified.json").exists()


def test_change_while_reading_cached_member_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, cache = tmp_path / "payload", tmp_path / "cache"
    manifest = _inventory(root)
    monkeypatch.setattr(validation, "_fingerprint", lambda _: [1])
    assert validation.verify_files(root, manifest, "one", cache) == (1, 0)
    states = iter([[1], [2]])
    monkeypatch.setattr(validation, "_fingerprint", lambda _: next(states))
    with pytest.raises(ManagedEnvironmentError):
        validation.verify_files(root, manifest, "one", cache)


@pytest.mark.parametrize("member", ["directory", "receipt.key", "verified.json"])
def test_linked_cache_paths_fall_back_without_writing_through_the_link(
    tmp_path: Path, member: str
) -> None:
    root, cache = tmp_path / "payload", tmp_path / "cache"
    manifest = _inventory(root)
    outside = tmp_path / "outside"
    outside.mkdir()
    if member == "directory":
        link, target = cache, outside
    else:
        cache.mkdir()
        link, target = cache / member, outside / "untouched"
        target.write_bytes(b"k" * 32)
    try:
        link.symlink_to(target, target_is_directory=member == "directory")
    except OSError:
        pytest.skip("symlink creation unavailable on this host")
    assert validation.verify_files(root, manifest, "one", cache) == (1, 0)
    assert validation.verify_files(root, manifest, "one", cache) == (1, 0)
    if member == "directory":
        assert not list(outside.iterdir())
    else:
        assert target.read_bytes() == b"k" * 32


@pytest.mark.parametrize("unsafe", ["../example.py", "/root", "C:/drive", r"..\example.py"])
def test_declared_member_must_be_below_the_payload(tmp_path: Path, unsafe: str) -> None:
    manifest = {"files": [{"path": unsafe, "sha256": "0" * 64}]}
    with pytest.raises(ManagedEnvironmentError):
        validation.verify_files(tmp_path, manifest, "one", tmp_path / "cache")


def test_rechecks_only_the_changed_member(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, cache = tmp_path / "payload", tmp_path / "cache"
    manifest = _inventory(root)
    script = root / "example.py"
    other = root / "other.py"
    other.write_bytes(script.read_bytes())
    entries = manifest["files"]
    assert isinstance(entries, list)
    entries.append(dict(entries[0], path="other.py"))
    original = validation._hashed
    seen: list[str] = []

    def hash_spy(stream: BinaryIO) -> str:
        seen.append(Path(stream.name).name)
        return original(stream)

    with script.open("rb") as stream:
        if validation._fingerprint(stream) is None:
            pytest.skip("filesystem provides no reusable per-file identity")
    monkeypatch.setattr(validation, "_hashed", hash_spy)
    assert validation.verify_files(root, manifest, "one", cache) == (2, 0)
    script.write_bytes(script.read_bytes())
    seen.clear()
    assert validation.verify_files(root, manifest, "one", cache) == (1, 1)
    assert seen == ["example.py"]


def test_new_session_runs_base_immediately_and_only_materializes_for_mutation(
    tmp_path: Path,
) -> None:
    provider = Provider.from_runtime(data_root=tmp_path / "data")
    health = provider.prepare_global()
    assert health.status is EnvironmentStatus.READY
    # The packaged build marks its preinstalled baseline. Use the real test
    # interpreter here so this regression exercises actual process execution.
    provider._packaged_manifest = {"baselineInBase": True}
    first = provider.prepare_session("first", health)
    second = provider.prepare_session("second", health)
    assert first.revision == 0 and first.writable_roots == ()
    assert second.revision == 0 and second.writable_roots == ()
    resolved = provider.resolve_command(first, ("python", "-c", "import json; print(42)"))
    assert resolved is not None
    assert subprocess.check_output(resolved.argv, env=resolved.environment).strip() == b"42"
    assert not list((tmp_path / "data" / "sessions").iterdir())
    query = provider.resolve_command(first, ("pip", "list"))
    assert query is not None and query.writable_roots == ()
    assert not list((tmp_path / "data" / "sessions").iterdir())

    package = provider.resolve_command(first, ("pip", "uninstall", "fixture-189"))
    assert package is not None and package.provider.revision == 1
    assert not (set(package.writable_roots) & set(first.read_only_roots))
    first_exe = package.provider.executable_aliases["python"]
    marker = subprocess.check_output(
        [str(first_exe), "-I", "-c", "import site; print(site.getsitepackages()[-1])"], text=True
    ).strip()
    (Path(marker) / "private_fixture_189.py").write_text("VALUE=1", encoding="utf-8")
    updated = provider.record_command_success(package)
    next_run = provider.prepare_session("first", health)
    assert next_run.revision == updated.revision == package.provider.revision + 1
    # A concurrently bound base snapshot remains pinned. Only the explicit
    # package update and newly prepared runs receive the private environment.
    for view, expected in (
        (first, b"False"),
        (updated, b"True"),
        (next_run, b"True"),
        (second, b"False"),
    ):
        command = provider.resolve_command(
            view,
            (
                "python",
                "-c",
                "import importlib.util; print(importlib.util.find_spec('private_fixture_189') is not None)",
            ),
        )
        assert command is not None
        assert subprocess.check_output(command.argv, env=command.environment).strip() == expected
    assert not provider._session_environment_root("second").exists()


def test_writable_promotion_fails_closed_when_provider_becomes_unavailable(tmp_path: Path) -> None:
    provider = Provider.from_runtime(data_root=tmp_path / "data")
    health = provider.prepare_global()
    provider._packaged_manifest = {"baselineInBase": True}
    session = provider.prepare_session("first", health)
    provider._global_health = None
    with pytest.raises(ManagedEnvironmentError) as error:
        provider.resolve_command(session, ("pip", "install", "example"))
    assert error.value.code == "managed_environment_not_started"
    assert not provider._session_environment_root("first").exists()


def test_active_holds_protect_environment_and_cache_during_maintenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = Provider.from_runtime(data_root=tmp_path / "data")
    health = provider.prepare_global()
    existing = provider.prepare_session("old", health)
    assert existing.shared_cache_root is not None
    cache_file = existing.shared_cache_root / "in-use"
    cache_file.write_bytes(b"cache")
    provider._inactive_overlays_high_bytes = 0
    provider._shared_cache_high_bytes = 1
    provider._shared_cache_target_bytes = 0
    scanned, resume = threading.Event(), threading.Event()
    scan = provider_module._tree_usage

    def hold_scan(path: Path) -> tuple[int, int]:
        counts = scan(path)
        if path == existing.shared_cache_root:
            scanned.set()
            assert resume.wait(5)
        return counts

    monkeypatch.setattr(provider_module, "_tree_usage", hold_scan)
    with ThreadPoolExecutor() as worker:
        cleanup = worker.submit(provider.gc, active_session_keys=frozenset())
        try:
            assert scanned.wait(5)
            with provider.hold_session("old"):
                assert (
                    provider.prepare_session("old", health).writable_roots
                    == existing.writable_roots
                )
                with pytest.raises(RuntimeError, match="active"):
                    provider.release_session("old")
                resume.set()
                result = cleanup.result(timeout=5)
                assert result["overlays_removed"] == result["shared_cache_pruned_bytes"] == 0
                assert existing.writable_roots[0].is_dir() and cache_file.is_file()
        finally:
            resume.set()
    provider.release_session("old")
    assert not existing.writable_roots[0].exists()
