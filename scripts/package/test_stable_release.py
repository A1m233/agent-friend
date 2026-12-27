"""Exercise stable source selection with a local Git remote and synthetic artifacts."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import dispatch
import pytest
import releases
import source_checkout
from test_guide_baseline import _git, _product_repo
from test_native_symbols import attach_symbols, sample_binaries
from test_package import PACKAGE_DIR, _load, _release_manifest


@pytest.fixture
def product(tmp_path):
    repo = _product_repo(tmp_path)
    bare = tmp_path / "origin.git"
    _git(repo, "init", "--bare", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "origin", "HEAD:refs/heads/main")
    return repo


def test_pin_accepts_detached_head_and_isolates_a_moving_main(product, monkeypatch):
    _git(product, "checkout", "--detach")
    pin = source_checkout.fetch_release_main(product)
    assert pin["commit"] == _git(product, "rev-parse", "HEAD")
    monkeypatch.setenv(source_checkout.OWNER_ENV, str(product))
    (product / "unrelated.txt").write_text("later change", encoding="utf-8")
    _git(product, "commit", "-am", "advance main")
    _git(product, "push", "origin", "HEAD:refs/heads/main")
    (product / "untracked").touch()
    with source_checkout.release_checkout(product, pin) as checkout:
        assert (checkout / "unrelated.txt").read_text("utf-8") == "clean\n"
        assert not (checkout / "untracked").exists()
        assert source_checkout.release_checkout_source(checkout) == pin
        (checkout / "unrelated.txt").write_text("drift", encoding="utf-8")
        with pytest.raises(RuntimeError, match="clean worktree"):
            source_checkout.release_checkout_source(checkout)
    assert not checkout.exists()


@pytest.mark.parametrize("reason", ["ahead", "behind", "dirty", "untracked", "offline"])
def test_rejected_source_never_enters_storage_or_build(product, monkeypatch, reason):
    monkeypatch.setattr(dispatch, "ROOT", product)
    monkeypatch.setattr(dispatch, "maybe_relay", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["dispatch.py", "all", "--release"])
    monkeypatch.setattr(dispatch.subprocess, "call", lambda *a, **kw: pytest.fail("build started"))
    if reason in {"ahead", "behind"}:
        old = _git(product, "rev-parse", "HEAD")
        _git(product, "commit", "--allow-empty", "-m", "advance")
        if reason == "behind":
            _git(product, "push", "origin", "HEAD:refs/heads/main")
            _git(product, "checkout", "--detach", old)
    elif reason == "dirty":
        (product / "unrelated.txt").write_text("changed", encoding="utf-8")
        _git(product, "add", "unrelated.txt")
    elif reason == "untracked":
        (product / "untracked").touch()
    else:
        _git(product, "remote", "set-url", "origin", str(product / "missing.git"))
    with pytest.raises(RuntimeError, match="stable-source:"):
        dispatch.main()


def test_dispatch_passes_pinned_worktree_and_rejects_direct_run(product, monkeypatch):
    monkeypatch.setattr(dispatch, "ROOT", product)
    monkeypatch.setattr(dispatch, "maybe_relay", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["dispatch.py", "runtime", "--release"])
    monkeypatch.delenv(source_checkout.OWNER_ENV, raising=False)
    with pytest.raises(RuntimeError, match="isolated release checkout"):
        source_checkout.release_checkout_source(product)
    invocations = []

    def select(args):
        invocations.append("preflight")
        return [*args, "--state-dir", str(product.parent / "selected")]

    monkeypatch.setattr(dispatch, "_select_build_roots", select)

    def invoke(command, *, cwd, env=None):
        assert cwd == product
        assert command[-2:] == ["--state-dir", str(product.parent / "selected")]
        checkout = Path(command[command.index("--project") + 1])
        assert checkout != product and env[source_checkout.OWNER_ENV] == str(product)
        monkeypatch.setenv(source_checkout.OWNER_ENV, str(product))
        pin = source_checkout.release_checkout_source(checkout)
        assert pin["commit"] == _git(product, "rev-parse", "HEAD")
        invocations.append("runtime")
        return 0

    monkeypatch.setattr(dispatch.subprocess, "call", invoke)
    assert dispatch.main() == 0
    assert invocations == ["preflight", "runtime"]


@pytest.mark.parametrize(
    "args",
    [
        ["version-status"],
        ["production-install-plan", "--release"],
        ["all", "--trusted-beta"],
        ["runtime-verify", "--local-test"],
        ["installer-smoke-verify"],
    ],
)
def test_other_package_paths_do_not_fetch_main(tmp_path, monkeypatch, args):
    repo = _product_repo(tmp_path)
    monkeypatch.setattr(dispatch, "ROOT", repo)
    monkeypatch.setattr(dispatch, "maybe_relay", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["dispatch.py", *args])
    monkeypatch.setattr(dispatch, "fetch_release_main", lambda _: pytest.fail("unexpected fetch"))
    monkeypatch.setattr(dispatch, "_select_build_roots", lambda args: args)
    monkeypatch.setattr(dispatch.subprocess, "call", lambda *a, **kw: 0)
    assert dispatch.main() == 0


def test_reuse_matches_original_source_and_guide(tmp_path, monkeypatch):
    package = _load("stable_reuse", PACKAGE_DIR / "run.py")
    roots = package.resolve_package_roots(
        tmp_path / "repo",
        state_dir=tmp_path / "state",
        releases_dir=tmp_path / "releases",
        common_git_dir=tmp_path / "common",
    )
    paths = package.create_build_paths(roots, build_id="stable-test")
    source = _release_manifest(version="1.2.3", build_id=paths.build_id, local_test=False)["source"]
    kwargs = dict(
        product_version="1.2.3",
        source=source,
        local_test=False,
        trusted_beta=False,
        profile=package.resolve_install_profile("production"),
    )
    guide = source["guide_baseline"]
    monkeypatch.setattr(package, "_active_guide_baseline_payload", lambda: guide)
    built = package._prepare_build_contract(paths, **kwargs, reuse=False)
    guide_path = paths.generated_config_dir / "guide-baseline.json"
    package.write_canonical_json(guide_path, guide)
    assert package._prepare_build_contract(paths, **kwargs, reuse=True) == built
    package.write_canonical_json(guide_path, {**guide, "snapshot_sha256": "0" * 64})
    with pytest.raises(RuntimeError, match="Guide baseline mismatch"):
        package._prepare_build_contract(paths, **kwargs, reuse=True)
    package.write_canonical_json(guide_path, guide)
    pin_path = paths.generated_config_dir / "main-at-build.json"
    package.write_canonical_json(pin_path, {**source["main_at_build"], "commit": "b" * 40})
    with pytest.raises(RuntimeError, match="origin/main build record"):
        package._prepare_build_contract(paths, **kwargs, reuse=True)
    pin_path.unlink()
    with pytest.raises(RuntimeError, match="lacks build records"):
        package._prepare_build_contract(paths, **kwargs, reuse=True)


def test_version_status_never_certifies_a_cached_main(tmp_path, monkeypatch):
    package = _load("stable_status", PACKAGE_DIR / "run.py")
    roots = package.resolve_package_roots(
        tmp_path / "repo",
        state_dir=tmp_path / "state",
        releases_dir=tmp_path / "releases",
        common_git_dir=tmp_path / "common",
    )
    monkeypatch.setattr(package, "_source_metadata", lambda: {"dirty": False, "commit": "a" * 40})
    project = package.ProjectVersion(version=package.SemVer.parse("1.2.3"), values={})
    status = package._release_status(roots, project)["formal"]["ordinary"]
    assert status["allowed"] and status["main_check"] == "not-checked"


def test_verify_existing_release_and_fail_closed_for_legacy_source(tmp_path, monkeypatch):
    from test_update_artifacts import ephemeral_signing

    root = tmp_path / "releases"
    manifest = _release_manifest(version="1.2.3", build_id="stable-one", local_test=False)
    attach_symbols(root, manifest, sample_binaries(tmp_path / "native"))
    candidate = tmp_path / "candidate.exe"
    candidate.write_bytes(b"installer")
    setup = releases.publish_installer(
        candidate,
        releases_root=root,
        manifest=manifest,
        local_test=False,
        signing=ephemeral_signing(monkeypatch),
    )
    command = [
        sys.executable,
        "-B",
        str(PACKAGE_DIR / "dispatch.py"),
        "release-verify",
        "--path",
        str(setup.parent),
        "--releases-dir",
        str(root),
    ]
    result = subprocess.run(command, capture_output=True, check=True, encoding="utf-8")
    report = json.loads(result.stdout)
    assert report["source"] == manifest["source"] and report["build_id"] == "stable-one"
    assert report["installer"]["sha256"] == releases.sha256(setup)
    path = setup.parent / "release.json"
    published = json.loads(path.read_text("utf-8"))
    published["source"].pop("main_at_build")
    path.write_text(json.dumps(published), encoding="utf-8")
    assert len(releases.discover_formal_releases(root)[0]) == 1
    with pytest.raises(RuntimeError, match="origin/main build record"):
        releases.verify_stable_release(setup.parent, root)
    with pytest.raises(RuntimeError, match="origin/main build record"):
        releases.publish_installer(
            candidate, releases_root=root, manifest=published, local_test=False
        )
    published["source"] = manifest["source"]
    published["installer_smoke"]["scenarios"].pop()
    path.write_text(json.dumps(published), encoding="utf-8")
    with pytest.raises(RuntimeError, match="not passing"):
        releases.verify_stable_release(setup.parent, root)
    published["installer_smoke"] = manifest["installer_smoke"]
    path.write_text(json.dumps(published), encoding="utf-8")
    setup.with_suffix(".exe.sha256").write_text("wrong", encoding="ascii")
    with pytest.raises(RuntimeError, match="checksum file mismatch"):
        releases.verify_stable_release(setup.parent, root)
