from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agent.notifications import NotificationConflict, NotificationFact, NotificationStore
from agent.personas import EffectivePersonaStore
from agent.runtime.models import RunOutcome, RunSnapshot, RunStatus
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.session_workspaces.types import AccessFailure
from agent.sessions.metadata import SessionMetadataStore
from agent.sessions.reading import session_reader
from agent.sessions.steering import applied_input_event, received_input_event
from agent.todos import (
    AgentResponseStatus,
    OccurrenceState,
    ReminderFacts,
    ReminderOccurrence,
    TodoStatus,
)
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.notifications.generation import NotificationGenerator, memory_block, recall_query
from agent_bridge.notifications.service import NotificationService
from agent_bridge.presence import DesktopPresenceSnapshot, PresenceRegistry
from agent_bridge.routes.notifications import register_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from memory.contracts import MemoryContext, MemoryItem

from agent import Event, JsonlSessionStore, Session
from llm_providers import (
    LLMContextWindowError,
    LLMTextDelta,
    LLMTurnDone,
    ModelRequest,
    minimum_model_runtime_config,
)
from runtime_config import DesktopSettingsReader

NOW = datetime(2026, 9, 6, tzinfo=UTC)


class FakeGenerator:
    calls = 0

    def generate(self, fact: NotificationFact, **kwargs: Any) -> str:
        self.calls += 1
        return "照片整理有新回复了，回来看看吧。"


def service(
    tmp_path: Path,
    *,
    session_metadata_store: SessionMetadataStore | None = None,
    workspace_episodes: Callable[[], dict[str, str]] | None = None,
) -> tuple[NotificationService, FakeGenerator]:
    sessions = JsonlSessionStore(tmp_path / "sessions")
    sessions.create(Session.new(title="整理照片", persona="default", model="fake", session_id="s"))
    reader = DesktopSettingsReader(tmp_path / "settings.json")
    reader.path.write_text("{}", encoding="utf-8")
    generator = FakeGenerator()
    result = NotificationService(
        store=NotificationStore(tmp_path / "notifications.db"),
        sessions=sessions,
        presence=PresenceRegistry(),
        reader=reader,
        generator=cast(NotificationGenerator, generator),
        publisher=lambda _, _sound: None,
        session_metadata_store=session_metadata_store,
        workspace_episodes=workspace_episodes,
        clock=lambda: NOW,
    )
    return result, generator


def test_private_workspace_notice_is_distinct_from_run_and_approval(tmp_path: Path) -> None:
    active: dict[str, str] = {}
    svc, generator = service(tmp_path, workspace_episodes=active.copy)
    svc.sessions.create(
        Session.new(
            "PRIVATE THOUGHT", "default", "fake", session_id="background", origin_kind="inner_world"
        )
    )
    svc.on_terminal(
        RunSnapshot(
            run_id="inner-run",
            session_id="background",
            status=RunStatus.TERMINAL,
            outcome=RunOutcome.COMPLETED,
            reason_code="end_turn",
            channel="text",
            origin="system_trigger",
            control_scope=None,
            created_at=NOW,
            started_at=NOW,
            finished_at=NOW,
            version=3,
            presentation="none",
            output_visibility="memory_only",
        )
    )
    assert svc.snapshot() == []
    signals: list[bool] = []
    svc.publisher = lambda _, sound: signals.append(sound)
    active["a" * 64] = "background"
    for _ in range(3):
        svc.on_workspace_failure("background", "a" * 64)
        assert not svc.run_once()
    assert signals == [True]
    (item,) = svc.store.list()
    assert item.fact.approval_id is None
    assert item.fact.event_key == "workspace:" + "a" * 64
    assert item.fact.session_id == "background"
    assert item.fact.title == "会话工作区"
    assert "PRIVATE THOUGHT" not in str(item.to_wire())
    assert "设置 → 系统权限 → 会话工作区" in item.text
    assert generator.calls == 0
    prepared = svc.prepare(item.notification_id, version=item.version, window_id="bubble")
    svc.presented(
        item.notification_id, attempt=prepared.delivery["attempt"], text=item.text, truncated=False
    )
    svc.run_once()
    assert svc.store.get(item.notification_id).delivery["memoryStatus"] == "discarded"

    # The same incident stays silent across restarts. A verified new incident
    # gets a fresh action even when attached to the same workspace.
    restarted = NotificationService(
        store=NotificationStore(svc.store.path),
        sessions=svc.sessions,
        presence=svc.presence,
        reader=svc.reader,
        generator=svc.generator,
        publisher=svc.publisher,
        workspace_episodes=active.copy,
        clock=lambda: NOW,
    )
    restarted.run_once()
    assert len(restarted.snapshot()) == 1
    assert sum(signals) == 1
    active.clear()
    active["b" * 64] = "background"
    restarted.on_workspace_failure("background", "b" * 64)
    restarted.run_once()
    assert restarted.store.get(item.notification_id).delivery["status"] == "dismissed"
    assert len(restarted.snapshot()) == 2
    assert sum(signals) == 2
    assert generator.calls == 0


