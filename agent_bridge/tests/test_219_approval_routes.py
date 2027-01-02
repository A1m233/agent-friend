"""Exercise approval API failures with a live pending proposal, without executing any action."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from agent.approvals import ApprovalBroker, SessionApprovalModeState
from agent.approvals.models import TurnApprovalScope
from agent.computer_use.approval import PendingComputerApproval
from agent.sessions import JsonlSessionStore, Session, SessionMetadataStore, SessionPersistError
from agent_bridge.routes.approvals import register_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient

_MODE = "/v1/sessions/s/approval-mode"
_CARD = "/v1/approvals/card"
_ENABLE = {"mode": "session_auto", "expected_version": 0, "risk_acknowledged": True}
_ACCEPT = {"session_id": "s", "run_id": "r", "expected_version": 1, "allow": True}
_COMBINED = {
    "session_id": "s",
    "run_id": "r",
    "expected_request_version": 1,
    "expected_mode_version": 0,
    "risk_acknowledged": True,
}


@pytest.fixture
def waiting_card(tmp_path: Path) -> Iterator[tuple[TestClient, SessionMetadataStore]]:
    sessions = JsonlSessionStore(tmp_path)
    sessions.create(
        Session.new(
            "测试", "default", "fake", session_id="s", created_at=datetime(2026, 1, 1, tzinfo=UTC)
        )
    )
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    metadata.set_display_title("s", "test")
    broker = ApprovalBroker(mode_store=metadata, session_exists=sessions.exists)
    review = Mock()
    broker.automatic = review
    app = FastAPI()
    register_routes(
        app,
        cast(
            Any,
            SimpleNamespace(
                approval_broker=broker,
                persistent_store=sessions,
                persistent_session_manager=sessions,
            ),
        ),
    )
    card = PendingComputerApproval(
        request_id="card",
        session_id="s",
        run_id="r",
        tool_call_id="c",
        kind="computer_use",
        turn_scope=TurnApprovalScope("trusted", "observe", frozenset(), frozenset()),
        details={"application": "Editor", "operation": "observe"},
    )
    ready = threading.Event()
    broker.add_listener(lambda row: ready.set() if row["status"] == "pending" else None)
    worker = threading.Thread(target=broker.request, args=(card,), kwargs={"timeout_seconds": 30})
    worker.start()
    try:
        assert ready.wait(5)
        with TestClient(app) as client:
            assert client.get(_MODE).status_code == 200
            yield client, metadata

            review.reauthorize.assert_not_called()
            assert broker.pending() == (card,)
            assert card.version == 1
            assert card.status == "pending"
            # A failed permission lookup must not take away the user's ability to deny.
            denied = client.post(f"{_CARD}/computer-decision", json={**_ACCEPT, "allow": False})
            assert denied.status_code == 200
            assert denied.json()["approval"]["status"] == "denied"
    finally:
        broker.cancel_run("s", "r")
        worker.join(5)
        assert not worker.is_alive()


def test_broken_authority_cannot_consume_an_approval(
    waiting_card: tuple[TestClient, SessionMetadataStore],
) -> None:
    client, metadata = waiting_card
    metadata.database_path.write_bytes(b"broken")
    for response in (
        client.get(_MODE),
        client.put(_MODE, json=_ENABLE),
        client.post(f"{_CARD}/enable-session-auto", json=_COMBINED),
        client.post(f"{_CARD}/reauthorize-review", json={"session_id": "s", "expected_version": 1}),
        client.post(f"{_CARD}/computer-decision", json=_ACCEPT),
        client.post(f"{_CARD}/computer-decision", json={**_ACCEPT, "lifetime": "turn"}),
    ):
        assert response.status_code == 503
        assert response.json() == {"detail": "approval mode unavailable"}


def test_failed_policy_write_keeps_old_mode_and_pending_card(
    waiting_card: tuple[TestClient, SessionMetadataStore], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, metadata = waiting_card
    original = client.get(_MODE).json()
    monkeypatch.setattr(
        metadata,
        "compare_and_set_approval_mode",
        Mock(side_effect=SessionPersistError("private database path")),
    )
    for response in (
        client.put(_MODE, json=_ENABLE),
        client.post(f"{_CARD}/enable-session-auto", json=_COMBINED),
    ):
        assert response.status_code == 503
        assert response.json() == {"detail": "approval mode unavailable"}
    assert client.get(_MODE).json() == original


def test_changed_policy_cannot_be_bypassed_using_an_old_card(
    waiting_card: tuple[TestClient, SessionMetadataStore],
) -> None:
    client, metadata = waiting_card
    other = ApprovalBroker(mode_store=SessionMetadataStore(metadata.path))
    other.set_session_mode("s", mode="auto_review", expected_version=0)
    for lifetime in ("turn", "once"):
        response = client.post(f"{_CARD}/computer-decision", json={**_ACCEPT, "lifetime": lifetime})
        assert response.status_code == 409
        assert response.json()["detail"]["error"] == "approval_request_stale"
    # A refreshed composer version cannot be combined with a stale pending card.
    combined = client.post(
        f"{_CARD}/enable-session-auto", json={**_COMBINED, "expected_mode_version": 1}
    )
    assert combined.status_code == 409
    assert other.mode_state("s").mode == "auto_review"
    # A genuine new switch also cannot retroactively approve that stale card.
    assert client.put(_MODE, json={**_ENABLE, "expected_version": 1}).status_code == 200


@pytest.mark.parametrize("timing", ["before-decision", "during-write", "same-content-replacement"])
def test_pending_card_cannot_enable_auto_for_another_session_with_the_same_id(
    waiting_card: tuple[TestClient, SessionMetadataStore],
    tmp_path: Path,
    timing: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, metadata = waiting_card
    journal = tmp_path / "s.jsonl"
    replacement = Session.new(
        "replacement",
        "default",
        "fake",
        session_id="s",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )

    def swap() -> None:
        journal.write_text(replacement.events[0].to_jsonl() + "\n", encoding="utf-8")

    if timing != "during-write":
        if timing == "same-content-replacement":
            copy = tmp_path / "copy"
            copy.write_bytes(journal.read_bytes())
            copy.replace(journal)
        else:
            swap()
        for lifetime in ("once", "turn"):
            response = client.post(
                f"{_CARD}/computer-decision", json={**_ACCEPT, "lifetime": lifetime}
            )
            assert response.status_code == 409
    else:
        write = metadata.compare_and_set_approval_mode

        def replace_before_cas(*args: Any, **kwargs: Any) -> tuple[SessionApprovalModeState, bool]:
            swap()
            return write(*args, **kwargs)

        monkeypatch.setattr(metadata, "compare_and_set_approval_mode", replace_before_cas)

    response = client.post(f"{_CARD}/enable-session-auto", json=_COMBINED)
    assert response.status_code == 409
    assert client.get(_MODE).json()["approval_mode"] == "per_request"
