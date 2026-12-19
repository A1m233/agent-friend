from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from agent.scheduled_tasks import (
    ScheduledOccurrenceOutcome,
    ScheduledTaskService,
    ScheduledTaskStore,
)
from agent.scheduling import OnceSchedule
from agent.sessions.events import Event
from agent.sessions.reading import session_reader
from agent.sessions.store import SessionStore
from agent_bridge.presence import IMPresenceSnapshot
from agent_bridge.protocols.im.provider import OutboundSendResult
from agent_bridge.protocols.im.runtime import IMRuntime
from agent_bridge.protocols.im.state import IMBindingKey, IMStateStore
from agent_bridge.scheduled_tasks.notifications import ScheduledIMNotifications, final_run_text

from agent import JsonlSessionStore, Session

NOW = datetime(2026, 10, 27, tzinfo=UTC)
A = "qq|bot|c2c|user-a|session"
B = "qq|bot|c2c|user-b|session"


def event(kind: Any, run_id: str, **payload: Any) -> Event:
    return Event(type=kind, uuid=str(uuid4()), ts=NOW, payload=payload, meta={"run_id": run_id})


def setup(
    tmp_path: Path, *, enabled: bool = True, outcome: str = "completed", empty: bool = False
) -> tuple[Any, ...]:
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    service = ScheduledTaskService(store, clock=lambda: NOW)
    task = service.create(
        name="daily",
        instruction="work",
        target_session_id="session",
        persona_name="default",
        model_id="fake/model",
        schedule=OnceSchedule(NOW.replace(tzinfo=None) + timedelta(hours=1), "UTC"),
        notify_bound_im=enabled,
    )
    occurrence = service.run_now(task.id)
    claim = store.claim_pending(NOW)[0].occurrence
    sessions = JsonlSessionStore(tmp_path / "sessions")
    sessions.create(
        Session.new("scheduled", "default", "fake/model", session_id="session", created_at=NOW)
    )
    store.mark_terminal(
        occurrence.id,
        outcome=ScheduledOccurrenceOutcome(outcome),
        reason_code="test",
        now=NOW,
        session_created_at=NOW,
    )
    if not empty:
        sessions.append_events(
            "session",
            [
                event(
                    "assistant_message", claim.run_id or "", content="result", phase="final_answer"
                ),
                event(
                    "assistant_message",
                    "other-run",
                    content="PRIVATE OTHER RESULT",
                    phase="final_answer",
                ),
            ],
        )
    im = Mock()
    im.presence_snapshots.return_value = [
        IMPresenceSnapshot(
            "qq", "bot", "c2c", user, sid, True, None, binding_id=user, session_created_at=NOW
        )
        for user, sid in [("user-a", "session"), ("user-b", "session"), ("other", "other")]
    ]
    im.send_proactive.return_value = OutboundSendResult("delivered", "receipt")
    worker = ScheduledIMNotifications(store, cast(SessionStore, sessions), cast(IMRuntime, im))
    return store, service, task, claim, sessions, im, worker


def test_results_go_to_all_bound_targets_once_and_keep_run_identity(tmp_path: Path) -> None:
    store, _, _, occurrence, _, im, worker = setup(tmp_path)
    worker.deliver_pending()
    worker.deliver_pending()
    assert im.send_proactive.call_count == 2
    assert {call.args[0] for call in im.send_proactive.call_args_list} == {A, B}
    assert all(call.args[1].endswith("result") for call in im.send_proactive.call_args_list)
    summary = store.notifications.summary(occurrence.id)
    assert summary["state"] == "settled"
    assert [item["state"] for item in summary["deliveries"]] == ["delivered", "delivered"]


