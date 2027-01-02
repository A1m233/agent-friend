from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import portalocker
import pytest
from agent_bridge.app import create_app
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.lifecycle import (
    LIFECYCLE_TOKEN_ENV,
    MIGRATION_ONLY_ENV,
    BridgeLifecycleController,
)
from agent_bridge.migration import register_migration_routes
from agent_bridge.protocols.im.credentials import CredentialStore, ImCredential
from agent_bridge.protocols.im.runtime import IMRuntime
from agent_bridge.protocols.im.state import IMStateStore
from agent_bridge.settings import BridgeSettings
from fastapi import FastAPI
from fastapi.testclient import TestClient
from runtime_config.maintenance import OWNER_ENV

from runtime_config import CONFIG_MODE_ENV

OPERATION = {"operationId": "1797520000000-1122334455667788"}


class FakeSessionManager:
    reader = Mock()
    directory = None

    def list(self, *, archived: bool = False, navigation: bool = False) -> list[object]:
        assert navigation
        return [object()] if archived else [object(), object()]


class FakeMemoryStore:
    def list_semantic(self, **_kwargs: object) -> list[object]:
        return [object()]

    def list_episodic(self, **_kwargs: object) -> list[object]:
        return []


class FakePersonaStore:
    def load(self) -> SimpleNamespace:
        return SimpleNamespace(content="custom persona")


class FakeCatalog:
    def read_content(self, _persona_id: str) -> str:
        return "builtin persona"


def credential(secret: str = "secret") -> ImCredential:
    return ImCredential(
        im_type="qq",
        bind_id="binding-1",
        app_id="app-1",
        client_secret=secret,
        user_openid="user-1",
    )


def migration_client(
    tmp_path: Path, *, exclusive: bool = False
) -> tuple[TestClient, CredentialStore]:
    store = CredentialStore(tmp_path / "credentials")
    settings = BridgeSettings(
        sessions_dir=tmp_path / "sessions",
        im_resume_dir=tmp_path / "im_resume",
        im_state_path=tmp_path / "im_state.json",
        im_reference_alias_path=tmp_path / "aliases.json",
    )
    runtime = cast(
        BridgeRuntime,
        SimpleNamespace(
            settings=settings,
            im_runtime=IMRuntime(
                router=Mock(),
                credentials=store,
                resume_base_dir=settings.im_resume_dir,
                state_store=IMStateStore(settings.im_state_path),
            ),
            agent_runtime=None,
            persistent_session_manager=FakeSessionManager(),
            memory=SimpleNamespace(store=FakeMemoryStore()),
            persona_store=FakePersonaStore(),
            catalog=FakeCatalog(),
        ),
    )
    lifecycle = BridgeLifecycleController(
        runtime, token="owner-token", migration_only=exclusive, maintenance_owned=lambda: exclusive
    )
    app = FastAPI()
    register_migration_routes(app, runtime, lifecycle)
    return TestClient(app), store


def test_migration_routes_require_owner_token(tmp_path: Path) -> None:
    client, _store = migration_client(tmp_path)

    assert client.get("/internal/migration/im-credentials").status_code == 401
    assert (
        client.get(
            "/internal/migration/im-credentials",
            headers={"X-Agent-Friend-Lifecycle-Token": "wrong"},
        ).status_code
        == 401
    )


def test_service_token_alone_does_not_authorize_replacement(tmp_path: Path) -> None:
    client, store = migration_client(tmp_path)
    headers = {"X-Agent-Friend-Lifecycle-Token": "owner-token"}
    for path, payload in [
        ("prepare-local-work", OPERATION),
        ("im-credentials/replace", {**OPERATION, "mode": "import", "credentials": []}),
        ("retire-local-work", OPERATION),
        ("memory-index/rebuild", {}),
    ]:
        assert (
            client.post(f"/internal/migration/{path}", json=payload, headers=headers).status_code
            == 409
        )
    assert not store.list_all()
    assert not (tmp_path / "migration-local").exists()


