from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / "_lib"))

from build_storage import Storage
from build_storage.discovery import discover
from build_storage.files import MARKER, identity, write_json
from build_storage.legacy_cargo import legacy_identity


@pytest.fixture
def storage(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr("build_storage.discovery.default_build_root", lambda: home / "build")
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    return Storage(repo, control=tmp_path / "control")


def test_historical_and_explicit_roots_are_discovery_only(storage, tmp_path, monkeypatch):
    historical = Path.home() / ".cache/agent-friend"
    debug = historical / "old-target/debug"
    debug.mkdir(parents=True)
    (debug / "binary").write_bytes(b"old")
    extra = tmp_path / "additional"
    extra.mkdir()
    (extra / "binary").write_bytes(b"data")
    with monkeypatch.context() as patch:
        patch.setattr("build_storage.discovery.tree_size", lambda _: pytest.fail("unexpected scan"))
        fast = discover(storage)
    assert fast["complete"] and not fast["summary"]["sizeComplete"]
    assert fast["summary"]["unknownOrStaleCount"] == 1
    assert fast["unmanaged"][0]["bytes"] is None
    assert not fast["unmanaged"][0]["adoptable"]
    report = discover(storage, scan=True, roots=[extra, historical, debug])
    coverage = {row["path"]: row["sources"] for row in report["coverage"]}
    assert coverage[str(historical)] == ["explicit", "historical"]
    assert coverage[str(extra)] == ["explicit"]
    assert report["summary"]["sizeComplete"]
    assert report["summary"]["unmanagedLogicalBytes"] == 7
    assert report["objects"] == []
    assert not storage.control.exists()
    assert not (debug / MARKER).exists()


def test_fallback_package_discovery_offers_verified_preview_without_registration(storage, tmp_path):
    fallback = tmp_path / "backup"
    storage.configure({"fallbackRoots": [str(fallback)]})
    worktree_id = legacy_identity(storage.repo)
    workspace = fallback / "package/work" / storage.repo_id[:12] / worktree_id
    cache = workspace / "build-cache"
    (cache / "cargo-target").mkdir(parents=True)
    receipt = workspace / "workspace-state.json"
    write_json(
        receipt,
        {
            "schemaVersion": 1,
            "worktreeId": worktree_id,
            "repoRoot": str(storage.repo),
            "repoId": storage.repo_id[:12],
        },
    )
    report = discover(storage)
    assert any(
        r["path"] == str(fallback) and r["sources"] == ["fallback"] for r in report["coverage"]
    )
    preview = next(row for row in report["unmanaged"] if row["path"] == str(cache))
    assert preview["adoptable"] and preview["reason"] == "explicit-adoption-required"
    assert preview["adoption"]["source"] == str(receipt)
    assert not preview["adoption"]["adopted"]
    receipt.write_text("{}", encoding="utf-8")
    invalid = discover(storage)
    assert not any(row["adoptable"] for row in invalid["unmanaged"])
    assert not (cache / MARKER).exists() and not storage.records.exists()


def test_review_lists_only_explicit_pins_and_keeps_protection(storage, tmp_path):
    pinned = tmp_path / "candidate"
    with storage.use(pinned, "package-build", retain=True):
        (pinned / "payload").write_bytes(b"1234")
    with storage.use(tmp_path / "other", "package-build", retain=True):
        pass
    object_id = identity(pinned)
    storage.pin(object_id, "keep until acceptance is closed")
    before = storage.record_path(object_id).read_bytes()
    report = discover(storage)
    assert report["summary"]["pinReviewCount"] == 1
    (hold,) = report["pinReview"]
    assert hold["reason"] == "keep until acceptance is closed"
    assert hold["id"] == object_id and hold["path"] == str(pinned)
    assert hold["bytes"] == 4 and hold["state"] == "awaiting-resume"
    assert storage.record_path(object_id).read_bytes() == before
    storage.pin(object_id, None)
    assert discover(storage)["pinReview"] == []


def test_invalid_explicit_root_marks_accounting_incomplete(storage, tmp_path):
    invalid = tmp_path / "file"
    invalid.write_bytes(b"keep")
    report = discover(storage, roots=[invalid])
    assert not report["complete"] and not report["summary"]["sizeComplete"]
    assert report["discoveryErrors"][0]["sources"] == ["explicit"]
    assert invalid.read_bytes() == b"keep"
    assert not storage.control.exists()


def test_cli_status_and_category_inventory_report_same_pins(tmp_path, monkeypatch):
    repo = Path(__file__).resolve().parents[2]
    git_tools = subprocess.check_output(["git", "--exec-path"], text=True).strip()
    monkeypatch.setenv("PATH", os.pathsep.join((git_tools, os.environ["PATH"])))
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
        monkeypatch.setenv(key, str(tmp_path / key))
    storage = Storage(repo)
    target = tmp_path / "retained"
    with storage.use(target, "package-build"):
        pass
    storage.pin(identity(target), "acceptance")
    command = [sys.executable, "-B", str(repo / "scripts/build-storage/run.py")]
    status = json.loads(subprocess.check_output([*command, "status"]))
    filtered = json.loads(
        subprocess.check_output([*command, "inventory", "--category", "package-build"])
    )
    assert status["pinReview"] == filtered["pinReview"]
    assert status["pinReview"][0]["id"] == identity(target)