@pytest.mark.parametrize(
    "tool,run,status",
    [
        ("exec_command", "current", "not_started"),
        ("host_process_start", "current", "not_started"),
        ("host_process_start", "other", "not_started"),
        ("exec_command", "current", "unknown"),
        ("unrelated", "current", "not_started"),
    ],
)
def test_scheduled_reply_does_not_link_to_retired_workspace_recovery(
    tmp_path: Path, tool: str, run: str, status: str
) -> None:
    store, _, _, occurrence, sessions, im, worker = setup(tmp_path)
    code = "session_workspace_usage_unavailable"
    failure = {
        "error": code,
        "process_status": status,
        "workspace": {
            "reason": "access_denied",
            "recovery_state": "requires_confirmation",
            "relative_path": "PRIVATE",
        },
    }
    sessions.append_events(
        "session",
        [
            event(
                "tool_call_result",
                occurrence.run_id if run == "current" else "other-run",
                tool_name=tool,
                is_error=True,
                error_code=code,
                content=json.dumps(failure),
            ),
            event("assistant_message", occurrence.run_id, content="本轮回复", phase="final_answer"),
        ],
    )
    worker.deliver_pending()
    worker.deliver_pending()
    assert im.send_proactive.call_count == 2
    for call in im.send_proactive.call_args_list:
        message = call.args[1]
        assert "本轮回复" in message and "PRIVATE" not in message
        assert "设置 → 系统权限 → 会话工作区" not in message
    assert store.get_occurrence(occurrence.id).outcome is ScheduledOccurrenceOutcome.COMPLETED


@pytest.mark.parametrize("outcome", ["failed", "interrupted", "rejected"])
def test_empty_failure_has_safe_status_without_model_or_business_rerun(
    tmp_path: Path, outcome: str
) -> None:
    store, _, _, occurrence, _, im, worker = setup(tmp_path, outcome=outcome, empty=True)
    worker.deliver_pending()
    assert im.send_proactive.call_count == 2
    assert "请在原会话查看执行记录" in im.send_proactive.call_args.args[1]
    if outcome == "rejected":
        assert "请求未能开始执行" in im.send_proactive.call_args.args[1]
    assert store.get_occurrence(occurrence.id).outcome.value == outcome


@pytest.mark.parametrize("outcome", ["cancelled", "skipped", "expired"])
def test_non_notified_outcomes_are_recorded_without_send(tmp_path: Path, outcome: str) -> None:
    store, _, _, occurrence, _, im, worker = setup(tmp_path, outcome=outcome)
    worker.deliver_pending()
    im.send_proactive.assert_not_called()
    assert store.notifications.summary(occurrence.id)["reason"] == "outcome_not_notified"


def test_disabled_and_no_bindings_do_not_send(tmp_path: Path) -> None:
    store, _, _, occurrence, _, im, worker = setup(tmp_path, enabled=False)
    worker.deliver_pending()
    assert store.notifications.summary(occurrence.id)["state"] == "disabled"
    im.presence_snapshots.assert_not_called()
    other = tmp_path / "other"
    other.mkdir()
    store, _, _, occurrence, _, im, worker = setup(other)
    im.presence_snapshots.return_value = []
    worker.deliver_pending()
    assert store.notifications.summary(occurrence.id)["reason"] == "no_binding"
    im.send_proactive.assert_not_called()


def test_restart_resumes_pending_but_never_unknown_or_failed_targets(tmp_path: Path) -> None:
    store, _, _, occurrence, sessions, im, worker = setup(tmp_path)
    store.notifications.prepare(occurrence.id, "frozen result", {A: "user-a", B: "user-b"})
    assert store.notifications.claim(occurrence.id, A)
    restarted = ScheduledTaskStore(store.path)
    worker = ScheduledIMNotifications(restarted, sessions, im)
    im.send_proactive.return_value = OutboundSendResult("failed", error_kind="platform_rejected")
    worker.deliver_pending()
    worker.deliver_pending()
    im.send_proactive.assert_called_once_with(
        B,
        "frozen result",
        text_format="markdown",
        expected_binding_id="user-b",
        expected_created_at=NOW,
    )
    deliveries = restarted.notifications.summary(occurrence.id)["deliveries"]
    assert [(item["state"], item["attempt_count"]) for item in deliveries] == [
        ("unknown", 1),
        ("failed", 1),
    ]


