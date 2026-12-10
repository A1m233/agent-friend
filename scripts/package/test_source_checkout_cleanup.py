"""Exercise Git cleanup of long, ignored build paths in disposable checkouts."""

from __future__ import annotations

import tempfile
from contextlib import nullcontext
from pathlib import Path

import pytest
from source_checkout import package_checkout, release_checkout
from test_guide_baseline import _git, _product_repo


@pytest.mark.parametrize("release", [False, True], ids=["package", "release"])
@pytest.mark.parametrize("build_fails", [False, True], ids=["success", "failure"])
def test_checkout_removes_long_ignored_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: bool, build_fails: bool
) -> None:
    repo = _product_repo(tmp_path)
    _git(repo, "config", "core.longpaths", "false")
    (repo / ".git/info/exclude").write_text("node_modules/\n", encoding="utf-8")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    before = _git(repo, "worktree", "list", "--porcelain")
    checkout_context = (
        release_checkout(repo, {"commit": _git(repo, "rev-parse", "HEAD")})
        if release
        else package_checkout(repo)
    )
    outcome = pytest.raises(RuntimeError, match="build failed") if build_fails else nullcontext()
    with outcome, checkout_context as checkout:
        assert checkout.resolve().is_relative_to(tmp_path.resolve())
        modules = checkout / "frontend/node_modules"
        modules.mkdir(parents=True)
        _git(checkout, "check-ignore", "frontend/node_modules/")
        asset = modules / ".pnpm" / ("a" * 100) / "node_modules" / ("b" * 100) / "index.js"
        assert len(str(asset.parent)) > 260
        asset.parent.mkdir(parents=True)
        asset.write_text("fixture", encoding="utf-8")
        if build_fails:
            raise RuntimeError("build failed")

    assert not checkout.parent.exists()
    assert _git(repo, "worktree", "list", "--porcelain") == before
    assert _git(repo, "config", "--local", "core.longpaths") == "false"
