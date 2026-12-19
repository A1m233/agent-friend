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
from agent.sessions import ToolTransactionReconciler
from agent.sessions.metadata import SessionMetadataStore
from agent.sessions.reading import session_reader
from agent.sessions.reading.turns import RecoveredEvents, completed_reply, turn_inputs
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
        clock=lambda: NOW,
    )
    return result, generator


def test_private_run_does_not_emit_public_notifications(tmp_path: Path) -> None:
    svc, generator = service(tmp_path)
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
    assert generator.calls == 0


def test_retire_legacy_workspace_notices_preserves_other_deliveries(tmp_path: Path) -> None:
    svc, generator = service(tmp_path)
    unrelated = svc.accept(fact(), provided_text="本轮结果")
    svc.approvals = cast(Any, SimpleNamespace(pending=lambda: (SimpleNamespace(request_id="a"),)))
    approval = svc.accept(
        replace(fact(), event_key="workspace:" + "d" * 64, kind="needs_action", approval_id="a"),
        provided_text="请确认",
    )
    old = [
        svc.store.accept(
            replace(fact(), event_key="workspace:" + key * 64, kind="needs_action", run_id=None),
            provided_text="旧版工作区计量提示",
        )
        for key in "abc"
    ]
    for item in old[1:]:
        prepared = svc.store.prepare(item.notification_id, version=item.version, window_id="bubble")
    svc.store.presented(
        old[-1].notification_id,
        attempt=prepared.delivery["attempt"],
        text=prepared.text,
        truncated=False,
        now=NOW,
    )
    cursor, _ = svc.store.snapshot_since(None)
    signals: list[bool] = []
    svc.publisher = lambda _, sound: signals.append(sound)
    svc.start()
    try:
        # The first cursor after upgrading must carry the closure even for an
        # already visible bubble. No new reminder or approval is created.
        changes = svc.snapshot_since(cursor)
        assert len(changes["notifications"]) == 3
        assert [svc.store.get(i.notification_id).delivery["status"] for i in old] == [
            "invalidated",
            "invalidated",
            "dismissed",
        ]
        assert svc.store.get(unrelated.notification_id) == unrelated
        assert svc.store.get(approval.notification_id).delivery["status"] == "pending"
        assert svc.store.get(approval.notification_id) == approval
        assert svc.snapshot_since(changes["cursor"])["notifications"] == []
        assert not any(signals) and generator.calls == 0
    finally:
        svc.stop()
    # Check the memory outcome deterministically, even when shutdown ran before
    # the worker's first projection.
    svc._project_memory()
    version = svc.store.get(old[-1].notification_id).version
    svc.start()
    try:
        assert svc.store.get(old[-1].notification_id).version == version
        assert svc.store.get(old[-1].notification_id).delivery["memoryStatus"] == "discarded"
        assert not any(signals) and generator.calls == 0
    finally:
        svc.stop()


def test_legacy_notices_cannot_be_presented_or_replayed_on_reconnect(tmp_path: Path) -> None:
    svc, generator = service(tmp_path)
    other = NotificationStore(svc.store.path)
    cursor = svc.snapshot_since(None)["cursor"]
    item = other.accept(
        replace(fact(), event_key="workspace:" + "a" * 64, kind="needs_action", run_id=None),
        provided_text="旧版工作区计量提示",
    )
    prepared = other.prepare(item.notification_id, version=item.version, window_id="bubble")
    with pytest.raises(NotificationConflict):
        svc.presented(
            item.notification_id,
            attempt=prepared.delivery["attempt"],
            text=item.text,
            truncated=False,
        )
    with pytest.raises(NotificationConflict):
        svc.prepare(item.notification_id, version=prepared.version, window_id="bubble")
    assert svc.store.get(item.notification_id).delivery["status"] == "invalidated"
    later = other.accept(
        replace(fact(), event_key="workspace:" + "b" * 64, kind="needs_action", run_id=None),
        provided_text="旧版工作区计量提示",
    )
    showing = other.prepare(later.notification_id, version=later.version, window_id="old")
    other.presented(
        later.notification_id,
        attempt=showing.delivery["attempt"],
        text=later.text,
        truncated=False,
        now=NOW,
    )
    assert len(svc.snapshot_since(cursor)["notifications"]) == 2
    assert svc.store.get(later.notification_id).delivery["status"] == "dismissed"
    assert generator.calls == 0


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


