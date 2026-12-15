"""Generate only the local, direct dependencies declared by workspace members."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

_PAGE = "docs/architecture/system-map.md"
_MARKER = "<!-- workspace-dependencies -->"


def _manifest(directory: Path) -> dict[str, Any]:
    path = directory / "pyproject.toml"
    with path.open("rb") as stream:
        try:
            return tomllib.load(stream)
        except tomllib.TOMLDecodeError as error:
            raise ValueError(f"{path}: {error}") from error


def _node(requirement: str) -> str:
    # Use the distribution name before extras, constraints, URLs or environment markers.
    name = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement.strip())
    if not name:
        raise ValueError(f"invalid project requirement: {requirement!r}")
    return "pkg_" + re.sub(r"[-_.]+", "_", name[0].lower())


def workspace_diagram(root: Path) -> str:
    workspace = _manifest(root)["tool"]["uv"]["workspace"]
    names: dict[str, str] = {}
    dependencies: dict[str, set[str]] = {}
    for member in workspace["members"]:
        project = _manifest(root / member)["project"]
        node = _node(project["name"])
        if node in names:
            raise ValueError(f"duplicate workspace project: {project['name']}")
        names[node] = project["name"]
        dependencies[node] = {_node(dep) for dep in project.get("dependencies", [])}

    lines = [_MARKER, "```mermaid", "flowchart LR"]
    for node, name in sorted(names.items()):
        lines.append(f'    {node}["{name}"]')
    for source, targets in sorted(dependencies.items()):
        for target in sorted(targets & names.keys()):
            lines.append(f"    {source} --> {target}")
    return "\n".join([*lines, "```"])


def check_workspace(root: Path) -> list[str]:
    page = root / _PAGE
    if not page.is_file():
        return []
    try:
        actual = page.read_text(encoding="utf-8").splitlines()
        expected = workspace_diagram(root)
    except (KeyError, OSError, TypeError, ValueError) as error:
        return [f"{_PAGE}: cannot read workspace manifests: {error}"]

    block = expected.splitlines()
    if actual.count(_MARKER) == 1:
        start = actual.index(_MARKER)
        if actual[start : start + len(block)] == block:
            return []
    return [f"{_PAGE}: expected one generated workspace dependency block:\n{expected}"]
