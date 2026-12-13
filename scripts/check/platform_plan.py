"""Plan host checks and platform-specific evidence; do not execute them."""

from __future__ import annotations

import platform
import sys
from pathlib import Path
from typing import Any

from impact import stage_plan

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "package"))
from install_contract import checkout_installer_impact, classify_installer_impact


def verification_plan(paths: set[str], affected: list[str], host: str) -> dict[str, Any]:
    return _plan(classify_installer_impact(paths), affected, host)


def _plan(impact: dict[str, Any], affected: list[str], host: str) -> dict[str, Any]:
    targets = set(affected)
    if impact["packageRequired"]:
        targets.add("windows")
    return {
        **stage_plan(set(impact["changedPaths"])),
        "host": host,
        "behaviorChecksOn": sorted(set(affected)),
        "handoffTo": sorted(targets - {host}),
        "windowsPackageRequired": impact["packageRequired"],
        "contentOnlyPaths": impact["contentOnlyPaths"],
        "minimumVerificationLevel": impact["minimumVerificationLevel"],
        "packageSensitivePaths": impact["packageSensitivePaths"],
        "fullMatrixPaths": impact["fullMatrixPaths"],
    }


def plan_for_checkout(root: Path, base: str, affected: list[str]) -> dict[str, Any]:
    impact = checkout_installer_impact(root, base)
    host = {"Darwin": "macos", "Windows": "windows"}.get(
        platform.system(), platform.system().lower()
    )
    return {
        "base": base,
        "baseCommit": impact["baseCommit"],
        "headCommit": impact["headCommit"],
        **_plan(impact, affected, host),
    }