def test_notification_requests_cannot_cross_bridge_instances(tmp_path: Path) -> None:
    svc, _ = service(tmp_path)
    item = svc.accept(fact())
    assert svc.run_once()
    app = FastAPI()
    register_routes(
        app,
        cast(
            BridgeRuntime,
            SimpleNamespace(
                notification_service=svc,
                settings=SimpleNamespace(dev_mode=False),
                runtime_identity=SimpleNamespace(bridge_instance_id="current"),
            ),
        ),
    )
    client = TestClient(app)
    root = "/v1/notifications"
    url = f"{root}/{item.notification_id}"
    old = {"expectedRuntimeInstanceId": "old"}
    current = {"expectedRuntimeInstanceId": "current"}
    assert client.get(root, params=old).status_code == 409
    ready = client.get(root, params=current).json()["notifications"][0]
    prepare = {"version": ready["version"], "windowId": "bubble"}
    assert client.post(url + "/prepare", json={**prepare, **old}).status_code == 409
    claimed = client.post(url + "/prepare", json={**prepare, **current}).json()
    assert claimed["attempt"] == 1
    receipt = {"attempt": claimed["attempt"], "text": claimed["text"]}
    dismiss = {"version": claimed["notification"]["version"]}
    assert client.post(url + "/presented", json={**receipt, **old}).status_code == 409
    assert client.post(url + "/dismiss", json={**dismiss, **old}).status_code == 409
    confirmed = client.post(url + "/presented", json={**receipt, **current}).json()
    assert confirmed["notification"]["delivery"]["status"] == "presented"
    assert not confirmed["playSound"]
    dismiss = {"version": confirmed["notification"]["version"]}
    assert client.post(url + "/dismiss", json={**dismiss, **current}).status_code == 200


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


@pytest.mark.parametrize("extra", [10, 1000])
def test_recovery_collects_only_selected_turns_in_one_history_pass(extra: int) -> None:
    class MeasuredHistory(list[Event]):
        visited = 0

        def __reversed__(self) -> Iterator[Event]:
            for event in super().__reversed__():
                self.visited += 1
                yield event

    history = MeasuredHistory(
        Event("user_message", f"other-{i}", NOW, {"content": "other"}, {"run_id": f"unrelated-{i}"})
        for i in range(extra)
    )
    history.extend(
        [
            _turn_receipt("first", "first", first=True),
            _turn_receipt("supplement", "supplement"),
            Event(
                "run_started",
                "start",
                NOW,
                {"run_id": "next", "source_run_id": "r"},
                {"run_id": "next"},
            ),
            applied_input_event("next", 1, ["supplement"]),
            # The new run must not retroactively adopt a later input from its parent.
            _turn_receipt("late", "late"),
            Event("user_message", "third-input", NOW, {"content": "separate"}, {"run_id": "third"}),
        ]
    )
    turns = RecoveredEvents.for_runs(history, {"r", "next", "third"}, include_replies=False)
    assert history.visited == len(history)
    assert turns["r"].event("late") is not None
    assert turns["next"].event("late") is None
    assert turns["third"].event("first") is None
    assert turns["third"].event("other-0") is None
    source = turn_inputs(turns["next"], "next")
    assert source.initial and source.initial.uuid == "first"
    assert [e.uuid for e in source.supplements] == ["supplement"]


def test_multiple_recovered_notifications_reuse_verified_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _ = service(tmp_path)
    for rid in ("a", "b"):
        meta = {"run_id": rid, "owner_runtime_instance_id": "old"}
        svc.sessions.append_event(
            "s", Event("user_message", f"in-{rid}", NOW, {"content": rid}, meta)
        )
        svc.sessions.append_event(
            "s", Event("run_started", f"start-{rid}", NOW, {"run_id": rid}, meta)
        )
    reconciler = ToolTransactionReconciler(svc.sessions, runtime_instance_id="new")
    reconciler.add_recovered_turn_observer(svc.on_recovered)
    monkeypatch.setattr(RecoveredEvents, "for_run", lambda *_: pytest.fail("per-terminal reread"))
    assert reconciler.reconcile_session("s").appended_run_terminals == 2
    assert reconciler.reconcile_session("s").appended_run_terminals == 0
    assert sorted((item.fact.run_id, item.fact.task) for item in svc.store.list()) == [
        ("a", "a"),
        ("b", "b"),
    ]


