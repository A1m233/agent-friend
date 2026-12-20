"""Resolve AF's pinned Windows driver without searching PATH or installing software."""

from __future__ import annotations

import hashlib
import os
import platform
import sys
from pathlib import Path

DRIVER_VERSION = "0.77.1"
DRIVER_FILENAME = "cua-driver.exe"
DRIVER_SIZE = 35_224_912
DRIVER_SHA256 = "87f39b2c08dae07ef3e4a228666942a90e96d7cb63ca5e884d4a1d1fece4aee8"


def source_payload(environment: Path) -> Path:
    return environment / f"cua-driver-{DRIVER_VERSION}"


def _driver_directory() -> Path | None:
    if sys.platform != "win32" or platform.machine().lower() not in {"amd64", "x86_64"}:
        return None
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parents[1] / "vendor" / "cua-driver"
    environment = os.environ.get("AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT", "").strip()
    if not environment or not Path(environment).is_absolute():
        return None
    return source_payload(Path(environment))


def _candidate(root: Path) -> Path | None:
    path = root / DRIVER_FILENAME
    try:
        if (
            root.is_symlink()
            or root.is_junction()
            or path.is_symlink()
            or not path.is_file()
            or path.stat().st_size != DRIVER_SIZE
        ):
            return None
    except OSError:
        return None
    return path


def driver_available() -> bool:
    """Cheap registration check. Do not use as proof of executable identity."""
    root = _driver_directory()
    return root is not None and _candidate(root) is not None


def verified_executable(root: Path) -> Path | None:
    path = _candidate(root)
    if path is None:
        return None
    try:
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != DRIVER_SHA256:
                return None
    except OSError:
        return None
    return path


def driver_executable() -> Path | None:
    root = _driver_directory()
    return verified_executable(root) if root is not None else None
