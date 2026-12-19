"""Stable control state, independent of per-invocation build roots."""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path
from typing import Any

from .files import GIB, read_json, write_json

CATEGORIES = ("package-cache", "package-build", "dev", "rust-check", "runtime-regression")
PLACEMENT_KEYS = {"fallbackRoots", "reclaimTargetBytes"}
DEFAULTS: dict[str, Any] = {
    "schemaVersion": 1,
    "buildRoot": None,
    "fallbackRoots": [],
    "budgetBytes": 80 * GIB,
    "lowWaterBytes": 60 * GIB,
    "reclaimTargetBytes": 80 * GIB,
    "cacheDays": 7,
    "retentionHours": 48,
    "automaticCategories": [],  # Optional post-build maintenance, not admission cleanup.
}


def control_root() -> Path:
    home = Path.home()
    if os.name == "nt":
        return (
            Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local"))
            / "agent-friend/build-control"
        )
    if sys.platform == "darwin":
        return home / "Library/Application Support/agent-friend-build"
    return Path(os.environ.get("XDG_STATE_HOME", home / ".local/state")) / "agent-friend-build"


def default_build_root() -> Path:
    if os.name == "nt":
        return control_root().parent / "build"
    if sys.platform == "darwin":
        return Path.home() / "Library/Caches/agent-friend/build"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "agent-friend/build"


def load_config(control: Path) -> dict[str, Any]:
    path = control / "config.json"
    # Older worktrees share this directory and reject even one new field in config.json.
    result = {k: v for k, v in DEFAULTS.items() if k not in PLACEMENT_KEYS}
    if path.exists():
        result = read_json(path)
        if result.keys() != DEFAULTS.keys() - PLACEMENT_KEYS:
            raise ValueError("invalid build-storage configuration fields")
    placement = control / "placement.json"
    extra = read_json(placement) if placement.exists() else {k: DEFAULTS[k] for k in PLACEMENT_KEYS}
    if placement.exists() and extra.keys() != PLACEMENT_KEYS | {"schemaVersion"}:
        raise ValueError("invalid build placement configuration fields")
    result.update(extra)
    return validate_config(result)


def save_config(control: Path, value: dict[str, Any]) -> None:
    current = load_config(control)
    for filename, keys in (
        ("config.json", DEFAULTS.keys() - PLACEMENT_KEYS),
        ("placement.json", PLACEMENT_KEYS),
    ):
        if any(value[key] != current[key] for key in keys):
            write_json(
                control / filename, {"schemaVersion": 1, **{k: value[k] for k in sorted(keys)}}
            )


def fallback_roots(config: dict[str, Any]) -> list[Path]:
    return [Path(p) for p in config["fallbackRoots"]]


def validate_config(result: dict[str, Any]) -> dict[str, Any]:
    if set(result) != set(DEFAULTS):
        raise ValueError("invalid build-storage configuration fields")
    for key in (
        "budgetBytes",
        "lowWaterBytes",
        "reclaimTargetBytes",
        "cacheDays",
        "retentionHours",
    ):
        value = result[key]
        if (
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError(f"invalid build-storage configuration: {key}")
    if result["buildRoot"] is not None and not isinstance(result["buildRoot"], str):
        raise ValueError("buildRoot must be a path or null")
    roots = result["fallbackRoots"]
    if not isinstance(roots, list) or any(
        not isinstance(p, str) or not Path(p).is_absolute() for p in roots
    ):
        raise ValueError("fallbackRoots must be a list of absolute paths")
    categories = result["automaticCategories"]
    if not isinstance(categories, list) or any(c not in CATEGORIES for c in categories):
        raise ValueError("invalid automatic cleanup scope")
    return result
