"""Bounded, read-only discovery. Finding a directory never grants ownership."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

from .config import default_build_root, fallback_roots
from .files import no_links, safe_directory, tree_size
from .store import Storage


def attach_pin_review(inventory: dict[str, Any]) -> dict[str, Any]:
    """Surface explicit holds for human review, without treating age as a release signal."""
    inventory["pinReview"] = [
        {
            "id": row["id"],
            "path": row["path"],
            "worktree": row["worktree"],
            "category": row["category"],
            "state": row["state"],
            "reason": row["pin"],
            "lastUsedAt": row["lastUsedAt"],
            "bytes": row["bytes"],
            "sizeStatus": row["sizeStatus"],
        }
        for row in inventory["objects"]
        if row.get("pin")
    ]
    return inventory


def _candidate_roots(
    policy: dict[str, Any], managed: set[Path], roots: list[Path] | None
) -> dict[Path, set[str]]:
    candidates: dict[Path, set[str]] = {}

    def add(path: Path, source: str) -> None:
        candidates.setdefault(path, set()).add(source)

    local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "agent-friend"
    add(default_build_root(), "default")
    add(local / "packaging", "default")
    for path in (local / "cargo-check", local / "dev-cache", Path.home() / ".cache/agent-friend"):
        add(path, "historical")
    if policy["buildRoot"]:
        add(Path(policy["buildRoot"]), "configured")
    for path in fallback_roots(policy):
        add(path, "fallback")
    for path in roots or []:
        add(path, "explicit")
    for target in managed:
        add(target, "registered")
        if len(target.parents) >= 4 and target.parents[2].name == "work":
            add(target.parents[3], "registered")
    return candidates


def discover(
    storage: Storage, *, scan: bool = False, roots: list[Path] | None = None
) -> dict[str, Any]:
    inventory = attach_pin_review(storage.inventory(scan=scan))
    managed = {Path(r["path"]) for r in inventory["objects"] if "path" in r}
    candidates = _candidate_roots(inventory["policy"], managed, roots)
    coverage, errors = [], []
    valid: set[Path] = set()
    for candidate in sorted(candidates, key=str):
        sources = sorted(candidates[candidate])
        try:
            target = safe_directory(candidate, storage.repo, storage.control)
            exists = target.exists()
            if exists:
                if not target.is_dir():
                    raise ValueError("discovery root must be a directory")
                valid.add(target)
            coverage.append({"path": str(target), "exists": exists, "sources": sources})
        except (OSError, ValueError) as error:
            errors.append({"path": str(candidate), "error": str(error), "sources": sources})
    # Traverse overlapping roots once, resetting the layout depth at each known root.
    ancestors = {parent for path in valid for parent in path.parents}
    outer = sorted((path for path in valid if not valid.intersection(path.parents)), key=str)
    rows: list[dict[str, Any]] = []
    pending = [(p, 0) for p in outer]
    visited = 0
    try:
        while pending:
            target, depth = pending.pop()
            visited += 1
            if visited > 5000:
                errors.append({"path": str(target), "error": "discovery limit reached"})
                break
            if target in managed:
                continue
            try:
                safe_directory(target, storage.repo, storage.control)
                if target in valid:
                    depth = 0
                # Stop before walking compiler internals. Enumerate only directory-layout levels.
                workspace = (target / "workspace-state.json").is_file() or (
                    target.parent.parent.name == "work" and (target / "build-cache").is_dir()
                )
                # A configured build root has one extra "package" level before work/<repo>.
                package_repo = target.parent.name == "work" and target.name == storage.repo_id[:12]
                package_leaf = (
                    target.name == "build-cache"
                    or (target / "config/build-identity.json").is_file()
                    or target.name
                    in {
                        "debug",
                        "release",
                        "deps",
                        "incremental",
                        "pyinstaller",
                        "runtime-stage",
                        "payload-stage",
                        "cache",
                        "uv",
                    }
                )
                expand = (
                    target in ancestors
                    or package_repo
                    or workspace
                    or (depth < 3 and not package_leaf)
                )
                children = sorted(target.iterdir(), key=str) if expand else []
                dirs = [p for p in children if p.is_dir() or p.is_symlink() or p.is_junction()]
                if expand and dirs:
                    pending.extend((p, depth + 1) for p in dirs)
                    files = [p for p in children if p not in dirs]
                    if files:
                        rows.append(
                            {
                                "path": str(target),
                                "scope": "direct-files",
                                "state": "unmanaged",
                                "bytes": sum(p.stat().st_size for p in files) if scan else None,
                                "sizeStatus": "measured" if scan else "unknown",
                                "measuredAt": time.time() if scan else None,
                                "adoptable": False,
                                "reason": "layout-metadata",
                            }
                        )
                    continue
                row = {
                    "path": str(target),
                    "scope": "tree",
                    "state": "unmanaged",
                    "bytes": None,
                    "sizeStatus": "unknown",
                    "adoptable": False,
                    "reason": "ownership-unproven",
                }
                if target.parent.parent.parent.name == "work" and (
                    target.name == "build-cache"
                    or (target / "config/build-identity.json").is_file()
                ):
                    from .execution import adopt_legacy_package

                    try:
                        if target.name != "build-cache":
                            no_links(target / "config/build-identity.json")
                        row["adoption"] = adopt_legacy_package(
                            storage, target, allow_cargo_evidence=True
                        )
                        row.update(adoptable=True, reason="explicit-adoption-required")
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        row["reason"] = str(error)
                if scan:
                    print(f"scan unmanaged: {target}", file=sys.stderr, flush=True)
                    row.update(
                        bytes=tree_size(target), sizeStatus="measured", measuredAt=time.time()
                    )
                rows.append(row)
            except (OSError, ValueError) as error:
                errors.append({"path": str(target), "error": str(error)})
    except KeyboardInterrupt:
        errors.append({"error": "scan cancelled; partial results"})
    all_rows = [*inventory["objects"], *rows]
    complete = inventory["complete"] and not errors
    unknown = sum(r.get("sizeStatus") != "measured" for r in all_rows)
    return {
        **inventory,
        "coverage": coverage,
        "unmanaged": rows,
        "discoveryErrors": errors,
        "complete": complete,
        "summary": {
            "knownLogicalBytes": sum(r.get("bytes") or 0 for r in all_rows),
            "unmanagedLogicalBytes": sum(r.get("bytes") or 0 for r in rows),
            "unknownOrStaleCount": unknown,
            "sizeComplete": complete and unknown == 0,
            "pinReviewCount": len(inventory["pinReview"]),
            "observedAt": time.time(),
            "scope": "listed-roots-only",
        },
    }
