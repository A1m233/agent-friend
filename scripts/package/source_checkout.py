"""Isolate local input snapshots and stable, freshly fetched main commits."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

MAIN_REF = "refs/heads/main"
OWNER_ENV = "AGENT_FRIEND_PACKAGE_OWNER_WORKTREE"


def _git(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), *args], env=env, encoding="utf-8"
    ).strip()


def check_clean_source(repo: Path, commit: str) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    if head != commit:
        raise RuntimeError(f"stable-source: HEAD {head} differs from fetched origin/main {commit}")
    if _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all"):
        raise RuntimeError("stable-source: clean worktree required, including untracked files")


def fetch_release_main(repo: Path) -> dict[str, str]:
    # Read this fetch's result, not a mutable FETCH_HEAD or remote-tracking ref that
    # another worktree can advance before the checkout is materialized.
    tracking = "refs/remotes/origin/main"
    try:
        output = _git(
            repo,
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--porcelain",
            "--verbose",
            "origin",
            f"{MAIN_REF}:{tracking}",
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError("stable-source: could not fetch origin/main") from exc
    tips = [
        fields[-2]
        for line in output.splitlines()
        if len(fields := line.split()) >= 3 and fields[-1] == tracking
    ]
    if len(tips) != 1 or not re.fullmatch(r"[0-9a-f]{40}", tips[0]):
        raise RuntimeError("stable-source: no unambiguous origin/main fetch result")
    check_clean_source(repo, tips[0])
    return {
        "remote": "origin",
        "ref": MAIN_REF,
        "commit": tips[0],
        "fetched_at": datetime.now(UTC).isoformat(),
    }


def validate_main_at_build(value: object, commit: object) -> dict[str, str]:
    if (
        not isinstance(value, dict)
        or value.get("remote") != "origin"
        or value.get("ref") != MAIN_REF
        or not isinstance(commit, str)
        or not re.fullmatch(r"[0-9a-f]{40}", commit)
        or value.get("commit") != commit
        or not isinstance(value.get("fetched_at"), str)
    ):
        raise RuntimeError("stable-source: missing or mismatched origin/main build record")
    try:
        fetched = datetime.fromisoformat(value["fetched_at"])
    except ValueError as exc:
        raise RuntimeError("stable-source: invalid origin/main fetch timestamp") from exc
    if fetched.tzinfo != UTC:
        raise RuntimeError("stable-source: expected UTC origin/main fetch timestamp")
    return value


def release_checkout_source(checkout: Path) -> dict[str, str]:
    owner = os.environ.get(OWNER_ENV)
    if not owner or Path(owner).resolve() == checkout.resolve():
        raise RuntimeError("stable-source: use the package runner for an isolated release checkout")
    try:
        record = json.loads((checkout.parent / "main-at-build.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("stable-source: missing package checkout receipt") from exc
    if (
        not isinstance(record, dict)
        or record.get("owner") != owner
        or record.get("checkout") != str(checkout)
    ):
        raise RuntimeError("stable-source: receipt belongs to another checkout")
    pin = validate_main_at_build(record.get("main_at_build"), _git(checkout, "rev-parse", "HEAD"))
    check_clean_source(checkout, pin["commit"])
    return pin


def _remove_checkout(repo: Path, checkout: Path) -> None:
    # Ignored pnpm dependencies can exceed MAX_PATH even under a short temp root.
    options = ("-c", "core.longpaths=true") if os.name == "nt" else ()
    _git(repo, *options, "worktree", "remove", "--force", str(checkout))


@contextmanager
def release_checkout(repo: Path, pin: dict[str, str]) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="af-release-") as folder:
        scratch = Path(folder).resolve()
        checkout = scratch / "src"
        _git(repo, "worktree", "add", "--detach", str(checkout), pin["commit"])
        try:
            receipt = {"owner": str(repo), "checkout": str(checkout), "main_at_build": pin}
            (scratch / "main-at-build.json").write_text(json.dumps(receipt), encoding="utf-8")
            yield checkout
        finally:
            _remove_checkout(repo, checkout)


@contextmanager
def package_checkout(repo: Path) -> Iterator[Path]:
    head = _git(repo, "rev-parse", "HEAD")
    staged = _git(repo, "write-tree")
    with tempfile.TemporaryDirectory(prefix="af-pkg-") as folder:
        scratch = Path(folder).resolve()
        index_env = {**os.environ, "GIT_INDEX_FILE": str(scratch / "index")}
        _git(repo, "read-tree", staged, env=index_env)
        _git(repo, "add", "--all", "--", ".", env=index_env)
        files = _git(repo, "write-tree", env=index_env)
        checkout = scratch / "src"
        _git(repo, "worktree", "add", "--detach", "--no-checkout", str(checkout), head)
        try:
            _git(checkout, "read-tree", "--reset", "-u", files)
            _git(checkout, "read-tree", staged)
            yield checkout
        finally:
            _remove_checkout(repo, checkout)
