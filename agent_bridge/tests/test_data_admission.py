from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import Mock, patch

import portalocker
import pytest
from agent_bridge.app import create_app
from agent_bridge.lifecycle import LIFECYCLE_TOKEN_ENV, MIGRATION_ONLY_ENV
from agent_bridge.settings import BridgeSettings
from fastapi.testclient import TestClient
from runtime_config.maintenance import OWNER_ENV, DataAccessError, bridge_access

from runtime_config import CONFIG_MODE_ENV


@pytest.fixture
def profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv(CONFIG_MODE_ENV, "env-only")
    monkeypatch.setenv(LIFECYCLE_TOKEN_ENV, "instance")
    monkeypatch.delenv(MIGRATION_ONLY_ENV, raising=False)
    monkeypatch.delenv(OWNER_ENV, raising=False)
    monkeypatch.setattr("agent_bridge.app._configure_logging", Mock())
    return tmp_path


def test_admission_precedes_assembly_and_is_released_on_failure(profile: Path) -> None:
    with patch("agent_bridge.app.build_runtime", side_effect=RuntimeError("bad config")) as build:
        journal = profile / "migration" / "unfinished" / "journal.json"
        journal.parent.mkdir(parents=True)
        journal.write_text('{"phase":"filesSwapping","schemaVersion":1}', encoding="utf-8")
        with pytest.raises(DataAccessError, match="migration_recovery_required"):
            create_app()
        build.assert_not_called()
        journal.write_text('{"phase":"rolledBack","schemaVersion":1}', encoding="utf-8")
        with bridge_access(profile, migration_only=False):
            with pytest.raises(DataAccessError, match="bridge_already_running"):
                create_app()
            build.assert_not_called()
        with (
            patch("agent_bridge.app._warm_model_client"),
            pytest.raises(RuntimeError, match="bad config"),
        ):
            create_app()
        build.assert_called_once()
    with portalocker.Lock(profile / ".maintenance" / "data.lock", "a+b", timeout=0):
        pass
    with bridge_access(profile, migration_only=False):
        pass


def test_inventory_cannot_replace_even_with_lifecycle_token(
    profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MIGRATION_ONLY_ENV, "1")
    app = create_app(settings=BridgeSettings(memory_enabled=False, im_enabled=False))
    headers = {"X-Agent-Friend-Lifecycle-Token": "instance"}
    with TestClient(app, headers=headers) as client:
        with pytest.raises(DataAccessError, match="bridge_already_running"):
            create_app()
        assert client.get("/internal/migration/inventory").status_code == 200
        assert client.post("/internal/migration/memory-index/rebuild").status_code == 409
    with bridge_access(profile, migration_only=False):
        pass


def test_revoked_maintenance_rejects_mutation_without_restarting_manager(
    profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MIGRATION_ONLY_ENV, "1")
    monkeypatch.setenv(OWNER_ENV, "one-operation")
    directory = profile / ".maintenance"
    directory.mkdir()
    marker = directory / "owner.sha256"
    marker.write_text(hashlib.sha256(b"one-operation").hexdigest(), encoding="ascii")
    headers = {"X-Agent-Friend-Lifecycle-Token": "instance"}
    owner = portalocker.Lock(directory / "data.lock", "a+b", timeout=0)
    with owner:
        app = create_app(settings=BridgeSettings(memory_enabled=False, im_enabled=False))
        with TestClient(app, headers=headers) as client:
            app.state.lifecycle_controller.require_exclusive_maintenance()
            owner.release()
            assert client.post("/internal/migration/memory-index/rebuild").status_code == 409
            with pytest.raises(DataAccessError, match="bridge_already_running"):
                create_app()
