"""Wire contract for bounded directory reads through the registered meta routes."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

from agent.sessions.errors import SessionCorruptError
from agent.sessions.navigation.index import NavigationIndex
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.routes.meta import register_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent import (
    Event,
    JsonlSessionStore,
    SessionManager,
    SessionMetadataStore,
    SessionNotFoundError,
    SessionSummary,
)

_PAGE = "/v1/session-directory/page"
_CHANGES = "/v1/session-directory/changes"
_DATE = datetime(2026, 1, 1, tzinfo=UTC)
_PRIVATE = {
    "model",
    "reasoningPreset",
    "reasoning_preset",
    "approval_mode",
    "approval_mode_version",
}


def _client(manager: object) -> TestClient:
    app = FastAPI()
    runtime = SimpleNamespace(persistent_session_manager=manager, voice_calls=None)
    register_routes(app, cast(BridgeRuntime, runtime))
    return TestClient(app)


def _row(sid: str) -> SessionSummary:
    return SessionSummary(
        session_id=sid,
        title=f"Title {sid}",
        persona="default",
        created_at=_DATE,
        updated_at=_DATE,
        model="initial",
        reasoning_preset="low",
        approval_mode="session_auto",
        approval_mode_version=88,
    )


def _put(index: NavigationIndex, row: SessionSummary) -> None:
    index.upsert(row, index.root / f"{row.session_id}.jsonl", None)


def test_live_directory_uses_only_selected_configuration_and_survives_reopen(
    tmp_path: Path,
) -> None:
    store = JsonlSessionStore(tmp_path)
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    with (
        closing(SessionManager(store, metadata_store=metadata)) as manager,
        _client(manager) as http,
    ):
        for sid in ("target", "other"):
            manager.create("default", "kimi/kimi-k2.6", session_id=sid, reasoning_preset="off")
        first = http.post(_PAGE, json={"limit": 1}).json()
        assert first["next_cursor"]
        latest = {"model": "openrouter/openai/gpt-5.6-luna", "reasoningPreset": "xhigh"}
        store.append_event(
            "target", Event("model_config_change", "change", datetime.now(UTC), {"to": latest})
        )
        query = {"ids": ["target"], "include_config": True, "scope": "all"}
        with (
            patch.object(manager, "list", side_effect=AssertionError("full list")),
            patch.object(store, "discover_sources", side_effect=AssertionError("re-enumeration")),
            patch.object(store, "load", side_effect=AssertionError("full history")),
            patch("agent.sessions.store.read_configuration", side_effect=AssertionError("replay")),
            patch.object(manager, "summary", side_effect=AssertionError("initial model fallback")),
            patch.object(manager, "composer_session", wraps=manager.composer_session) as reads,
        ):
            assert http.post(_PAGE, json={"cursor": first["next_cursor"]}).status_code == 200
            reads.assert_not_called()
            result = http.post(_PAGE, json=query).json()
            reads.assert_called_once_with("target")
            assert result["watermark"] == first["watermark"]
            assert {key: result["items"][0][key] for key in latest} == latest

        manager.rename("target", "renamed")
        manager.archive("target")
        changes = http.get(_CHANGES, params={"after": first["watermark"]}).json()
        assert changes["items"][0]["title"] == "renamed"
        assert changes["items"][0]["archived_at"]
        assert _PRIVATE.isdisjoint(changes["items"][0])

    reopened = SessionManager(
        JsonlSessionStore(tmp_path), metadata_store=SessionMetadataStore(tmp_path / "metadata.json")
    )
    with closing(reopened), _client(reopened) as http:
        assert http.post(_PAGE, json={"ids": ["target"]}).json()["items"] == []
        result = http.post(_PAGE, json=query).json()
        assert result["items"] == [{**changes["items"][0], **latest}]
        assert result["watermark"] == changes["watermark"]


def test_navigation_and_config_are_bounded_by_the_returned_page(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    with index.bulk():
        for number in range(101):
            _put(index, _row(f"id-{number:03}"))
        _put(index, replace(_row("archived"), archived_at=_DATE))
        _put(index, replace(_row("private"), origin_kind="inner_world"))
        _put(index, replace(_row("job"), origin_kind="scheduled_task"))
    manager = Mock(directory=index)
    manager.list.side_effect = AssertionError("full list")
    manager.composer_session.return_value = SimpleNamespace(
        session_id="id-100",
        created_at=_DATE,
        origin_kind=None,
        current_model_config=SimpleNamespace(model_id="current", reasoning_preset=None),
    )
    with _client(manager) as client:
        first = client.post(_PAGE, json={}).json()
        assert set(first) == {"items", "prev_cursor", "next_cursor", "watermark"}
        assert first["prev_cursor"] is None and first["next_cursor"]
        assert len(first["items"]) == 50
        assert all(_PRIVATE.isdisjoint(item) for item in first["items"])
        second = client.post(_PAGE, json={"cursor": first["next_cursor"]}).json()
        assert second["items"][0]["session_id"] == "id-050"
        back = client.post(_PAGE, json={"cursor": second["prev_cursor"]}).json()
        assert back == first
        around = client.post(_PAGE, json={"around_id": "id-100", "limit": 1}).json()
        assert around["items"][0]["session_id"] == "id-100"
        archived = client.post(_PAGE, json={"scope": "archived", "q": "ARCH"}).json()
        assert [row["session_id"] for row in archived["items"]] == ["archived"]
        assert not client.post(_PAGE, json={"ids": [], "include_config": True}).json()["items"]
        manager.composer_session.assert_not_called()

        query = {
            "ids": ["private", "missing", "job", "id-100", "id-100", "archived"],
            "include_config": True,
        }
        selected = client.post(_PAGE, json=query).json()
        assert selected["items"] == [
            {**around["items"][0], "model": "current", "reasoningPreset": None}
        ]
        manager.composer_session.assert_called_once_with("id-100")
        manager.summary.assert_not_called()
        manager.list.assert_not_called()


def test_changes_keep_archive_moves_distinct_from_deletion_and_reset(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    _put(index, _row("a"))
    _put(index, _row("b"))
    manager = Mock(directory=index)
    with _client(manager) as client:
        initial = client.post(_PAGE, json={}).json()
        _put(index, replace(_row("a"), title="intermediate"))
        _put(index, replace(_row("a"), title="latest", archived_at=_DATE))
        index.remove("b")
        _put(index, _row("c"))
        _put(index, replace(_row("private"), origin_kind="inner_world"))
        changes = client.get(_CHANGES, params={"after": initial["watermark"]}).json()
        all_rows = client.post(_PAGE, json={"scope": "all"}).json()
        assert [row["session_id"] for row in all_rows["items"]] == ["a", "c"]
        assert all_rows["items"][0]["title"] == "latest"
        assert all_rows["items"][0]["archived_at"]
        assert all(_PRIVATE.isdisjoint(item) for item in changes["items"])
        assert changes == {
            "watermark": all_rows["watermark"],
            "items": all_rows["items"],
            "removed": ["b"],
            "reset": False,
        }
        assert client.get(_CHANGES, params={"after": "old-generation:1"}).json() == {
            "watermark": changes["watermark"],
            "items": [],
            "removed": [],
            "reset": True,
        }
        manager.composer_session.assert_not_called()
        manager.list.assert_not_called()


def test_invalid_query_and_missing_anchor_do_not_fall_back(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    manager = Mock(directory=index)
    with _client(manager) as client:
        invalid: list[dict[str, Any]] = [
            {"ids": ["a"] * 101},
            {"ids": [""]},
            {"limit": 0},
            {"limit": 101},
            {"limit": True},
            {"scope": "unknown"},
            {"include_config": "true"},
            {"id": "a"},
        ]
        for query in invalid:
            assert client.post(_PAGE, json=query).status_code == 422, query
        assert client.get(_CHANGES).status_code == 422
        assert not index.path.exists()
        assert client.post(_PAGE, json={"limit": 100, "ids": ["a"] * 100}).status_code == 200
        assert client.post(_PAGE, json={"cursor": "bad"}).status_code == 400
        assert client.post(_PAGE, json={"around_id": "missing"}).status_code == 409
        _put(index, _row("a"))
        _put(index, _row("b"))
        cursor = client.post(_PAGE, json={"limit": 1}).json()["next_cursor"]
        manager.directory = NavigationIndex(tmp_path / "rebuilt")
        assert client.post(_PAGE, json={"cursor": cursor}).status_code == 409
        manager.list.assert_not_called()
        manager.composer_session.assert_not_called()


def test_config_cannot_cross_creation_or_visibility_changes(tmp_path: Path) -> None:
    index = NavigationIndex(tmp_path)
    original = _row("same")
    _put(index, original)
    manager = Mock(directory=index)
    manager.composer_session.side_effect = [
        replace(original, session_id="replaced"),
        replace(original, created_at=_DATE + timedelta(microseconds=1)),
        replace(original, origin_kind="inner_world"),
        SessionNotFoundError("private path"),
        ValueError("private path"),
        SessionCorruptError("private path"),
        OSError("private path"),
    ]
    with _client(manager) as client:
        for expected in (409, 409, 409, 409, 409, 503, 503):
            response = client.post(_PAGE, json={"ids": ["same"], "include_config": True})
            assert response.status_code == expected
            assert "private path" not in response.text
            assert "items" not in response.json()
        manager.summary.assert_not_called()


def test_only_unsupported_directories_return_404_and_legacy_list_is_intact() -> None:
    legacy = SimpleNamespace(list=Mock(return_value=[_row("legacy")]))
    with _client(legacy) as client:
        assert client.post(_PAGE, json={}).status_code == 404
        assert client.get(_CHANGES, params={"after": "opaque"}).status_code == 404
        legacy.list.assert_not_called()
        row = client.get("/v1/sessions").json()[0]
        assert row["model"] == "initial" and row["reasoningPreset"] == "low"
        assert row["approval_mode"] == "session_auto"
        assert "model" not in client.get("/v1/sessions?navigation=true").json()[0]

    manager = Mock()
    manager.directory.page.side_effect = sqlite3.OperationalError("private path")
    manager.directory.changes.side_effect = OSError("private path")
    with _client(manager) as client:
        for response in (
            client.post(_PAGE, json={}),
            client.get(_CHANGES, params={"after": "opaque"}),
        ):
            assert response.status_code == 503
            assert "private path" not in response.text
            assert "items" not in response.json()
        manager.list.assert_not_called()