def test_workspace_notice_rechecks_before_display_and_preserves_unknown_state(
    tmp_path: Path,
) -> None:
    active = {"a" * 64: "s"}
    unavailable = False

    def read() -> dict[str, str]:
        if unavailable:
            raise OSError("state temporarily unavailable")
        return active.copy()

    svc, generator = service(tmp_path, workspace_episodes=read)
    # Recovery can start with a saved incident but no notification receipt.
    svc.run_once()
    (item,) = svc.store.list()
    unavailable = True
    with pytest.raises(NotificationConflict):
        svc.prepare(item.notification_id, version=item.version, window_id="bubble")
    assert svc.store.get(item.notification_id).delivery["status"] == "pending"
    unavailable = False
    prepared = svc.prepare(item.notification_id, version=item.version, window_id="bubble")
    active.clear()
    with pytest.raises(NotificationConflict):
        svc.presented(
            item.notification_id,
            attempt=prepared.delivery["attempt"],
            text=item.text,
            truncated=False,
        )
    assert svc.store.get(item.notification_id).delivery["status"] == "invalidated"
    assert generator.calls == 0


def test_workspace_notices_respect_needs_action_setting(tmp_path: Path) -> None:
    svc, generator = service(tmp_path, workspace_episodes=lambda: {"a" * 64: "s"})
    svc.reader.path.write_text('{"notificationNeedsActionEnabled":false}', encoding="utf-8")
    svc.run_once()
    (item,) = svc.store.list()
    assert item.delivery["status"] == "invalidated"
    assert generator.calls == 0


def test_workspace_notice_reopens_real_fault_journal_with_offline_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(WorkspaceRecoveryService, "_tracks_owned_jobs", True)
    root = tmp_path / "command-workspaces"
    manager = WorkspaceManager(root)
    scope = manager.ensure(manager.plan("s"))
    recovery = WorkspaceRecoveryService(manager, None)
    failure = AccessFailure("access_denied", "PRIVATE-LOCATION", 5, 13)
    try:
        svc, generator = service(tmp_path, workspace_episodes=recovery.unresolved_episodes)
        recovery.set_failure_listener(svc.on_workspace_failure)
        svc.run_once()
        assert not recovery.note_failure("wrong", "forged", scope, failure=failure)
        assert svc.snapshot() == []
        for call in ["first", "second"]:
            # No worker is currently ready. The maintenance entry can still
            # discover the incident, without exposing its relative path.
            assert not recovery.note_failure("s", call, scope, failure=failure)
            svc.run_once()
        (notice,) = svc.store.list()
        entries = recovery.maintenance_failures({"s": None})
        assert {row["tool_call_id"] for row in entries} == {"first", "second"}
        assert {row["episode_id"] for row in entries} == {
            notice.fact.event_key.removeprefix("workspace:")
        }
        assert "PRIVATE-LOCATION" not in str(notice.to_wire())
        assert generator.calls == 0
    finally:
        recovery.close()
    reopened = WorkspaceRecoveryService(WorkspaceManager(root), None)
    try:
        assert reopened.unresolved_episodes() == {entries[0]["episode_id"]: "s"}
        synced = NotificationService(
            store=NotificationStore(svc.store.path),
            sessions=svc.sessions,
            presence=svc.presence,
            reader=svc.reader,
            generator=svc.generator,
            publisher=lambda *_: pytest.fail("duplicate reminder on restart"),
            workspace_episodes=reopened.unresolved_episodes,
            clock=lambda: NOW,
        )
        synced.run_once()
        assert synced.store.list() == [notice]
    finally:
        reopened.close()


def fact() -> NotificationFact:
    return NotificationFact(
        event_key="run:s:r",
        kind="reply_ready",
        title="整理照片",
        persona_id="p",
        session_id="s",
        run_id="r",
        created_at=NOW,
    )


def test_failed_notifications_are_local_including_old_pending(tmp_path: Path) -> None:
    svc, generator = service(tmp_path)
    failed = replace(fact(), kind="run_failed")
    first = svc.accept(failed)
    assert first.generation_status == "ready"
    assert svc.accept(failed).notification_id == first.notification_id
    assert not svc.run_once()
    old = svc.store.accept(replace(failed, event_key="run:s:old"))
    assert svc.run_once()
    assert svc.store.get(old.notification_id).generation_status == "ready"
    svc.store.recover_generation()
    assert not svc.run_once()
    assert generator.calls == 0


