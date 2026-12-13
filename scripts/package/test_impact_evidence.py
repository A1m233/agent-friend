from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from impact_evidence import standard_content_paths

ACTIVITY = "agent/src/agent/companionship/activity.md"
INDEX = "agent/src/agent/prompt_sections/README.md"
PERSONA = "agent/src/agent/personas/default.md"
PROJECT = "agent/pyproject.toml"
PYPROJECT = """
[project]
name = "agent"
dependencies = ["shared>=2"]
[dependency-groups]
dev = ["lint>=1"]
"""
LOCK = """
version = 1
[manifest]
members = ["agent"]
[[package]]
name = "agent"
dependencies = [{name="shared"}]
[package.dev-dependencies]
dev = [{name="lint"}]
package = [{name="builder"}]
[package.metadata.requires-dev]
dev = [{name="lint", specifier=">=1"}]
[[package]]
name = "lint"
dependencies = [{name="lint-helper"}, {name="shared"}, {name="builder"}]
[[package]]
name = "lint-helper"
version = "1.0"
[[package]]
name = "shared"
version = "2.0"
[[package]]
name = "builder"
version = "3.0"
"""


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Impact Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "core.hooksPath=disabled-hooks",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-b", "main")
    for path in (ACTIVITY, PERSONA, INDEX):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("原文", encoding="utf-8")
    (tmp_path / PROJECT).write_text(PYPROJECT, encoding="utf-8")
    (tmp_path / "uv.lock").write_text(LOCK, encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "baseline")
    _git(tmp_path, "switch", "-c", "branch")
    return tmp_path


def test_existing_resources_can_change_in_all_git_layers(repo: Path) -> None:
    (repo / ACTIVITY).write_text("新版", encoding="utf-8")
    _git(repo, "commit", "-am", "text edit")
    (repo / PERSONA).write_text("调整", encoding="utf-8")
    _git(repo, "add", PERSONA)
    (repo / INDEX).write_text("索引", encoding="utf-8")
    resources = {ACTIVITY, PERSONA, INDEX}
    paths = resources | {"agent/tests/test_prompt.py", "docs/notes.md"}
    assert standard_content_paths(repo, "main", paths) == resources
    paths.add("agent/src/agent/loader.py")
    assert standard_content_paths(repo, "main", paths) == {INDEX}
    assert standard_content_paths(repo, "missing", resources) == set()


def test_rename_binary_or_index_deletion_cannot_be_proven_text_only(repo: Path) -> None:
    new = "agent/src/agent/personas/renamed.md"
    _git(repo, "mv", PERSONA, new)
    (repo / ACTIVITY).write_bytes(b"binary\0")
    _git(repo, "rm", "--cached", INDEX)
    assert standard_content_paths(repo, "main", {new, PERSONA, ACTIVITY, INDEX}) == set()


def test_dev_only_lock_and_member_dependency_edits(repo: Path) -> None:
    (repo / PROJECT).write_text(PYPROJECT.replace("lint>=1", "lint>=2"), encoding="utf-8")
    edited = LOCK.replace(">=1", ">=2").replace("1.0", "1.1")
    (repo / "uv.lock").write_text(edited, encoding="utf-8")
    assert standard_content_paths(repo, "main", {PROJECT, "uv.lock"}) == {PROJECT, "uv.lock"}
    for sensitive in ("2.0", "3.0"):
        (repo / "uv.lock").write_text(edited.replace(sensitive, "4.0"), encoding="utf-8")
        assert standard_content_paths(repo, "main", {"uv.lock"}) == set()


def test_staged_runtime_change_remains_sensitive_under_dev_only_overlay(repo: Path) -> None:
    project = repo / PROJECT
    project.write_text(PYPROJECT.replace("shared>=2", "shared>=3"), encoding="utf-8")
    _git(repo, "add", PROJECT)
    project.write_text(PYPROJECT.replace("lint>=1", "lint>=3"), encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1", encoding="utf-8")
    assert standard_content_paths(repo, "main", {PROJECT, "uv.lock"}) == set()