def test_concurrent_claims_send_once_per_destination(tmp_path: Path) -> None:
    store, _, _, occurrence, sessions, im, worker = setup(tmp_path)
    other = ScheduledIMNotifications(ScheduledTaskStore(store.path), sessions, im)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda current: current.deliver_pending(), [worker, other]))
    assert im.send_proactive.call_count == 2
    assert all(
        item["attempt_count"] == 1
        for item in store.notifications.summary(occurrence.id)["deliveries"]
    )


def test_send_timeout_and_changed_binding_have_independent_results(tmp_path: Path) -> None:
    store, _, _, occurrence, _, im, worker = setup(tmp_path)
    im.send_proactive.side_effect = [
        OutboundSendResult("unknown", error_kind="send_timeout"),
        OutboundSendResult("failed", error_kind="binding_changed"),
    ]
    worker.deliver_pending()
    worker.deliver_pending()
    assert [d["state"] for d in store.notifications.summary(occurrence.id)["deliveries"]] == [
        "unknown",
        "skipped",
    ]
    assert store.get_occurrence(occurrence.id).outcome is ScheduledOccurrenceOutcome.COMPLETED


def test_receipt_write_failure_does_not_repeat_external_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _, _, occurrence, sessions, im, worker = setup(tmp_path)
    im.presence_snapshots.return_value = im.presence_snapshots.return_value[:1]
    monkeypatch.setattr(
        store.notifications, "settle", Mock(side_effect=OSError("disk unavailable"))
    )
    worker.deliver_pending()
    assert im.send_proactive.call_count == 1
    restarted = ScheduledTaskStore(store.path)
    ScheduledIMNotifications(restarted, sessions, im).deliver_pending()
    assert im.send_proactive.call_count == 1
    assert restarted.notifications.summary(occurrence.id)["deliveries"][0]["state"] == "unknown"


def test_pre_submit_rejection_cannot_notify_after_session_deletion(tmp_path: Path) -> None:
    store, _, _, occurrence, sessions, im, worker = setup(tmp_path, outcome="rejected")
    sessions.delete("session")
    worker.deliver_pending()
    im.send_proactive.assert_not_called()
    assert store.notifications.summary(occurrence.id)["reason"] == "session_missing"


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("recreated", [False, True])
def test_deleted_execution_cannot_send_pending_result_after_restart(
    tmp_path: Path, prepared: bool, recreated: bool
) -> None:
    store, _, _, occurrence, sessions, im, _ = setup(tmp_path)
    if prepared:
        store.notifications.prepare(occurrence.id, "private original", {A: "user-a", B: "user-b"})
        assert store.notifications.claim(occurrence.id, A)
    sessions.delete("session")
    if recreated:
        sessions.create(
            Session.new(
                "other",
                "default",
                "fake/model",
                session_id="session",
                created_at=NOW + timedelta(seconds=1),
            )
        )
    restarted = ScheduledTaskStore(store.path)
    ScheduledIMNotifications(restarted, sessions, im).deliver_pending()
    im.send_proactive.assert_not_called()
    assert restarted.notifications.pending_ids() == []
    plan = restarted.notifications.summary(occurrence.id)
    reason = "session_changed" if recreated else "session_missing"
    if prepared:
        assert [(d["state"], d["attempt_count"]) for d in plan["deliveries"]] == [
            ("unknown", 1),
            ("skipped", 0),
        ]
        assert plan["deliveries"][1]["error_kind"] == reason
    else:
        assert plan["reason"] == reason
    assert restarted.get_occurrence(occurrence.id).outcome == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["before", "after", "rebind", "reconnect"])