def test_snapshot_existence_check_does_not_load_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _ = service(tmp_path)
    item = svc.accept(fact())

    def unexpected_load(*args: object, **kwargs: object) -> None:
        raise AssertionError("existence validation must not parse conversation history")

    monkeypatch.setattr(svc.sessions, "load", unexpected_load)
    assert svc.snapshot()[0]["delivery"]["status"] != "invalidated"
    svc.sessions.delete("s")
    assert svc.snapshot()[0]["delivery"]["status"] == "invalidated"
    assert svc.store.get(item.notification_id).generation_status == "suppressed"


def desktop(current: str = "s", state: str = "active") -> DesktopPresenceSnapshot:
    return DesktopPresenceSnapshot(NOW, current, True, True, False, 0, cast(Any, state), NOW)


def test_viewing_suppresses_before_generation_and_snapshot_has_tombstone(tmp_path: Path) -> None:
    svc, generator = service(tmp_path)
    svc.presence.update_desktop(desktop())
    item = svc.accept(fact())
    assert item.generation_status == "suppressed"
    assert not svc.run_once()
    assert generator.calls == 0
    assert svc.snapshot()[0]["delivery"]["status"] == "invalidated"


def test_locked_desktop_defers_and_resolved_source_cannot_present(tmp_path: Path) -> None:
    svc, generator = service(tmp_path)
    item = svc.accept(fact())
    svc.presence.update_desktop(desktop(state="locked"))
    assert not svc.run_once()
    assert generator.calls == 0
    svc.presence.update_desktop(replace(desktop("other"), observed_at=NOW + timedelta(seconds=1)))
    assert svc.run_once()
    ready = svc.store.get(item.notification_id)
    svc.presence.update_desktop(replace(desktop(), observed_at=NOW + timedelta(seconds=2)))
    with pytest.raises(NotificationConflict):
        svc.prepare(item.notification_id, version=ready.version, window_id="bubble")


def test_routes_receipt_is_idempotent_and_memory_is_not_generation(tmp_path: Path) -> None:
    svc, generator = service(tmp_path)
    episodes: list[Any] = []

    def record(ep: Any) -> str:
        episodes.append(ep)
        return "inserted"

    svc.memory = cast(Any, SimpleNamespace(record_host_episode=record))
    item = svc.accept(fact())
    assert svc.run_once()
    assert episodes == []
    app = FastAPI()
    register_routes(
        app,
        cast(
            BridgeRuntime,
            SimpleNamespace(notification_service=svc, settings=SimpleNamespace(dev_mode=False)),
        ),
    )
    client = TestClient(app)
    ready = client.get("/v1/notifications").json()["notifications"][0]
    url = f"/v1/notifications/{item.notification_id}"
    prepared = client.post(
        url + "/prepare", json={"version": ready["version"], "windowId": "bubble"}
    ).json()
    payload = {"attempt": prepared["attempt"], "text": prepared["text"], "truncated": False}
    assert not client.post(url + "/presented", json=payload).json()["playSound"]
    assert not client.post(url + "/presented", json=payload).json()["playSound"]
    svc.run_once()
    svc.run_once()
    assert len(episodes) == 1
    assert episodes[0].notification_id == item.notification_id
    assert generator.calls == 1


def _turn_receipt(uid: str, text: str, *, first: bool = False) -> Event:
    receipt = received_input_event(uid, "r", {"content": text}, request_fingerprint=uid, source={})
    return replace(receipt, meta={**receipt.meta, "input_starts_run": first})


def _completed_run() -> RunSnapshot:
    return RunSnapshot(
        run_id="r",
        session_id="s",
        status=RunStatus.TERMINAL,
        outcome=RunOutcome.COMPLETED,
        reason_code="end_turn",
        channel="text",
        origin="ag_ui",
        control_scope=None,
        created_at=NOW,
        started_at=NOW,
        finished_at=NOW,
        version=3,
    )


