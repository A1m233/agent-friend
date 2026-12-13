"""A terminal notification keeps its original session across a concurrent journal write."""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as Signal
from typing import Any
from unittest.mock import Mock

import pytest
from agent.notifications import NotificationStore
from agent.runtime import RunOutcome, RunSnapshot, RunStatus
from agent.sessions.query import CancelCheck
from agent.sessions.reading import SessionRead
from agent_bridge.notifications.service import NotificationService
from agent_bridge.presence import PresenceRegistry

from agent import Event, JsonlSessionStore, Session
from runtime_config import DesktopSettingsReader


@pytest.mark.parametrize("replace_session", [False, True], ids=["append", "recreate"])
def test_terminal_fact_read_across_tool_result_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_session: bool
) -> None:
    now = datetime.now(UTC)
    sessions = JsonlSessionStore(tmp_path / "sessions")
    sessions.create(Session.new("original", "default", "test/model", session_id="s"))
    sessions.append_events(
        "s",
        [
            Event("user_message", "old", now, {"content": "x" * (1024 * 1024)}, {"run_id": "old"}),
            Event("user_message", "u", now, {"content": "task"}, {"run_id": "r"}),
            Event("assistant_message", "a", now, {"content": "result"}, {"run_id": "r"}),
        ],
    )
    assert sessions.reader.event("s", "a") is not None
    snapshot = RunSnapshot(
        run_id="r",
        session_id="s",
        status=RunStatus.TERMINAL,
        outcome=RunOutcome.COMPLETED,
        reason_code="end_turn",
        channel="text",
        origin="ag_ui",
        control_scope=None,
        created_at=now,
        started_at=now,
        finished_at=now,
        version=3,
    )
    reader = DesktopSettingsReader(tmp_path / "settings.json")
    reader.path.write_text("{}", encoding="utf-8")
    publish = Mock()
    svc = NotificationService(
        store=NotificationStore(tmp_path / "notifications.db"),
        sessions=sessions,
        presence=PresenceRegistry(),
        reader=reader,
        generator=Mock(),
        publisher=publish,
    )
    ready, release = Signal(), Signal()
    read_snapshot = sessions.reader.snapshot

    @contextmanager
    def pin_history(sid: str, *, cancel_check: CancelCheck = None) -> Iterator[SessionRead]:
        with read_snapshot(sid, cancel_check=cancel_check) as read:
            yield read
            if not ready.is_set():
                # Facts have been read, and the real SQLite snapshot is still open.
                ready.set()
                assert release.wait(15)

    def forbidden_history_read(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("notification revalidation with a current index read the full journal")

    monkeypatch.setattr(sessions.reader, "snapshot", pin_history)
    monkeypatch.setattr(sessions, "load", forbidden_history_read)
    monkeypatch.setattr(sessions, "iter_events", forbidden_history_read)
    writer = JsonlSessionStore(sessions.base_dir)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(svc.on_terminal, snapshot)
        try:
            assert ready.wait(10)
            if replace_session:
                writer.delete("s")
                writer.create(Session.new("replacement", "default", "test/model", session_id="s"))
                writer.append_event(
                    "s",
                    Event("assistant_message", "new", now, {"content": "other"}, {"run_id": "r"}),
                )
            else:
                writer.append_event(
                    "s",
                    Event(
                        "tool_call_result",
                        "t",
                        now,
                        {"tool_call_id": "tool", "content": "ok"},
                        {"run_id": "next"},
                    ),
                )
        finally:
            release.set()
        pending.result(timeout=10)
    notices = svc.store.list()
    if replace_session:
        assert not notices
        publish.assert_not_called()
    else:
        (item,) = notices
        assert (item.fact.title, item.fact.task, item.fact.reply) == ("original", "task", "result")
        assert writer.reader.event("s", "t") is not None
        publish.assert_called_once()