async def test_persisted_targets_follow_binding_only_until_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    store, _, _, occurrence, sessions, _, _ = setup(tmp_path)
    sessions.create(Session.new("other", "default", "fake/model", session_id="other"))

    def new_runtime() -> tuple[IMRuntime, IMStateStore, Mock]:
        state = IMStateStore(
            tmp_path / "im.json",
            session_created_at=lambda sid: session_reader(sessions).identity(sid).created_at,
        )
        im = IMRuntime(Mock(), Mock(), tmp_path / "resume", state_store=state)
        provider = Mock()
        provider.status.return_value = "active"
        provider.send = AsyncMock(return_value=OutboundSendResult("delivered", "receipt"))
        im._event_loop = asyncio.get_running_loop()
        im._providers[("qq", "bot")] = provider
        return im, state, provider

    im, state, original = new_runtime()
    key = IMBindingKey("qq", "bot", "c2c", "user-a")
    state.set_binding(key, "session")
    state.set_binding(IMBindingKey("qq", "bot", "c2c", "user-b"), "session")
    if change == "before":
        state.set_binding(key, "other")
        state.set_binding(key, "session")
    worker = ScheduledIMNotifications(store, sessions, im)
    prepare = store.notifications.prepare

    def stop_after_prepare(*args: Any) -> None:
        prepare(*args)
        worker.stop()

    monkeypatch.setattr(store.notifications, "prepare", stop_after_prepare)
    await asyncio.to_thread(worker.deliver_pending)
    original.send.assert_not_awaited()
    assert store.notifications.summary(occurrence.id)["state"] == "ready"
    if change == "after":
        state.set_binding(key, "other")
        state.set_binding(key, "session")
    elif change == "rebind":
        state.delete_binding(key)
        state.set_binding(key, "session")
    restored, _, provider = new_runtime()
    reopened = ScheduledTaskStore(store.path)
    resumed = ScheduledIMNotifications(reopened, sessions, restored)
    await asyncio.to_thread(resumed.deliver_pending)
    await asyncio.to_thread(resumed.deliver_pending)
    changed = change in ("after", "rebind")
    chats = [call.args[0].chat_id for call in provider.send.await_args_list]
    assert chats == (["user-b"] if changed else ["user-a", "user-b"])
    deliveries = reopened.notifications.summary(occurrence.id)["deliveries"]
    assert [row["state"] for row in deliveries] == [
        "skipped" if changed else "delivered",
        "delivered",
    ]


@pytest.mark.parametrize("plan_column", [True, False])
def test_legacy_pending_target_never_acquires_current_binding(
    tmp_path: Path, plan_column: bool
) -> None:
    store, _, _, occurrence, sessions, im, _ = setup(tmp_path)
    store.notifications.prepare(occurrence.id, "legacy", {A: "user-a", B: "user-b"})
    assert store.notifications.claim(occurrence.id, A)
    with sqlite3.connect(store.path) as conn:
        conn.execute("ALTER TABLE scheduled_notification_deliveries DROP COLUMN binding_id")
        if plan_column:
            conn.execute("ALTER TABLE scheduled_notifications DROP COLUMN session_created_at")
    reopened = ScheduledTaskStore(store.path)
    ScheduledIMNotifications(reopened, sessions, im).deliver_pending()
    im.send_proactive.assert_not_called()
    im.presence_snapshots.assert_not_called()
    summary = reopened.notifications.summary(occurrence.id)
    assert [d["state"] for d in summary["deliveries"]] == ["unknown", "skipped"]
    assert "binding_id" not in summary["deliveries"][0]
    assert "session_created_at" not in summary


@pytest.mark.parametrize("identity", ["bad", "2026-10-27T00:00:00"])
def test_unverifiable_session_identity_cannot_authorize_a_new_send(
    tmp_path: Path, identity: str
) -> None:
    store, _, _, occurrence, _, im, worker = setup(tmp_path)
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE scheduled_notifications SET session_created_at=? WHERE occurrence_id=?",
            (identity, occurrence.id),
        )
    worker.deliver_pending()
    im.send_proactive.assert_not_called()
    im.presence_snapshots.assert_not_called()
    assert store.notifications.summary(occurrence.id)["reason"] == "session_identity_unknown"
    assert store.notifications.pending_ids() == []