def test_one_notice_uses_the_applied_inputs_in_order_even_after_another_run(tmp_path: Path) -> None:
    svc, generator = service(tmp_path)
    meta = {"run_id": "r", "reply_to_user_message_id": "change", "assistant_segment_id": "seg"}
    for event in (
        Event("user_message", "old", NOW, {"content": "电影票"}, {"run_id": "old"}),
        _turn_receipt("first", "整理照片", first=True),
        applied_input_event("r", 1, ["first"]),
        Event("assistant_message", "draft", NOW, {"content": "正在整理"}, {"run_id": "r"}),
        _turn_receipt("filter", "仅今年"),
        _turn_receipt("change", "先预览"),
        applied_input_event("r", 2, ["filter", "change"]),
        Event(
            "assistant_message", "answer", NOW, {"content": "清单", "phase": "final_answer"}, meta
        ),
        Event(
            "assistant_message",
            "question",
            NOW,
            {"content": "继续吗？", "phase": "final_answer"},
            meta,
        ),
        Event("user_message", "other", NOW, {"content": "查天气"}, {"run_id": "other"}),
    ):
        svc.sessions.append_event("s", event)
    for _ in range(2):
        svc.on_terminal(_completed_run())
    svc.on_recovered(svc.sessions.load("s"), Event("run_terminal", "again", NOW, {"run_id": "r"}))
    (item,) = svc.store.list()
    assert item.fact.task == "整理照片\n仅今年\n先预览"
    assert recall_query(item.fact) == "整理照片 整理照片 仅今年 先预览"
    assert item.fact.reply == "清单\n继续吗？"
    assert svc.run_once()
    assert not svc.run_once()
    assert generator.calls == 1


def test_approval_recovery_and_resume_keep_pending_input_separate(tmp_path: Path) -> None:
    svc, _ = service(tmp_path)
    for event in (
        _turn_receipt("first", "整理照片", first=True),
        applied_input_event("r", 1, ["first"]),
        _turn_receipt("new", "不要动原图"),
        Event(
            "assistant_message",
            "draft",
            NOW,
            {"content": "正在移", "partial": True},
            {"run_id": "r"},
        ),
    ):
        svc.sessions.append_event("s", event)
    svc.on_terminal(_completed_run())
    assert svc.store.list() == []
    svc.on_approval({"request_id": "a", "session_id": "s", "run_id": "r", "status": "pending"})
    svc.on_recovered(svc.sessions.load("s"), Event("run_terminal", "crash", NOW, {"run_id": "r"}))
    assert {record.fact.kind for record in svc.store.list()} == {"run_interrupted", "needs_action"}
    assert {(i.fact.task, i.fact.reply) for i in svc.store.list()} == {("整理照片", "")}
    for event in (
        Event(
            "run_started",
            "start",
            NOW,
            {"run_id": "next", "source_run_id": "r", "root_run_id": "r"},
            {"run_id": "next"},
        ),
        applied_input_event("next", 1, ["new"]),
        Event(
            "assistant_message",
            "answer",
            NOW,
            {"content": "已生成预览"},
            {"run_id": "next", "reply_to_user_message_id": "new"},
        ),
    ):
        svc.sessions.append_event("s", event)
    svc.on_terminal(replace(_completed_run(), run_id="next"))
    (ready,) = (i.fact for i in svc.store.list() if i.fact.kind == "reply_ready")
    assert (ready.task, ready.reply) == ("整理照片\n不要动原图", "已生成预览")


def test_notification_task_and_recall_keep_the_latest_correction(tmp_path: Path) -> None:
    svc, _ = service(tmp_path)
    initial = "按月整理" + "甲" * 500
    change = "只列出清单，先不要移动。"
    for event in (
        _turn_receipt("first", initial, first=True),
        _turn_receipt("change", change),
        applied_input_event("r", 1, ["first", "change"]),
        _turn_receipt("pending", "删掉重复项"),
    ):
        svc.sessions.append_event("s", event)
    state = session_reader(svc.sessions).state("s")
    for projection in (state, svc.sessions.load("s")):
        item = svc._session_fact(
            projection, event_key="run:s:r", kind="run_interrupted", run_id="r"
        )
        assert item.task == initial[:100] + "…\n" + (initial + "\n" + change)[-198:]
        query = recall_query(replace(item, title="相册" * 60))
        assert query.endswith(change) and len(query) <= 400


def test_scheduled_task_does_not_borrow_an_unrelated_user_message(tmp_path: Path) -> None:
    svc, _ = service(tmp_path)
    svc.sessions.append_event(
        "s",
        Event(
            "user_message",
            "scheduled",
            NOW,
            {"content": "汇总天气", "request_source": {"kind": "scheduled_task"}},
            {"run_id": "r"},
        ),
    )
    svc.sessions.append_event(
        "s", Event("user_message", "later", NOW, {"content": "晚餐食谱"}, {"run_id": "other"})
    )
    state = session_reader(svc.sessions).state("s")
    for run, expected in (("r", "汇总天气"), ("unknown", "")):
        notice = svc._session_fact(state, event_key="event", kind="run_failed", run_id=run)
        assert notice.task == expected


