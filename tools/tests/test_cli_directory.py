"""Offline Bridge CLI navigation and old Bridge capability fallback."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
from tools.cli.__main__ import (
    _bridge_load_and_apply,
    _bridge_match_session_prefix,
    _BridgeContext,
    _match_session_prefix,
)
from tools.cli.bridge_client import BridgeClient, BridgeSessionSummary

from agent import JsonlSessionStore, Session, SessionManager, SessionMetadataStore


@contextmanager
def _client(handler: Callable[[httpx.Request], httpx.Response]) -> Iterator[BridgeClient]:
    base = "http://test.invalid"
    transport = httpx.MockTransport(handler)
    offline = httpx.Client(base_url=base, transport=transport, trust_env=False)
    with (
        patch("tools.cli.bridge_client.httpx.Client", return_value=offline),
        BridgeClient(base) as client,
    ):
        yield client


def test_local_prefix_uses_active_summaries_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    for sid, origin in (
        ("test-active", None),
        ("test-other", None),
        ("test-task", "scheduled_task"),
        ("test-inner", "inner_world"),
    ):
        store.create(Session.new(sid, "default", "test/model", session_id=sid, origin_kind=origin))
    manager = SessionManager(store, metadata_store=SessionMetadataStore(tmp_path / "metadata.json"))
    try:
        monkeypatch.setattr(manager, "list", Mock(side_effect=AssertionError("legacy full read")))
        assert _match_session_prefix(manager, "test") is None
        manager.archive("test-other")
        result = _match_session_prefix(manager, "test")
        assert result and result.session_id == "test-active"
        assert _match_session_prefix(manager, "test-other") is None
    finally:
        manager.close()


def test_latest_and_probe_never_fetch_a_second_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/session-directory/page"
        body = json.loads(request.content)
        assert body["scope"] == "active" and body["limit"] == 1
        assert "cursor" not in body
        item = {"session_id": "latest"}
        if body["include_config"]:
            item["model"] = "test/model"
        return httpx.Response(200, json={"items": [item], "next_cursor": "more", "watermark": "v1"})

    with _client(handler) as client:
        latest = client.latest_session()
        assert latest and latest.model == "test/model"
        probe = client.latest_session(include_config=False)
        assert probe and not probe.model


def test_prefix_checks_other_pages_and_rejects_a_changed_directory() -> None:
    watermark = "v1"

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["include_config"] is False
        second = body.get("cursor") == "second"
        return httpx.Response(
            200,
            json={
                "items": [{"session_id": "shared-B" if second else "shared-A"}],
                "next_cursor": None if second else "second",
                "watermark": watermark if second else "v1",
            },
        )

    with _client(handler) as client:
        assert _bridge_match_session_prefix(client, "shared-") is None
        candidate = _bridge_match_session_prefix(client, "shared-B")
        assert candidate and candidate.session_id == "shared-B"
        watermark = "v2"
        with pytest.raises(httpx.ProtocolError):
            _bridge_match_session_prefix(client, "shared-A")


def test_bridge_resume_checks_the_actual_journal_before_replaying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = BridgeSessionSummary("target", "title", "default", "", "2026-10-01T00:00:00Z", "")
    client = Mock()
    head = {"type": "session_meta", "ts": "2026-10-02T00:00:00+00:00", "payload": {}}
    client.get_session_events.return_value = {
        "session_id": "target",
        "model": "confirmed/model",
        "events": [head],
    }
    context = _BridgeContext(client, "previous", True, "default", "old/model")
    replay = Mock()
    monkeypatch.setattr("tools.cli.__main__._bridge_replay_remote_events", replay)
    monkeypatch.setattr("tools.cli.__main__._clear_screen", Mock())
    monkeypatch.setattr("tools.cli.__main__._bridge_print_banner", Mock())
    assert not _bridge_load_and_apply(context, selected)
    assert context.thread_id == "previous"
    head["ts"] = "2026-10-01T00:00:00+00:00"
    head["payload"] = {"origin_kind": "inner_world"}
    assert not _bridge_load_and_apply(context, selected)
    replay.assert_not_called()
    head["payload"] = {}
    assert _bridge_load_and_apply(context, selected)
    replay.assert_called_once()
    assert context.thread_id == "target" and context.pending_model == "confirmed/model"


@pytest.mark.parametrize("status", [404, 405, 409, 503])
def test_legacy_fallback_is_only_for_missing_capability(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(status)
        assert request.url.path == "/v1/sessions"
        assert status in {404, 405}
        return httpx.Response(200, json=[{"session_id": "old"}])

    with _client(handler) as client:
        if status in {404, 405}:
            latest = client.latest_session()
            assert latest and latest.session_id == "old"
        else:
            with pytest.raises(httpx.HTTPStatusError):
                client.latest_session()
