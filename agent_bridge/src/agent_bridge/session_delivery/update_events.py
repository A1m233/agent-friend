"""Bounded wake facts derived only from the current desktop update snapshot."""

from __future__ import annotations

from typing import Any

from agent.product_info.releases import REPOSITORY_URL
from runtime_config.product_info import stable_version


def _brief(value: object, limit: int) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value if len(value) <= limit else value[: limit - 1] + "…"


def current_notices(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Keep one confirmed upgrade and at most one still relevant next version."""
    if snapshot.get("supported") is not True or snapshot.get("notify") is not True:
        return {}
    current = stable_version(snapshot.get("currentVersion"))
    candidate = stable_version(snapshot.get("targetVersion"))
    events = snapshot.get("events")
    if current is None or not isinstance(events, list):
        return {}

    installed = None
    upcoming = None
    latest = current
    for event in events:
        if not isinstance(event, dict):
            continue
        kind, version = event.get("kind"), event.get("version")
        target = stable_version(version)
        if target is None or kind not in ("installed", "available", "failed"):
            continue
        previous = stable_version(event.get("fromVersion"))
        if kind == "installed":
            if target != current or previous is None or previous >= current:
                continue
        else:
            if snapshot.get("targetVersion") is not None and target != candidate:
                continue
            if target <= current or target < latest:
                continue
            if event.get("fromVersion") is not None and previous != current:
                continue
            if target == latest and kind == "available":
                continue
            latest = target
        url = f"{REPOSITORY_URL}/releases/tag/v{version}"
        notice = {
            "event_id": f"{kind}:{version}",
            "kind": kind,
            "version": version,
            "from_version": event.get("fromVersion"),
            "notes": _brief(event.get("notes"), 2048),
            "url": url if event.get("url") == url else None,
            "reason": _brief(event.get("reason"), 256),
        }
        if kind == "installed":
            installed = notice
        else:
            upcoming = notice
    return {item["event_id"]: item for item in (installed, upcoming) if item is not None}