def test_terminal_and_recovery_share_id_and_todo_agent_is_excluded(tmp_path: Path) -> None:
    svc, _ = service(tmp_path)
    reply = "目录说明。\n" * 450 + "你希望整理哪个目录？"
    svc.sessions.append_event(
        "s",
        Event(
            type="assistant_message",
            uuid="a",
            ts=NOW,
            payload={"content": reply},
            meta={"run_id": "r"},
        ),
    )
    snapshot = _completed_run()
    svc.on_terminal(replace(snapshot, source_kind="todo_reminder"))
    assert svc.snapshot() == []
    svc.on_terminal(snapshot)
    assert svc.store.list()[0].fact.reply == reply
    svc.on_recovered(
        svc.sessions.load("s"),
        Event(type="run_terminal", uuid="new", ts=NOW, payload={"run_id": "r"}),
    )
    assert len(svc.snapshot()) == 1


@pytest.mark.parametrize(
    "outcome,reason,presentation,expected_kind",
    [
        (RunOutcome.COMPLETED, "end_turn", "conversation", "reply_ready"),
        (RunOutcome.FAILED, "executor_error", "conversation", "run_failed"),
        (RunOutcome.CANCELLED, "client_disconnected", "conversation", "run_interrupted"),
        (RunOutcome.COMPLETED, "end_turn", "ambient", "ambient"),
    ],
)
def test_terminal_notifications_use_the_current_session_display_title(
    tmp_path: Path, outcome: RunOutcome, reason: str, presentation: str, expected_kind: str
) -> None:
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    metadata.set_display_title("s", "旅行照片方案")
    svc, generator = service(tmp_path, session_metadata_store=metadata)
    svc.sessions.append_event(
        "s",
        Event(
            type="assistant_message",
            uuid="reply",
            ts=NOW,
            payload={"content": "你希望按年份还是地点分类？"},
            meta={"run_id": "r"},
        ),
    )
    svc.on_terminal(
        RunSnapshot(
            run_id="r",
            session_id="s",
            status=RunStatus.TERMINAL,
            outcome=outcome,
            reason_code=reason,
            channel="text",
            origin="ag_ui",
            control_scope=None,
            created_at=NOW,
            started_at=NOW,
            finished_at=NOW,
            version=3,
            presentation=presentation,
        )
    )
    item = svc.store.list()[0]
    assert item.fact.title == "旅行照片方案"
    assert item.fact.kind == expected_kind
    assert svc.sessions.load("s").initial_title == "整理照片"
    assert generator.calls == 0


def test_session_rename_updates_later_approval_and_recovery_notification_titles(
    tmp_path: Path,
) -> None:
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    metadata.set_display_title("s", "旅行照片方案")
    svc, generator = service(tmp_path, session_metadata_store=metadata)
    svc.approvals = cast(
        Any, SimpleNamespace(pending=lambda: [SimpleNamespace(request_id="approval-title")])
    )
    svc.on_approval(
        {"request_id": "approval-title", "session_id": "s", "run_id": "r", "status": "pending"}
    )
    first = svc.store.list()[0]
    assert first.fact.kind == "needs_action"
    assert first.fact.title == "旅行照片方案"
    metadata.set_display_title("s", "家庭相册整理")
    svc.on_recovered(
        svc.sessions.load("s"),
        Event(type="run_terminal", uuid="recovery", ts=NOW, payload={"run_id": "later-run"}),
    )
    recovered = next(item for item in svc.store.list() if item.fact.kind == "run_interrupted")
    assert recovered.fact.title == "家庭相册整理"
    assert svc.store.get(first.notification_id).fact.title == "旅行照片方案"
    assert generator.calls == 0


@pytest.mark.parametrize(
    "metadata_state",
    ["not-injected", "missing-file", "empty-title", "invalid-json", "invalid-utf8", "io-error"],
)
def test_unavailable_session_display_title_falls_back_without_losing_notification(
    tmp_path: Path, metadata_state: str
) -> None:
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    if metadata_state == "empty-title":
        metadata.set_display_title("s", "")
    elif metadata_state == "invalid-json":
        metadata.path.write_text("{invalid", encoding="utf-8")
    elif metadata_state == "invalid-utf8":
        metadata.path.write_bytes(b"\xff")
    elif metadata_state == "io-error":
        metadata.path.mkdir()
    svc, generator = service(
        tmp_path, session_metadata_store=None if metadata_state == "not-injected" else metadata
    )
    svc.on_recovered(
        svc.sessions.load("s"),
        Event(type="run_terminal", uuid="recovery", ts=NOW, payload={"run_id": "r"}),
    )
    item = svc.store.list()[0]
    assert item.fact.title == "整理照片"
    assert item.generation_status == "pending"
    assert item.delivery["status"] == "pending"
    assert generator.calls == 0


