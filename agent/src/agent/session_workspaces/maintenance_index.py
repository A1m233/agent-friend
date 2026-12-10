"""Group host observations by bound workspace until a successful access check."""

from __future__ import annotations

from typing import Any


def busy_admission(operation: dict[str, Any]) -> bool:
    """A worker never ran. A new confirmation after contention clears is safe."""
    return operation["phase"] == "admission" and operation.get("error_code") in {
        "workspace_in_use",
        "workspace_unbounded_host_in_use",
        "workspace_maintenance_in_progress",
        "workspace_busy",
    }


def episode_keys(data: dict[str, Any], key: str) -> set[str]:
    episode = data["faults"].get(key, {}).get("episode_id", key)
    return {
        candidate
        for candidate, fault in data["faults"].items()
        if fault.get("episode_id", candidate) == episode
    }


def resolved_episodes(data: dict[str, Any]) -> set[str]:
    verified = {op["fault_key"] for op in data["operations"].values() if op["status"] == "verified"}
    return {
        fault.get("episode_id", key)
        for key, fault in data["faults"].items()
        if key in verified or fault.get("resolved") is True
    }


def mark_verified(data: dict[str, Any]) -> None:
    # A verified operation may be pruned before its related tool observations.
    # Persist the access conclusion with every observation of the same episode.
    resolved = resolved_episodes(data)
    for key, fault in data["faults"].items():
        if fault.get("episode_id", key) in resolved:
            fault["resolved"] = True
