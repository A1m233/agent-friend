from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from agent.sessions.events import Event

from agent import (
    JsonlSessionStore,
    NotifyingSessionStore,
    Session,
    SessionChange,
    SessionChangeBroker,
    SessionNotFoundError,
    SessionRevisionStore,
    session_mutation_context,
)


def _session(session_id: str = "s1") -> Session:
    return Session.new("title", "default", "fake", session_id=session_id)


def test_notifying_store_revisions_cover_create_append_delete(tmp_path: Path) -> None:
    changes: list[SessionChange] = []
    broker = SessionChangeBroker(SessionRevisionStore(tmp_path / "revisions.json"), changes.append)
    store = NotifyingSessionStore(JsonlSessionStore(tmp_path / "sessions"), broker)
    session = _session()

    with session_mutation_context(origin="openai", channel="voice"):
        store.create(session)
        store.append_event(
            session.session_id,
            Event(type="user_message", uuid="u1", ts=session.created_at, payload={"content": "x"}),
        )
    store.delete(session.session_id)

    assert [change.revision for change in changes] == [1, 2, 3]
    assert [change.change_kind for change in changes] == ["created", "content", "deleted"]
    assert changes[0].origin == "openai"
    assert changes[0].channel == "voice"
    revisions = SessionRevisionStore(tmp_path / "revisions.json")
    with closing(sqlite3.connect(revisions.database_path)) as db:
        assert db.execute("SELECT revision,deleted FROM revisions WHERE sid='s1'").fetchone() == (
            3,
            1,
        )
    assert revisions.next_revision("s1") == 4


def test_failed_business_write_does_not_advance_revision(tmp_path: Path) -> None:
    changes: list[SessionChange] = []
    store = NotifyingSessionStore(
        JsonlSessionStore(tmp_path / "sessions"),
        SessionChangeBroker(SessionRevisionStore(tmp_path / "revisions.json"), changes.append),
    )
    with pytest.raises(SessionNotFoundError):
        store.append_event(
            "missing",
            Event(
                type="user_message", uuid="u1", ts=_session().created_at, payload={"content": "x"}
            ),
        )
    assert changes == []
    assert not (tmp_path / "revisions.json").exists()


def test_revision_publish_failure_does_not_undo_business_write(tmp_path: Path) -> None:
    def broken(_change: object) -> None:
        raise RuntimeError("subscriber unavailable")

    store = NotifyingSessionStore(
        JsonlSessionStore(tmp_path / "sessions"),
        SessionChangeBroker(SessionRevisionStore(tmp_path / "revisions.json"), broken),
    )
    session = _session()
    store.create(session)
    assert store.load(session.session_id).session_id == session.session_id


def test_revision_store_reads_multiple_sessions_in_one_snapshot(tmp_path: Path) -> None:
    revisions = SessionRevisionStore(tmp_path / "revisions.json")
    revisions.next_revision("s1")
    revisions.next_revision("s1")
    revisions.next_revision("s2")

    assert revisions.current_revisions(["s1", "s2", "missing", "s1"]) == {
        "s1": 2,
        "s2": 1,
        "missing": 0,
    }