@pytest.mark.parametrize(
    ("origin", "before", "expected"),
    [
        ("absent", None, "text"),
        ("unrecognized", None, ""),
        ("withdrawn", None, ""),
        ("absent", "commentary", ""),
        ("absent", "unknown", ""),
        (None, "commentary", "text"),  # Existing histories lack origin evidence.
        ("absent", "final_answer", ""),
    ],
)
def test_completed_notice_uses_same_reply_evidence_live_and_recovered(
    tmp_path: Path, origin: str | None, before: str | None, expected: str
) -> None:
    svc, generator = service(tmp_path)
    meta = {"run_id": "r", "reply_to_user_message_id": "first", "assistant_segment_id": "seg"}
    payload = {"content": "text", "phase": "unknown"}
    if origin:
        payload["phase_origin"] = origin
    rows = [
        _turn_receipt("first", "整理照片", first=True),
        applied_input_event("r", 1, ["first"]),
        Event("assistant_message", "pre", NOW, {"content": "pre", "phase": "unknown"}, meta),
        Event("tool_call_result", "tool", NOW, {"content": "raw"}, meta),
        Event("assistant_phase", "status", NOW, {"validation": "missing_final"}, meta),
    ]
    if before:
        rows.append(Event("assistant_message", "a", NOW, {"content": "a", "phase": before}, meta))
    rows.append(Event("assistant_message", "b", NOW, payload, meta))
    rows.append(_turn_receipt("not-applied", "稍等"))
    for row in rows:
        svc.sessions.append_event("s", row)
    assert completed_reply(RecoveredEvents.for_run(rows, "r"), "r") == expected
    svc.on_terminal(_completed_run())
    assert [item.fact.reply for item in svc.store.list()] == ([expected] if expected else [])
    assert svc.run_once() == bool(expected)
    assert generator.calls == int(bool(expected))


@pytest.mark.parametrize("kind", ["image", "new_input", "conflict", "tool"])
def test_no_notification_borrows_an_earlier_answer(tmp_path: Path, kind: str) -> None:
    svc, generator = service(tmp_path)
    meta = {"run_id": "r", "reply_to_user_message_id": "first", "assistant_segment_id": "seg"}
    rows = [_turn_receipt("first", "整理照片", first=True), applied_input_event("r", 1, ["first"])]
    if kind == "image":
        payload = {"content": "internal", "generated_image": {}, "phase": "unknown"}
        rows.append(Event("assistant_message", "receipt", NOW, payload, meta))
    else:
        answer = {"content": "old", "phase": "final_answer"}
        rows.append(Event("assistant_message", "old", NOW, answer, meta))
        if kind == "new_input":
            rows.extend([_turn_receipt("new", "先预览"), applied_input_event("r", 2, ["new"])])
        elif kind == "conflict":
            rows.append(Event("assistant_phase", "status", NOW, {"validation": "conflict"}, meta))
        else:
            rows.append(Event("tool_call_request", "tool", NOW, {}, meta))
    for row in rows:
        svc.sessions.append_event("s", row)
    assert completed_reply(RecoveredEvents.for_run(rows, "r"), "r") == ""
    svc.on_terminal(_completed_run())
    assert not svc.store.list()
    assert not svc.run_once()
    assert generator.calls == 0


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