@pytest.mark.parametrize("failure", ["before", "after", "persistent"])
def test_settlement_fault_repairs_only_original_receipt_and_continues_other_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    store, _, _, occurrence, sessions, im, worker = setup(tmp_path)
    settle = store.notifications.settle
    affected = 0

    def flaky(oid: str, dest: str, **kwargs: Any) -> None:
        nonlocal affected
        if dest == A:
            affected += 1
            if failure == "persistent" or (failure == "before" and affected == 1):
                raise OSError("write failed")
        settle(oid, dest, **kwargs)
        if dest == A and failure == "after" and affected == 1:
            raise OSError("ack lost")

    monkeypatch.setattr(store.notifications, "settle", flaky)
    worker.deliver_pending()
    assert [call.args[0] for call in im.send_proactive.call_args_list] == [A, B]
    assert affected == 2
    reopened = ScheduledTaskStore(store.path)
    ScheduledIMNotifications(reopened, sessions, im).deliver_pending()
    assert im.send_proactive.call_count == 2
    deliveries = reopened.notifications.summary(occurrence.id)["deliveries"]
    assert [(d["state"], d["attempt_count"]) for d in deliveries] == [
        ("unknown" if failure == "persistent" else "delivered", 1),
        ("delivered", 1),
    ]
    assert reopened.get_occurrence(occurrence.id).outcome == "completed"


def test_final_phase_and_tool_boundaries_exclude_private_and_partial_text() -> None:
    events = [
        event("assistant_message", "run", content="before tool", phase="unknown"),
        event("tool_call_result", "run", text="PRIVATE TOOL OUTPUT"),
        event("assistant_message", "run", content="working", phase="commentary"),
        event("assistant_message", "run", content="result", phase="final_answer"),
        event("assistant_message", "run", content="partial", phase="final_answer", partial=True),
        event("assistant_phase", "run", mode="native", validation="valid"),
    ]
    assert final_run_text(events, "run") == "result"
    events[-1].payload["validation"] = "conflict"
    assert final_run_text(events, "run") == ""
    assert final_run_text([event("assistant_message", "run", content="legacy")], "run") == "legacy"
    assert (
        final_run_text(
            [event("assistant_message", "run", content="working", phase="commentary")], "run"
        )
        == ""
    )


@pytest.mark.parametrize("mode", ["native", "legacy"])
@pytest.mark.parametrize(
    "origin,expected", [("absent", "answer"), ("withdrawn", ""), ("unrecognized", "")]
)
def test_unknown_result_needs_evidence_of_an_unlabelled_reply(
    mode: str, origin: str, expected: str
) -> None:
    message = event(
        "assistant_message", "run", content="answer", phase="unknown", phase_origin=origin
    )
    validation = event("assistant_phase", "run", mode=mode, validation="missing_final")
    progress = event("assistant_message", "run", phase="commentary", content="working")
    boundary = event("tool_call_result", "run", content="not a reply")
    events = [progress, boundary, validation, message]
    assert final_run_text(events, "run") == expected
    assert final_run_text(events, "run", completed=False) == ""
    assert final_run_text([validation, progress, message], "run") == ""
    assert final_run_text([validation, message, message], "run") == ""
    assert final_run_text([*events, boundary], "run") == ""


@pytest.mark.parametrize("mode", ["native", "legacy"])
def test_inconsistent_finals_are_not_results_even_for_historical_runs(mode: str) -> None:
    final = event("assistant_message", "run", content="answer", phase="final_answer")
    correction = event("assistant_message", "run", content="wait", phase="commentary")
    conflict = event("assistant_phase", "run", mode=mode, validation="conflict")
    tool = event("tool_call_request", "run")
    assert final_run_text([conflict, tool, final], "run") == ""
    assert final_run_text([final, correction], "run") == ""
    assert final_run_text([final, correction, final], "run") == ""
    assert final_run_text([correction, final], "run") == "answer"
    assert final_run_text([final], "run", completed=False) == "answer"
    old = event("assistant_message", "run", content="old", phase="unknown")
    validation = event("assistant_phase", "run", mode=mode, validation="missing_final")
    assert final_run_text([validation, old], "run") == ("old" if mode == "legacy" else "")


