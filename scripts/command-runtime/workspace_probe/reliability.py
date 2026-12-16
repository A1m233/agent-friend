"""Exercise the real maintenance routes against a disposable workspace index."""

from __future__ import annotations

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


def verify_available(store: Any, service: Any, session: str) -> dict[str, Any]:
    """Require open admission even with a permanently inaccessible, unrelated branch."""
    with _client(store, service) as client:
        listing = _get(client, BASE)
        if (
            not listing["available"]
            or not any(row["session_id"] == session for row in listing["sessions"])
            or listing["failures"]
            or listing["blockers"]
            or listing["cleanups"]
        ):
            raise RuntimeError("unexpected workspace maintenance state")
        request = {"request_key": str(uuid4())}
        old_fault = f"{BASE}/failures/{uuid4().hex}/recoveries"
        if client.post(old_fault, json={**request, "path": "private"}).status_code != 422:
            raise RuntimeError("maintenance endpoint accepted a caller-supplied path")
        for url in (old_fault, f"{BASE}/operations/wrec_{uuid4().hex}/admin-request"):
            for _ in range(2):
                response = client.post(url, json=request)
                if response.status_code != 410 or response.json() != {
                    "detail": {"error": "workspace_count_retired"}
                }:
                    raise RuntimeError("old client could still request count maintenance")
        if _get(client, BASE) != listing:
            raise RuntimeError("retired recovery request changed maintenance state")
    manager = service.manager
    with manager.bound_scope(session) as scope:
        manager.preflight(scope)
        snapshot = manager.store.snapshot(scope.key, scope.binding)
        if snapshot.uses or snapshot.receipt or manager.store.pending_intents(scope.key):
            raise RuntimeError("unexpected use or maintenance for an unrelated private directory")
    return {"session": session, "countRequests": "retired", "admission": "verified"}
