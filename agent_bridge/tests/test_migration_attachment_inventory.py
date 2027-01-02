"""Only the maintenance inventory needs the destination-only attachment claims."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from agent.paths import session_delivery_db_path, session_requests_db_path
from agent.session_delivery.store import SessionDeliveryStore
from agent.session_requests.store import SessionRequestStore
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.attachment_reconciliation import migration_attachment_ids
from agent_bridge.lifecycle import BridgeLifecycleController
from agent_bridge.migration import register_migration_routes
from agent_bridge.settings import BridgeSettings
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _inventory(settings: BridgeSettings, *, maintenance: bool) -> dict[str, object]:
    runtime = cast(
        BridgeRuntime,
        SimpleNamespace(
            settings=settings,
            persistent_session_manager=SimpleNamespace(directory=None, list=lambda **_kwargs: []),
            im_runtime=None,
            memory=None,
            persona_store=None,
        ),
    )
    app = FastAPI()
    lifecycle = BridgeLifecycleController(
        runtime, token="owner", migration_only=maintenance, maintenance_owned=lambda: maintenance
    )
    register_migration_routes(app, runtime, lifecycle)
    with TestClient(app) as client:
        path = "/internal/migration/inventory"
        assert client.get(path).status_code == 401
        response = client.get(path, headers={"X-Agent-Friend-Lifecycle-Token": "owner"})
        assert response.status_code == 200
        return cast(dict[str, object], response.json())


def test_inventory_keeps_old_snapshot_without_backfilling_or_activating_services(
    tmp_path: Path,
) -> None:
    tasks = tmp_path / "tasks.db"
    settings = BridgeSettings(sessions_dir=tmp_path / "sessions", scheduled_tasks_db=tasks)
    assert migration_attachment_ids(settings) == []
    assert not tasks.exists()
    assert not session_requests_db_path(tmp_path).exists()
    assert not session_delivery_db_path(tmp_path).exists()

    def options(name: str) -> dict[str, object]:
        return {"attachments": [{"asset_id": name * 64}]}

    with closing(sqlite3.connect(tasks)) as db, db:
        db.execute("CREATE TABLE scheduled_tasks(status, request_options_json)")
        db.execute("CREATE TABLE scheduled_occurrences(task_snapshot_json)")
        db.execute("INSERT INTO scheduled_tasks VALUES ('paused', ?)", (json.dumps(options("a")),))
        db.execute("INSERT INTO scheduled_tasks VALUES ('deleted', ?)", (json.dumps(options("b")),))
        db.execute(
            "INSERT INTO scheduled_occurrences VALUES (?)",
            (json.dumps({"request_options": options("c")}),),
        )
    original = tasks.read_bytes()
    requests = SessionRequestStore(session_requests_db_path(tmp_path))
    requests.admit("r", "s", "m", {"options": options("d")})
    deliveries = SessionDeliveryStore(session_delivery_db_path(tmp_path))
    delivery = deliveries.submit("out", {**options("e"), "target_session_id": "s"})
    assert "localAttachmentIds" not in _inventory(settings, maintenance=False)
    assert _inventory(settings, maintenance=True)["localAttachmentIds"] == [
        name * 64 for name in "acde"
    ]
    requests.settle("r", "completed")
    deliveries.update(delivery["delivery_id"], conversation_state="committed")
    assert migration_attachment_ids(settings) == ["a" * 64, "c" * 64]
    assert tasks.read_bytes() == original


def test_unrecognized_ledger_never_returns_an_empty_inventory(tmp_path: Path) -> None:
    ledger = tmp_path / "requests.db"
    settings = BridgeSettings(sessions_dir=tmp_path / "sessions", session_requests_db=ledger)
    ledger.write_bytes(b"damaged")
    assert _inventory(settings, maintenance=True)["localAttachmentIds"] is None
    assert ledger.read_bytes() == b"damaged"