def test_idle_notification_cost_is_independent_of_completed_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    svc, _ = service(tmp_path)
    query_counts: list[tuple[int, int]] = []
    real_connect = sqlite3.connect
    for size in (10, 5000):
        with svc.store._transaction() as conn:
            for i in range(0 if size == 10 else 10, size):
                event = replace(fact(), event_key=f"ended-{i}")
                conn.execute(
                    "INSERT INTO notifications VALUES (?,?,?,'ready','text','provided',1,?,?,NULL)",
                    (
                        event.notification_id,
                        "local:" + event.event_key,
                        json.dumps(event.to_dict()),
                        NOW.isoformat(),
                        NOW.isoformat(),
                    ),
                )
                conn.execute(
                    "INSERT INTO notification_deliveries VALUES (?,'pet',?)",
                    (
                        event.notification_id,
                        json.dumps(
                            {
                                "status": "dismissed",
                                "presentedAt": NOW.isoformat(),
                                "memoryStatus": "projected",
                            }
                        ),
                    ),
                )
            epoch, revision = conn.execute(
                "SELECT epoch, (SELECT MAX(revision) FROM notification_changes) FROM notification_ledger_identity"
            ).fetchone()
        sql: list[str] = []
        steps = 0

        def count() -> int:
            nonlocal steps
            steps += 1
            return 0

        def connect(*args: Any, queries: list[str] = sql, **kwargs: Any) -> sqlite3.Connection:
            connection: sqlite3.Connection = real_connect(*args, **kwargs)
            connection.set_trace_callback(queries.append)
            connection.set_progress_handler(count, 1)
            return connection

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", connect)
            assert not svc.run_once()
            empty = svc.snapshot_since(f"{epoch}.{revision}")
            assert empty["notifications"] == []
        assert not any("BEGIN IMMEDIATE" in q for q in sql)
        query_counts.append((sum(q.lstrip().upper().startswith("SELECT") for q in sql), steps))
    assert query_counts[1][0] == query_counts[0][0]
    assert query_counts[1][1] <= query_counts[0][1] + 30


def test_worker_observes_commit_between_empty_check_and_sleep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc, _ = service(tmp_path)
    reached = threading.Event()
    resume = threading.Event()
    generated = threading.Event()
    original = svc.store.claim_next
    timeouts: list[float] = []
    wait = svc._wake.wait_for

    def claim() -> Any:
        item = original()
        if not reached.is_set():
            reached.set()
            assert resume.wait(5)
        return item

    def waiting(predicate: Callable[[], bool], timeout: float) -> bool:
        timeouts.append(timeout)
        return wait(predicate, timeout)

    def publish(r: dict[str, Any], sound: bool) -> None:
        if r["generationStatus"] == "ready":
            generated.set()

    svc.publisher = publish
    monkeypatch.setattr(svc.store, "claim_next", claim)
    monkeypatch.setattr(svc._wake, "wait_for", waiting)
    thread = threading.Thread(target=svc._worker)
    thread.start()
    try:
        assert reached.wait(5)
        svc.accept(fact())
        resume.set()
        assert generated.wait(5)
        assert svc.store.get(fact().notification_id).generation_status == "ready"
        assert timeouts and min(timeouts) > 5
    finally:
        resume.set()
        svc.quiesce()
        thread.join(5)
    assert not thread.is_alive()


def test_worker_discovers_external_commit_without_local_signal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import sys

    import agent_bridge.notifications.service as notifications

    svc, _ = service(tmp_path)
    item = svc.accept(fact(), provided_text="given")
    ready = threading.Event()
    resting = threading.Event()
    wait = svc._wake.wait_for

    def observe(predicate: Callable[[], bool], timeout: float) -> bool:
        resting.set()
        return wait(predicate, timeout)

    monkeypatch.setattr(notifications, "_EXTERNAL_CHECK_SECONDS", 0.1)
    monkeypatch.setattr(svc._wake, "wait_for", observe)
    svc.publisher = lambda row, sound: ready.set() if row["generationStatus"] == "ready" else None
    thread = threading.Thread(target=svc._worker)
    thread.start()
    try:
        assert resting.wait(5)
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import sqlite3,sys\nwith sqlite3.connect(sys.argv[1]) as c:\n c.execute(\"UPDATE notifications SET generation_status='pending',version=version+1 WHERE notification_id=?\", (sys.argv[2],))",
                str(svc.store.path),
                item.notification_id,
            ],
            check=True,
            timeout=10,
        )
        assert ready.wait(5)
    finally:
        svc.quiesce()
        thread.join(5)
    assert not thread.is_alive()