def test_todo_notification_keeps_its_todo_title_when_session_has_a_display_title(
    tmp_path: Path,
) -> None:
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    metadata.set_display_title("s", "旅行照片方案")
    svc, generator = service(tmp_path, session_metadata_store=metadata)
    occurrence = ReminderOccurrence(
        id="occurrence-title",
        reminder_id="reminder-title",
        todo_id="todo-title",
        scheduled_at_utc=NOW,
        facts=ReminderFacts(
            occurrence_id="occurrence-title",
            todo_id="todo-title",
            reminder_id="reminder-title",
            title="起身活动",
            description="喝点水。",
            scheduled_at_utc=NOW,
            scheduled_local=NOW,
            timezone="UTC",
            recurrence="once",
            todo_status=TodoStatus.OPEN,
        ),
        state=OccurrenceState.DELIVERED,
        destination_kind="conversation",
        destination_id="s",
        delivery_receipt=None,
        agent_response_status=AgentResponseStatus.PENDING,
        attempt_count=0,
        next_attempt_at=None,
        claim_until=None,
        created_at=NOW,
        updated_at=NOW,
        persistence_session_id="s",
    )
    notification_id = svc.on_todo(occurrence)
    item = svc.store.get(notification_id)
    assert item.fact.kind == "todo_due"
    assert item.fact.title == "起身活动"
    assert generator.calls == 0


@pytest.mark.parametrize("phased", [False, True])
@pytest.mark.parametrize(
    "provider,model,preset,budget",
    [
        ("kimi", "kimi/kimi-k3", "low", 2048),
        ("deepseek", "deepseek/deepseek-flash", "off", 512),
        (
            "custom",
            "custom/00000000-0000-0000-0000-000000000001/00000000-0000-0000-0000-000000000002",
            "none",
            2048,
        ),
    ],
)
def test_prompt_uses_settings_minimum_persona_and_filtered_memory(
    tmp_path: Path, phased: bool, provider: str, model: str, preset: str, budget: int
) -> None:
    reader = DesktopSettingsReader(tmp_path / "settings.json")
    reader.path.write_text(
        json.dumps({"chatModel": {"provider": provider, "model": model}}), encoding="utf-8"
    )
    persona = EffectivePersonaStore(
        user_file=tmp_path / "persona.md",
        internal_dir=tmp_path / "internal",
        builtin_loader=lambda: "# 同伴\n自然交流。",
    )
    context = MemoryContext(
        "must-not-inject-rendered",
        [
            MemoryItem("用户喜欢短句", "core", "core", 1),
            MemoryItem("旧气泡", "episodic", "episodic:notification-presented:old", 1),
            MemoryItem("用户整理照片", "episodic", "episodic:normal", 1),
        ],
    )
    requests: list[ModelRequest] = []
    configs: list[Any] = []

    def stream(request: ModelRequest) -> Iterator[LLMTextDelta | LLMTurnDone]:
        from llm_providers import ProviderAssistantItem, ProviderAssistantTurn

        requests.append(request)
        text = "照片有新回复，回来看看吧。"
        if phased:
            yield LLMTextDelta("过程说明" * 100, phase="commentary")
            yield LLMTextDelta(text, phase="final_answer")
            yield LLMTurnDone(
                "end_turn",
                assistant_turn=ProviderAssistantTurn(
                    "过程说明" * 100 + text,
                    text_items=(
                        ProviderAssistantItem("progress", 0, "过程说明" * 100, "commentary"),
                        ProviderAssistantItem("final", 1, text, "final_answer"),
                    ),
                ),
            )
        else:
            yield LLMTextDelta(text)
            yield LLMTurnDone("end_turn")

    def factory(config: Any) -> Any:
        configs.append(config)
        return SimpleNamespace(stream=stream)

    memory = SimpleNamespace(retrieve=lambda *args, **kwargs: context)
    gen = NotificationGenerator(
        reader=reader, factory=cast(Any, factory), persona=persona, memory=cast(Any, memory)
    )
    assert (
        gen.generate(fact(), stopping=threading.Event(), still_valid=lambda: True)
        == "照片有新回复，回来看看吧。"
    )
    assert configs[0].reasoning_preset == preset
    assert requests[0].settings["max_tokens"] == budget
    assert requests[0].tools is None
    assert not requests[0].control.allow_retries
    text = str(requests[0].messages)
    assert "自然交流" in text and "用户喜欢短句" in text
    assert "旧气泡" not in text and "must-not-inject-rendered" not in text
    assert memory_block(context)[1:] == (1, 2)


@pytest.mark.parametrize(
    "model,preset",
    [
        ("kimi/kimi-k2.5", "off"),
        ("kimi/kimi-k3", "low"),
        ("deepseek/deepseek-flash", "off"),
    ],
)
def test_catalog_minimum(model: str, preset: str) -> None:
    assert minimum_model_runtime_config(model).reasoning_preset == preset