def test_migration_only_never_assembles_or_starts_production_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv(CONFIG_MODE_ENV, "env-only")
    monkeypatch.setenv("AGENT_FRIEND_BRIDGE_SUPERVISOR_GENERATION", "17")
    monkeypatch.setenv(MIGRATION_ONLY_ENV, "1")
    monkeypatch.delenv(LIFECYCLE_TOKEN_ENV, raising=False)
    monkeypatch.setattr("agent_bridge.app._configure_logging", Mock())
    normal_assembly = Mock(side_effect=AssertionError("normal assembly must remain offline"))
    monkeypatch.setattr("agent_bridge.app.build_runtime", normal_assembly)
    start = Mock(side_effect=AssertionError("must not start providers"))
    monkeypatch.setattr(IMRuntime, "start", start)
    settings = BridgeSettings(memory_enabled=True, im_enabled=True, dev_mode=True)
    with pytest.raises(ValueError, match="lifecycle token"):
        create_app(settings=settings)
    monkeypatch.setenv(LIFECYCLE_TOKEN_ENV, "owner")
    directory = tmp_path / ".maintenance"
    lease = portalocker.Lock(directory / "data.lock", "a+b", timeout=0)
    lease.acquire()
    request.addfinalizer(lease.release)
    (directory / "owner.sha256").write_text(hashlib.sha256(b"ticket").hexdigest(), encoding="ascii")
    monkeypatch.setenv(OWNER_ENV, "ticket")
    app = create_app(settings=settings)
    controller = app.state.lifecycle_controller
    shutdown = Mock()
    controller.set_shutdown_callback(shutdown)
    headers = {"X-Agent-Friend-Lifecycle-Token": "owner"}
    with TestClient(app, headers=headers) as client:
        ready = client.get("/internal/lifecycle/readiness").json()
        assert ready["status"] == "maintenance" and ready["accepting"] is False
        assert ready["runtime"]["supervisorGeneration"] == 17
        assert controller.runtime.agent_runtime is None
        assert controller.runtime.scheduled_run_tracker is None
        assert controller.runtime.schedule_coordinator is None
        assert controller.runtime.session_request_service is None
        assert controller.runtime.companionship is None
        for path in ["/ag-ui/input", "/v1/chat/completions", "/dev/fire-source"]:
            assert client.post(path, json={}).status_code == 404
        assert client.get("/healthz").status_code == 404
        assert client.get("/internal/migration/inventory").json()["sessions"] == 0

        @dataclass
        class IndexState:
            count: int

        rebuild = Mock(return_value=IndexState(3))
        monkeypatch.setattr(controller.runtime.memory, "rebuild_dense_index", rebuild)
        assert client.post("/internal/migration/memory-index/rebuild").json() == {
            "status": "ok",
            "index": {"count": 3},
        }
        rebuild.assert_called_once()
        operation = {
            "purpose": "config_restart",
            "operationGeneration": 18,
            "bridgeInstanceId": ready["runtime"]["bridgeInstanceId"],
            "supervisorGeneration": 17,
        }
        assert client.post("/internal/lifecycle/resume", json=operation).status_code == 409
        assert (
            client.post("/internal/migration/prepare-local-work", json=OPERATION).status_code == 200
        )
        payload = {**OPERATION, "mode": "import", "credentials": [as_payload(credential())]}
        assert (
            client.post("/internal/migration/im-credentials/replace", json=payload).status_code
            == 200
        )
        assert (
            client.get("/internal/migration/im-credentials").json()["credentials"]
            == payload["credentials"]
        )
        assert client.get("/internal/migration/inventory").json()["imCredentials"] == 1
        assert (
            client.post("/internal/migration/retire-local-work", json=OPERATION).status_code == 200
        )
        assert (
            client.post(
                "/internal/lifecycle/shutdown", json={**operation, "purpose": "migration"}
            ).status_code
            == 200
        )
        shutdown.assert_called_once()
    normal_assembly.assert_not_called()
    start.assert_not_called()


