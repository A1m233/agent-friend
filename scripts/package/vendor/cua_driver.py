"""Stage only the stdio driver and its license notices from the official release."""

from __future__ import annotations

import json
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from .managed_python import _download_locked, _require_sha256

LOCK_PATH = Path(__file__).with_name("cua_driver.lock.json")


def load_lock() -> dict[str, Any]:
    from agent.computer_use.vendor import DRIVER_VERSION

    lock: dict[str, Any] = json.loads(LOCK_PATH.read_bytes())
    if (
        lock["schema_version"] != 1
        or lock["platform"] != "windows-x86_64"
        or lock["version"] != DRIVER_VERSION
        or {entry["filename"] for entry in lock["notices"]}
        != {"LICENSE.md", "THIRD_PARTY_NOTICES.md"}
    ):
        raise RuntimeError("Cua Driver vendor lock does not match the Windows runtime")
    return lock


def verify(destination: Path) -> None:
    from agent.computer_use.vendor import DRIVER_FILENAME, verified_executable

    lock = load_lock()
    expected = {DRIVER_FILENAME, "vendor-lock.json", *(n["filename"] for n in lock["notices"])}
    if (
        verified_executable(destination) is None
        or {entry.name for entry in destination.iterdir()} != expected
        # A dev cache can outlive its originating checkout and Git line endings.
        or (destination / "vendor-lock.json").read_text("utf-8") != LOCK_PATH.read_text("utf-8")
    ):
        raise RuntimeError(f"Cua Driver payload is missing or invalid: {destination}")
    for entry in lock["notices"]:
        _require_sha256(destination / entry["filename"], entry["sha256"])


def stage_for_package(destination: Path, *, cache_base: Path, offline: bool) -> None:
    from agent.computer_use.vendor import DRIVER_FILENAME, DRIVER_SIZE

    if destination.exists():
        verify(destination)
        return
    lock = load_lock()
    cache = cache_base / f"cua-driver-downloads-{lock['version']}"
    archive = lock["archive"]
    for entry in [archive, *lock["notices"]]:
        _download_locked(entry, cache / entry["filename"], offline=offline)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cua-stage-", dir=destination.parent) as tmp:
        staged = Path(tmp) / "payload"
        staged.mkdir()
        # No SDK, UIAccess worker, Node module or cursor helper is needed for stdio MCP.
        with zipfile.ZipFile(cache / archive["filename"]) as bundle:
            candidates = [item for item in bundle.infolist() if item.filename == DRIVER_FILENAME]
            if len(candidates) != 1 or candidates[0].file_size != DRIVER_SIZE:
                raise RuntimeError("Cua Driver archive must contain exactly one pinned binary")
            with bundle.open(candidates[0]) as src, (staged / DRIVER_FILENAME).open("wb") as out:
                shutil.copyfileobj(src, out)
        for entry in lock["notices"]:
            shutil.copyfile(cache / entry["filename"], staged / entry["filename"])
        shutil.copyfile(LOCK_PATH, staged / "vendor-lock.json")
        verify(staged)
        staged.replace(destination)