def test_latest_applied_input_owns_result_even_after_a_conflicted_segment(tmp_path: Path) -> None:
    _, _, _, occurrence, sessions, _, _ = setup(tmp_path, empty=True)
    run = occurrence.run_id
    old = event("assistant_message", run, content="private", phase="final_answer")
    old.meta.update(assistant_segment_id="first", reply_to_user_message_id="old")
    events = [
        event("assistant_phase", run, mode="legacy", validation="conflict"),
        old,
        event("input_applied", run, message_ids=["change", "latest"]),
    ]
    sessions.append_events("session", events)
    with session_reader(sessions).snapshot("session") as read:
        assert final_run_text(read, run) == ""
    phase = event("assistant_phase", run, mode="legacy", validation="valid")
    answer = event("assistant_message", run, content="current", phase="final_answer")
    for item in (phase, answer):
        item.meta.update(assistant_segment_id="second", reply_to_user_message_id="latest")
    sessions.append_events("session", [phase, answer])
    with session_reader(sessions).snapshot("session") as read:
        assert final_run_text(read, run) == "current"
    assert final_run_text([old, answer], run) == "current"
    assert final_run_text([*events, old], run) == ""
    assert final_run_text([*events, phase, old], run) == ""


@pytest.mark.parametrize("mode", ["native", "legacy"])
@pytest.mark.parametrize("answer_position", ["before_image", "after_image", "none"])
def test_scheduled_result_skips_image_receipts_in_either_order(
    tmp_path: Path, mode: str, answer_position: str
) -> None:
    _, _, _, occurrence, sessions, im, worker = setup(tmp_path, empty=True)
    run = occurrence.run_id
    answer = event(
        "assistant_message", run, content="answer", phase="unknown", phase_origin="absent"
    )
    image = event(
        "assistant_message",
        run,
        generated_image={"error_code": None},
        content="PRIVATE file_ref",
        phase="unknown",
    )
    events = [
        event("assistant_message", run, content="PRIVATE progress", phase="unknown"),
        event("tool_call_result", run, content="PRIVATE" * 10000),
        event(
            "assistant_phase",
            run,
            mode=mode,
            validation="valid" if answer_position == "none" else "missing_final",
        ),
        image,
    ]
    if answer_position != "none":
        events.insert(-1 if answer_position == "before_image" else len(events), answer)
    sessions.append_events("session", events)
    with session_reader(sessions).snapshot("session") as read:
        text = final_run_text(read, run)
        assert text == ("" if answer_position == "none" else "answer")
        assert read.cost.body_chars < 5000
    worker.deliver_pending()
    worker.deliver_pending()
    assert im.send_proactive.call_count == 2
    for call in im.send_proactive.call_args_list:
        assert "PRIVATE" not in call.args[1]
        assert call.args[1].endswith(text or "请在原会话查看执行记录。")


@pytest.mark.parametrize("outcome", ["failed", "interrupted"])
def test_unlabelled_text_cannot_replace_failure_status(tmp_path: Path, outcome: str) -> None:
    _, _, _, occurrence, sessions, im, worker = setup(tmp_path, outcome=outcome, empty=True)
    sessions.append_event(
        "session",
        event(
            "assistant_message",
            occurrence.run_id,
            content="PRIVATE incomplete",
            phase="unknown",
            phase_origin="absent",
        ),
    )
    worker.deliver_pending()
    assert im.send_proactive.call_count == 2
    message = im.send_proactive.call_args.args[1]
    assert "PRIVATE" not in message and "请在原会话查看执行记录。" in message


def test_slow_delivery_does_not_block_tracker_and_stop_prevents_next_target(tmp_path: Path) -> None:
    from agent_bridge.scheduled_tasks import ScheduledRunTracker

    store, _, _, _, _, im, worker = setup(tmp_path)
    entered, release = threading.Event(), threading.Event()

    def send(*args: Any, **kwargs: Any) -> OutboundSendResult:
        entered.set()
        assert release.wait(5)
        return OutboundSendResult("delivered")

    im.send_proactive.side_effect = send
    tracker = ScheduledRunTracker(store, notifications=worker)
    tracker.start()
    try:
        assert entered.wait(3)
        assert not worker.stop(timeout=0.01)
        release.set()
        assert tracker.stop(timeout=3)
        assert im.send_proactive.call_count == 1
    finally:
        release.set()
        tracker.stop(timeout=3)
