"""Narrow path-based packaging impact only for proven existing content changes."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path
from typing import Any

from dependency_policy import FROZEN_RUNTIME_PROJECTS

_SOURCE_DIRS = tuple(f"{project}/src/" for project in FROZEN_RUNTIME_PROJECTS)
_PROJECTS = {f"{project}/pyproject.toml" for project in FROZEN_RUNTIME_PROJECTS}
_PROMPT_DIRS = {
    "agent/src/agent/approvals/resources",
    "agent/src/agent/companionship",
    "agent/src/agent/personas",
    "agent/src/agent/prompt_sections",
    "memory/src/memory/extraction/prompts",
}
WRAPPER_PATHS = {
    f"scripts/{name}/run.{suffix}"
    for name in ("package", "command-runtime")
    for suffix in ("ps1", "sh")
}


def wrapper_behavior(raw: bytes) -> bytes:
    """Ignore documentation only in the known, single-line preamble of thin launchers."""
    preamble = {
        b"",
        b"#!/usr/bin/env bash",
        b"set -euo pipefail",
        b'cd "$(dirname "$0")/../.."',
        b'$ErrorActionPreference = "Stop"',
        b"$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)",
        b'Set-Location (Join-Path $PSScriptRoot "..\\..")',
    }
    lines = raw.split(b"\n")
    kept = []
    for index, line in enumerate(lines):
        if index and line.startswith(b"# "):
            continue
        if line.removeprefix(b"\xef\xbb\xbf").rstrip(b"\r") not in preamble:
            kept.extend(lines[index:])
            break
        kept.append(line)
    return b"\n".join(kept)


def _texts(root: Path, base: str, path: str) -> set[str]:
    """Check each Git layer independently, even when local edits undo a staged change."""

    def git(*args: str) -> bytes:
        return subprocess.check_output(
            ["git", "--literal-pathspecs", *args], cwd=root, stderr=subprocess.PIPE
        )

    target = root / path
    if not target.is_file() or target.resolve() != root.resolve() / path:
        raise ValueError("not a regular source file")
    ids = set()
    for tree in (base, "HEAD", None):
        entry = (
            git("ls-tree", "-z", tree, "--", path)
            if tree
            else git("ls-files", "--stage", "-z", "--", path)
        )
        header, _, filename = entry.partition(b"\t")
        mode = b"100755 " if path.endswith(".sh") else b"100644 "
        if filename != path.encode() + b"\0" or not header.startswith(mode):
            raise ValueError("added, removed, conflicted or non-regular source")
        ids.add(header.split()[2 if tree else 1].decode("ascii"))
    texts = {target.read_text(encoding="utf-8")}
    texts.update(git("cat-file", "blob", oid).decode("utf-8") for oid in ids)
    if any("\0" in text for text in texts):
        raise ValueError("binary content")
    return texts


def _without_dev(config: dict[str, Any], key: str) -> list[Any]:
    groups = config.get(key, {})
    dev = groups.pop("dev", [])
    if not isinstance(dev, list):
        raise ValueError("invalid development group")
    if not groups:
        config.pop(key, None)
    return dev


def _non_dev_lock(lock: dict[str, Any]) -> dict[str, Any]:
    """Keep all workspace and packaging groups, shared dependencies and unknown packages."""
    packages = lock["package"]
    by_name = {pkg["name"]: pkg for pkg in packages}
    members = set(lock["manifest"]["members"])
    if lock["version"] != 1 or not members or len(packages) != len(by_name):
        raise ValueError("missing workspace or ambiguous dependency resolution")
    dev_roots = set()
    for name in members:
        package = by_name[name]
        dev_roots.update(dep["name"] for dep in _without_dev(package, "dev-dependencies"))
        _without_dev(package.get("metadata", {}), "requires-dev")

    def closure(roots: set[str]) -> set[str]:
        seen: set[str] = set()
        pending = list(roots)
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            pkg = by_name[name]
            pending.extend(dep["name"] for dep in pkg.get("dependencies", []))
            for key in ("optional-dependencies", "dev-dependencies"):
                for deps in pkg.get(key, {}).values():
                    pending.extend(dep["name"] for dep in deps)
        return seen

    dev_only = closure(dev_roots) - closure(members)
    lock["package"] = [pkg for pkg in packages if pkg["name"] not in dev_only]
    return lock


def _non_dev_config(path: str, text: str) -> dict[str, Any]:
    config = tomllib.loads(text)
    if path == "uv.lock":
        return _non_dev_lock(config)
    _without_dev(config, "dependency-groups")
    for group in config.get("dependency-groups", {}).values():
        if {"include-group": "dev"} in group:
            raise ValueError("development dependencies included by another group")
    return config


def standard_content_paths(root: Path, base_commit: str, paths: set[str]) -> set[str]:
    """Return only proven exceptions. Missing Git or TOML evidence keeps the original floor."""
    loader_changes = any(
        path.startswith(_SOURCE_DIRS) and path.endswith((".py", ".pyi")) for path in paths
    )
    standard = set()
    for path in paths:
        dependency = path == "uv.lock" or path in _PROJECTS
        text_resource = path.startswith(_SOURCE_DIRS) and (
            path.endswith("/README.md")
            or (
                not loader_changes
                and path.endswith(".md")
                and path.rpartition("/")[0] in _PROMPT_DIRS
            )
        )
        if not (dependency or text_resource or path in WRAPPER_PATHS):
            continue
        try:
            texts = _texts(root, base_commit, path)
            if path in WRAPPER_PATHS and len({wrapper_behavior(s.encode()) for s in texts}) != 1:
                continue
            if dependency:
                configs = [_non_dev_config(path, text) for text in texts]
                if any(config != configs[0] for config in configs[1:]):
                    continue
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            subprocess.CalledProcessError,
        ):
            continue
        standard.add(path)
    return standard
