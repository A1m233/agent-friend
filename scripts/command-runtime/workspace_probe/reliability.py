"""Exercise the real maintenance routes against a disposable workspace index."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

BASE = "/v1/workspace-maintenance"


def _client(store: Any, service: Any) -> Any:
    from agent_bridge.routes.workspace_recovery import register_workspace_routes
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    runtime = SimpleNamespace(
        persistent_store=store,
        workspace_recovery=service,
        command_runtime=service.runtime,
    )
    app = FastAPI()
    router = APIRouter(prefix="/v1")
    register_workspace_routes(router, runtime)
    app.include_router(router)
    return TestClient(app)


def _get(client: Any, url: str) -> dict[str, Any]:
    response = client.get(url)
    if response.status_code != 200:
        raise RuntimeError(f"workspace maintenance query failed: {response.status_code}")
    return response.json()


def _observations(client: Any, session: str) -> dict[str, dict[str, Any]]:
    listing = _get(client, BASE)
    failures = listing["failures"]
    if not listing["available"] or any(row["session_id"] != session for row in failures):
        raise RuntimeError("maintenance observations unavailable or attributed to another session")
    by_call = {row.get("tool_call_id") or row["source"]: row for row in failures}
    expected = {"blocked-write", "blocked-host", "attachment"}
    if (
        set(by_call) != expected
        or len(failures) != len(expected)
        or len({row["episode_id"] for row in failures}) != 1
        or len({row["fault_id"] for row in failures}) != len(expected)
    ):
        raise RuntimeError("missing or duplicate command/host/attachment observations")
    return by_call


def confirm(store: Any, service: Any, session: str) -> dict[str, Any]:
    """Start through the host fault, replay its idempotency key and poll the same operation."""
    with _client(store, service) as client:
        rows = _observations(client, session)
        if any(row["resolved"] or row["operation"] for row in rows.values()):
            raise RuntimeError("an unconfirmed fault already has a recovery outcome")
        url = f"{BASE}/failures/{rows['blocked-host']['fault_id']}/recoveries"
        request = {"request_key": str(uuid4())}
        if client.post(url, json={**request, "path": "private"}).status_code != 422:
            raise RuntimeError("maintenance endpoint accepted a caller-supplied path")
        first = client.post(url, json=request)
        duplicate = client.post(url, json=request)
        if (first.status_code, duplicate.status_code) != (202, 202):
            raise RuntimeError("maintenance confirmation or idempotent replay was refused")
        operation = first.json()["operation_id"]
        if duplicate.json()["operation_id"] != operation:
            raise RuntimeError("lost confirmation response caused a second operation")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            result = _get(client, f"{BASE}/operations/{operation}")
            if result["session_id"] != session or result["operation_id"] != operation:
                raise RuntimeError("maintenance result belongs to another operation")
            if result["status"] != "running":
                return result
            time.sleep(0.15)
    raise RuntimeError("workspace maintenance did not reach a terminal state within 60 seconds")


def verify_reopened(store: Any, service: Any, session: str, operation: str) -> dict[str, Any]:
    with _client(store, service) as client:
        rows = _observations(client, session)
        if not all(
            row["resolved"] and (row["operation"] or {}).get("operation_id") == operation
            for row in rows.values()
        ):
            raise RuntimeError("reopened maintenance index lost a fault or its resolved operation")
        result = _get(client, f"{BASE}/operations/{operation}")
        if (
            result.get("session_id") != session
            or result.get("operation_id") != operation
            or result.get("status") != "verified"
            or result.get("usage_status") != "compliant"
        ):
            raise RuntimeError("reopened recovery lost the verified count")
        return {"operation_id": operation, "resolved_observations": len(rows), "status": "verified"}