def test_projection_batch_failure_yields_to_other_receipts_and_reopens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_bridge.notifications.service as notifications

    svc, _ = service(tmp_path)
    ids = []
    for i in range(5):
        item = svc.accept(replace(fact(), event_key=f"run-{i}"), provided_text="text")
        started = svc.prepare(item.notification_id, version=item.version, window_id="w")
        svc.presented(
            item.notification_id, attempt=started.delivery["attempt"], text="text", truncated=False
        )
        ids.append(item.notification_id)
    failing = sorted(ids)[0]
    episodes: set[str] = set()
    calls: list[str] = []

    # Model the interruption boundary between an idempotent memory write and its ledger receipt.
    def write(episode: Any) -> str:
        calls.append(episode.notification_id)
        episodes.add(episode.notification_id)
        if episode.notification_id == failing and calls.count(failing) == 1:
            raise OSError("reply interrupted")
        return "inserted"

    monkeypatch.setattr(notifications, "_PROJECTION_BATCH", 2)
    svc.memory = cast(Any, SimpleNamespace(record_host_episode=write))
    while svc.run_once():
        pass
    assert episodes == set(ids)
    assert svc.store.get(failing).delivery["memoryStatus"] == "pending"
    assert all(
        svc.store.get(i).delivery["memoryStatus"] == "projected" for i in ids if i != failing
    )
    assert len(calls) == len(ids) and 0 < svc._wait_seconds() <= 1
    svc.store = NotificationStore(svc.store.path)
    svc.clock = lambda: NOW + timedelta(seconds=2)
    assert not svc.run_once()
    assert svc.store.get(failing).delivery["memoryStatus"] == "projected"
    assert calls.count(failing) == 2


def test_incremental_snapshot_preserves_missed_changes_tombstones_and_expiry(
    tmp_path: Path,
) -> None:
    svc, _ = service(tmp_path)
    initial = svc.snapshot_since(None)
    other = NotificationStore(svc.store.path)
    a = other.accept(fact(), provided_text="text")
    b = other.accept(replace(fact(), event_key="second"), provided_text="other")
    other.dismiss(a.notification_id, version=a.version, now=NOW)
    delta = svc.snapshot_since(initial["cursor"])
    assert sorted(
        [(r["notificationId"], r["delivery"]["status"]) for r in delta["notifications"]]
    ) == sorted([(a.notification_id, "dismissed"), (b.notification_id, "pending")])
    assert not svc.snapshot_since(delta["cursor"])["notifications"]
    svc.clock = lambda: NOW + timedelta(days=2)
    later = svc.snapshot_since(delta["cursor"])
    assert [(r["notificationId"], r["generationStatus"]) for r in later["notifications"]] == [
        (b.notification_id, "expired")
    ]
    assert not svc.snapshot_since(later["cursor"])["notifications"]
    # A different Bridge opening the same ledger can continue the previous cursor.
    svc.store = NotificationStore(svc.store.path)
    assert svc.snapshot_since(later["cursor"]) == {"notifications": [], "cursor": later["cursor"]}
    assert len(svc.snapshot_since("different-ledger.90")["notifications"]) == 2


def test_disabled_memory_classifies_old_receipts_once_and_reenable_finds_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_bridge.notifications.service as notifications

    svc, _ = service(tmp_path)
    for i in range(5):
        # The old writer adds no memory capability hint to the display receipt.
        item = svc.store.accept(replace(fact(), event_key=f"old-{i}"), provided_text="hello")
        prepared = svc.store.prepare(item.notification_id, version=item.version, window_id="w")
        svc.store.presented(
            item.notification_id,
            attempt=prepared.delivery["attempt"],
            text=item.text,
            truncated=False,
            now=NOW,
        )
    monkeypatch.setattr(notifications, "_PROJECTION_BATCH", 2)
    iterations = 0
    while svc.run_once():
        iterations += 1
        assert iterations <= 2
    assert iterations == 2
    assert not svc.store.memory_candidates(limit=10, without_memory=True)
    pending = svc.store.memory_candidates(limit=10)
    assert len(pending) == 5 and all(r.delivery["memoryStatus"] == "pending" for r in pending)
    written: list[Any] = []
    svc.memory = cast(Any, SimpleNamespace(record_host_episode=lambda item: written.append(item)))
    while svc.run_once():
        pass
    assert len(written) == 5
    assert not svc.store.memory_candidates(limit=10)
