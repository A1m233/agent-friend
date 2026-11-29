"""Non-secret host installation facts, exposed only on explicit tool queries."""

from __future__ import annotations

import json
import os
import re
from typing import Any

from .build_identity import BUILD_IDENTITY_ENV, runtime_build_identity

VERSION_HISTORY_ENV = "AGENT_FRIEND_VERSION_HISTORY_JSON"
_STABLE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")


def stable_version(value: object) -> tuple[int, int, int] | None:
    if not isinstance(value, str) or len(value) > 80:
        return None
    match = _STABLE.fullmatch(value)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def _identity(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    keys = {
        "version": "productVersion",
        "build_id": "buildId",
        "source_commit": "sourceCommit",
        "profile_id": "profileId",
        "distribution": "distribution",
        "build_mode": "buildMode",
    }
    if any(
        not isinstance(value.get(key), str) or not value[key] or len(value[key]) > 160
        for key in keys.values()
    ):
        return None
    if not isinstance(value.get("dirty"), bool):
        return None
    return {**{name: value[key] for name, key in keys.items()}, "dirty": value["dirty"]}


def product_version_facts(
    identity: object, history: object, *, packaged: bool = True
) -> dict[str, Any]:
    current = _identity(identity)
    result: dict[str, Any] = {
        "runtime": "packaged" if packaged else "development",
        "current": current,
        "history_status": "unknown" if packaged else "unsupported",
        "previous": None,
    }
    if current is None or not isinstance(history, dict):
        return result
    if (
        history.get("schemaVersion") != 1
        or history.get("buildId") != current["build_id"]
        or history.get("profileId") != current["profile_id"]
        or history.get("currentVersion") != current["version"]
    ):
        return result
    status = history.get("status")
    if (
        isinstance(status, str)
        and status in {"first_install", "unknown", "unsupported"}
        and history.get("previous") is None
    ):
        result["history_status"] = status
    elif status == "known":
        previous = _identity(history.get("previous"))
        if previous is not None:
            start, end = stable_version(previous["version"]), stable_version(current["version"])
            if (
                start is not None
                and end is not None
                and start < end
                and previous["profile_id"] == current["profile_id"]
                and previous["distribution"] == current["distribution"]
            ):
                result.update(history_status="known", previous=previous)
    return result


def runtime_product_info() -> dict[str, Any]:
    packaged = bool(os.environ.get(BUILD_IDENTITY_ENV, "").strip())
    try:
        identity = runtime_build_identity()
    except RuntimeError:
        identity = None
    raw = os.environ.get(VERSION_HISTORY_ENV, "")
    try:
        history = json.loads(raw) if len(raw) <= 64 * 1024 else None
    except (ValueError, TypeError):
        history = None
    return product_version_facts(identity, history, packaged=packaged)