def test_im_credentials_round_trip_without_logging_secret(tmp_path: Path) -> None:
    client, store = migration_client(tmp_path, exclusive=True)
    headers = {"X-Agent-Friend-Lifecycle-Token": "owner-token"}
    state = {"schema_version": 1, "bindings": [], "capabilities": []}
    planned = client.post(
        "/internal/migration/prepare-local-work",
        json={**OPERATION, "state": state},
        headers=headers,
    ).json()["state"]
    payload = {
        **OPERATION,
        "mode": "import",
        "credentials": [as_payload(credential())],
        "state": state,
    }

    response = client.post(
        "/internal/migration/im-credentials/replace", json=payload, headers=headers
    )

    assert response.json() == {"status": "ok", "count": 1, "state": planned}
    assert store.list_all() == [credential()]
    snapshot = client.get("/internal/migration/im-credentials", headers=headers)
    assert snapshot.json() == {"credentials": payload["credentials"], "state": planned}


def test_inventory_uses_domain_records_instead_of_default_files(tmp_path: Path) -> None:
    client, store = migration_client(tmp_path)
    store.save(credential())

    response = client.get(
        "/internal/migration/inventory",
        headers={"X-Agent-Friend-Lifecycle-Token": "owner-token"},
    )

    assert response.json() == {
        "sessions": 3,
        "semanticMemories": 1,
        "episodicMemories": 0,
        "personaModified": True,
        "imCredentials": 1,
    }


def test_indexed_inventory_consults_sources_before_assuming_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = Mock()
    directory.page.return_value.total = 100
    monkeypatch.setattr(FakeSessionManager, "directory", directory)
    client, _ = migration_client(tmp_path)
    url = "/internal/migration/inventory"
    headers = {"X-Agent-Friend-Lifecycle-Token": "owner-token"}
    assert client.get(url, headers=headers).json()["sessions"] == 100
    directory.ensure_current.assert_called_once_with()
    directory.page.assert_called_once_with(scope="all", limit=1)
    directory.page.return_value.total = 0
    assert client.get(url, headers=headers).json()["sessions"] == 3


def test_bad_incoming_owner_rejects_import_without_blocking_rollback(tmp_path: Path) -> None:
    client, store = migration_client(tmp_path, exclusive=True)
    headers = {"X-Agent-Friend-Lifecycle-Token": "owner-token"}
    snapshot = "/internal/migration/im-credentials"
    prepare = "/internal/migration/prepare-local-work"
    original = client.get(snapshot, headers=headers).json()
    incoming = {**OPERATION, "state": original["state"]}
    assert client.post(prepare, json=incoming, headers=headers).status_code == 200
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / "session-revisions.json.sqlite3").write_bytes(b"corrupt")
    payload = {**incoming, "mode": "import", "credentials": [as_payload(credential())]}
    result = client.post(f"{snapshot}/replace", json=payload, headers=headers)
    assert result.status_code == 409
    assert result.json()["detail"] == "migration_session_management_invalid"
    assert not store.list_all()
    # Recovery first restores credentials, then returns the original session
    # tree. Neither snapshot nor rollback can assume the mounted tree is good.
    assert client.get(snapshot, headers=headers).json() == original
    rollback = {**OPERATION, **original, "mode": "rollback"}
    assert client.post(f"{snapshot}/replace", json=rollback, headers=headers).status_code == 200
    assert client.get(snapshot, headers=headers).json() == original
    # The same damage must also stop a new operation before rotating local backups.
    assert client.post(prepare, json=incoming, headers=headers).json() == {
        "detail": "migration_session_management_invalid"
    }


def test_replace_all_keeps_original_when_staging_fails(tmp_path: Path) -> None:
    store = CredentialStore(tmp_path / "credentials")
    store.save(credential("original"))
    replacement = credential("replacement")

    # Duplicate identities make the verified staging inventory differ from the request.
    try:
        store.replace_all([replacement, replacement])
    except ValueError:
        pass
    else:
        raise AssertionError("replace_all should reject a non-verifiable staging set")

    assert store.list_all() == [credential("original")]


def as_payload(value: ImCredential) -> dict[str, object]:
    return {
        "im_type": value.im_type,
        "bind_id": value.bind_id,
        "app_id": value.app_id,
        "client_secret": value.client_secret,
        "user_openid": value.user_openid,
        "extra": value.extra,
    }