@pytest.mark.parametrize("error", [TimeoutError("deadline"), LLMContextWindowError("too long")])
def test_failed_generation_uses_fallback_once_and_expiration_prevents_presentation(
    tmp_path: Path, error: Exception
) -> None:
    svc, _generator = service(tmp_path)
    calls: list[int] = []

    def fail(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        raise error

    svc.generator = cast(NotificationGenerator, SimpleNamespace(generate=fail))
    item = svc.accept(fact())
    assert svc.run_once()
    ready = svc.store.get(item.notification_id)
    assert ready.text_source == "fallback"
    assert ready.text == "「整理照片」有新回复了，方便时回来看看吧。"
    assert not svc.run_once()
    assert calls == [1]
    svc.clock = lambda: NOW + timedelta(days=2)
    with pytest.raises(NotificationConflict):
        svc.prepare(item.notification_id, version=ready.version, window_id="bubble")
    assert svc.store.get(item.notification_id).generation_status == "expired"


def test_ambient_is_provided_and_does_not_call_notification_model(tmp_path: Path) -> None:
    svc, generator = service(tmp_path)
    svc.sessions.append_event(
        "s",
        Event(
            type="assistant_message",
            uuid="a",
            ts=NOW,
            payload={"content": "该休息一下啦。"},
            meta={"run_id": "ambient-run"},
        ),
    )
    snapshot = RunSnapshot(
        run_id="ambient-run",
        session_id="s",
        status=RunStatus.TERMINAL,
        outcome=RunOutcome.COMPLETED,
        reason_code="end_turn",
        channel="text",
        origin="system_trigger",
        control_scope=None,
        created_at=NOW,
        started_at=NOW,
        finished_at=NOW,
        version=3,
        source_kind="cron:bedtime",
        presentation="ambient",
        output_visibility="user",
    )
    svc.on_terminal(snapshot)
    svc.run_once()
    item = svc.store.list()[0]
    assert item.fact.kind == "ambient"
    assert item.text_source == "provided"
    assert item.text == "该休息一下啦。"
    assert generator.calls == 0


def test_approval_resolution_invalidates_prepared_notification(tmp_path: Path) -> None:
    svc, generator = service(tmp_path)
    pending = [SimpleNamespace(request_id="approval-1")]
    svc.approvals = cast(Any, SimpleNamespace(pending=lambda: tuple(pending)))
    payload: dict[str, object] = {
        "request_id": "approval-1",
        "session_id": "s",
        "run_id": "r",
        "status": "pending",
    }
    svc.on_approval(payload)
    svc.run_once()
    item = svc.store.list()[0]
    prepared = svc.prepare(item.notification_id, version=item.version, window_id="bubble")
    pending.clear()
    svc.on_approval({**payload, "status": "approved"})
    with pytest.raises(NotificationConflict):
        svc.presented(
            item.notification_id,
            attempt=prepared.delivery["attempt"],
            text=item.text,
            truncated=False,
        )
    assert svc.store.get(item.notification_id).delivery["status"] == "invalidated"
    assert generator.calls == 1


@pytest.mark.parametrize("provided", [True, False])
def test_sound_arrives_before_ui_and_never_repeats_for_delivery_or_snapshot(
    tmp_path: Path, provided: bool
) -> None:
    svc, generator = service(tmp_path)
    signals: list[tuple[dict[str, Any], bool]] = []
    svc.publisher = lambda item, sound: signals.append((item, sound))
    item = svc.accept(fact(), provided_text="ready" if provided else None)
    if not provided:
        assert not any(sound for _, sound in signals)
        assert svc.run_once()
    ready = svc.store.get(item.notification_id)
    assert [wire["notificationId"] for wire, sound in signals if sound] == [item.notification_id]
    assert ready.delivery["status"] == "pending"
    assert ready.delivery["presentedAt"] is None
    assert ready.delivery["memorySummary"] is None
    count = len(signals)
    svc.snapshot()
    assert len(signals) == count
    prepared = svc.prepare(item.notification_id, version=ready.version, window_id="bubble")
    svc.presented(
        item.notification_id, attempt=prepared.delivery["attempt"], text=ready.text, truncated=False
    )
    svc.presented(
        item.notification_id, attempt=prepared.delivery["attempt"], text=ready.text, truncated=False
    )
    shown = svc.store.get(item.notification_id)
    svc.dismiss(item.notification_id, version=shown.version)
    svc.accept(fact(), provided_text="ready" if provided else None)
    assert not any(sound for _, sound in signals[count:])
    assert generator.calls == (0 if provided else 1)


@pytest.mark.parametrize("quiet", ["muted", "locked", "viewing"])
def test_quiet_arrival_is_not_replayed_after_settings_or_visibility_changes(
    tmp_path: Path, quiet: str
) -> None:
    svc, _ = service(tmp_path)
    signals: list[bool] = []
    svc.publisher = lambda _, sound: signals.append(sound)
    if quiet == "muted":
        svc.reader.path.write_text('{"notificationSoundEnabled": false}', encoding="utf-8")
    else:
        svc.presence.update_desktop(desktop(state="locked" if quiet == "locked" else "active"))
    item = svc.accept(fact(), provided_text="ready")
    assert not any(signals)
    svc.reader.path.write_text("{}", encoding="utf-8")
    svc.presence.update_desktop(replace(desktop("other"), observed_at=NOW + timedelta(seconds=1)))
    svc.snapshot()
    svc.accept(fact(), provided_text="ready")
    if quiet != "viewing":
        prepared = svc.prepare(item.notification_id, version=item.version, window_id="bubble")
        svc.presented(
            item.notification_id,
            attempt=prepared.delivery["attempt"],
            text=item.text,
            truncated=False,
        )
    assert not any(signals)


def test_arrivals_outside_four_row_stack_sound_without_presentation(tmp_path: Path) -> None:
    svc, _ = service(tmp_path)
    signals: list[str] = []
    svc.publisher = lambda wire, sound: signals.append(wire["notificationId"]) if sound else None
    items = [
        svc.accept(replace(fact(), event_key=f"run:{index}"), provided_text="ready")
        for index in range(6)
    ]
    assert signals == [item.notification_id for item in items]
    assert all(item.delivery["presentedAt"] is None for item in svc.store.list())
    first = items[0]
    svc.dismiss(first.notification_id, version=first.version)
    for item in items[1:]:
        prepared = svc.prepare(item.notification_id, version=item.version, window_id="bubble")
        svc.presented(
            item.notification_id,
            attempt=prepared.delivery["attempt"],
            text=item.text,
            truncated=False,
        )
    assert len(signals) == 6


def test_lost_arrival_signal_is_not_retried_after_store_reopen(tmp_path: Path) -> None:
    svc, _ = service(tmp_path)

    def fail(_wire: dict[str, Any], _sound: bool) -> None:
        raise RuntimeError("disconnected")

    svc.publisher = fail
    item = svc.accept(fact(), provided_text="ready")
    svc.store = NotificationStore(svc.store.path)
    signals: list[bool] = []
    svc.publisher = lambda _, sound: signals.append(sound)
    svc.accept(fact(), provided_text="ready")
    svc.snapshot()
    assert signals == [False]
    assert svc.store.get(item.notification_id).delivery["presentedAt"] is None


@pytest.mark.asyncio
async def test_live_sound_crosses_sse_once_and_reconnection_has_no_replay(tmp_path: Path) -> None:
    import asyncio

    from agent.runtime.listeners import ListenerRegistry, Subscriber
    from agent_bridge.push.protocol import encode_envelope_sse

    svc, _ = service(tmp_path)
    listeners = ListenerRegistry()
    svc.publisher = listeners.publish_notification_change

    def subscribe() -> Subscriber:
        sub = Subscriber(
            loop=asyncio.get_running_loop(), accept_kinds=frozenset({"notification_changed"})
        )
        listeners.register(sub)
        return sub

    first = subscribe()
    item = svc.accept(fact(), provided_text="ready")
    event = await asyncio.wait_for(first.queue.get(), timeout=1)
    payload = json.loads(encode_envelope_sse(event).decode().split("data: ", 1)[1])
    assert payload["notification_sound"] is True
    assert payload["notification"]["notificationId"] == item.notification_id
    assert payload["notification"]["delivery"]["presentedAt"] is None
    listeners.unregister(first.id)
    second = subscribe()
    svc.snapshot()
    await asyncio.sleep(0)
    assert second.queue.empty()
    svc.accept(fact(), provided_text="ready")
    repeated = await asyncio.wait_for(second.queue.get(), timeout=1)
    assert repeated.notification_sound is False
    listeners.unregister(second.id)


def test_sound_bookkeeping_failure_does_not_block_notification_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _ = service(tmp_path)

    def fail(_id: str) -> bool:
        raise RuntimeError("sound bookkeeping unavailable")

    monkeypatch.setattr(svc.store, "consume_sound", fail)
    signals: list[tuple[dict[str, Any], bool]] = []
    svc.publisher = lambda item, sound: signals.append((item, sound))
    item = svc.accept(fact(), provided_text="ready")
    assert signals == [(item.to_wire(), False)]
    assert svc.snapshot() == [item.to_wire()]
