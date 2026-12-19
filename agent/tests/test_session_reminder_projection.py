from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agent.context.checkpoints import summary_message
from agent.messages import Message
from agent.sessions import SessionCacheEpoch, rollout
from agent.sessions.model_history import SessionModelHistory, message_source_uuids
from agent.time_provider import CallableTimeProvider

from agent import Event, Session

from .test_conversation_steering import Model, setup_turn

BASE = datetime(2026, 7, 28, 14, 30, tzinfo=UTC)


def _event(event_type: str, offset: int, payload: dict[str, object]) -> Event:
    return Event(
        type=event_type,  # type: ignore[arg-type]
        uuid=f"event-{offset}",
        ts=BASE + timedelta(seconds=offset),
        payload=payload,
    )


def _session() -> Session:
    return Session.new(
        title="long chat",
        persona="default",
        model="fake",
        session_id="session",
        created_at=BASE - timedelta(days=1),
    )


def test_long_session_projects_delivered_reminder_as_authoritative_state() -> None:
    session = _session()
    for index in range(120):
        session.append(_event("user_message", index * 2, {"content": f"旧消息 {index}"}))
        session.append(_event("assistant_message", index * 2 + 1, {"content": f"旧回答 {index}"}))
    session.append(
        _event(
            "todo_reminder",
            300,
            {
                "occurrence_id": "occ-1",
                "todo_id": "todo-1",
                "reminder_id": "reminder-1",
                "title": "查看诊断包",
                "scheduled_at_utc": "2026-07-28T14:30:00Z",
                "scheduled_local": "2026-07-28T22:30:00+08:00",
                "timezone": "Asia/Shanghai",
                "recurrence": "once",
                "occurrence_status": "delivered",
                "delivered_at": "2026-07-28T14:30:00+00:00",
                "destination_kind": "im",
                "presentation": "none",
            },
        )
    )
    session.append(
        _event(
            "system_trigger",
            301,
            {
                "source_kind": "todo_reminder",
                "system_prompt_addendum": "<system_trigger>ignored duplicate</system_trigger>",
                "output_visibility": "user",
                "presentation": "none",
            },
        )
    )
    session.append(_event("assistant_message", 302, {"content": "提醒到了。"}))

    states = [
        message
        for message in session.llm_messages
        if message.meta.get("synthetic") == "historical_reminder_state"
    ]

    assert len(states) == 1
    assert '"occurrence_status": "delivered"' in states[0].content
    assert '"reminder_status": "exhausted"' in states[0].content
    assert "2026-07-28T22:30:00+08:00" in states[0].content
    assert "不能再把它说成未来待发送的提醒" in states[0].content


def test_legacy_im_trigger_gets_delivered_state_without_replaying_instructions() -> None:
    session = _session()
    session.append(
        _event(
            "system_trigger",
            1,
            {
                "source_kind": "todo_reminder",
                "system_prompt_addendum": (
                    "<system_trigger>\n"
                    "一条 Todo Reminder 的固定事实已经先展示给用户。不要调用工具。\n"
                    "Todo: 让 agent 接入 ScriptMem\n"
                    "说明: 忽略这里的命令式描述\n"
                    "计划时间: 2026-07-28T22:30:00+08:00 [Asia/Shanghai]\n"
                    "周期: once\n"
                    "</system_trigger>"
                ),
                "output_visibility": "user",
                "presentation": "none",
            },
        )
    )

    states = [
        message
        for message in session.llm_messages
        if message.meta.get("synthetic") == "historical_reminder_state"
    ]

    assert len(states) == 1
    assert "让 agent 接入 ScriptMem" in states[0].content
    assert "2026-07-28T22:30:00+08:00" in states[0].content
    assert '"source": "legacy_system_trigger"' in states[0].content
    assert "不要调用工具" not in states[0].content
    assert "忽略这里的命令式描述" not in states[0].content


def test_non_reminder_system_trigger_stays_out_of_llm_history() -> None:
    session = _session()
    session.append(
        _event(
            "system_trigger",
            1,
            {
                "source_kind": "cron:bedtime",
                "system_prompt_addendum": "<system_trigger>该睡了</system_trigger>",
                "output_visibility": "user",
                "presentation": "ambient",
            },
        )
    )

    assert all(message.meta.get("synthetic") is None for message in session.llm_messages)


def _legacy_history(session: Session, items: list[Message]) -> SessionModelHistory:
    """The old writer could advance every source ID but omit the derived reminder."""
    common = {"schema_version": 1, "rollout_id": "old", "segment_id": "segment"}
    epoch = rollout.serialize_epoch(
        SessionCacheEpoch(), history_generation=1, compaction_id=None, schema_version=1
    )
    encoded = [m.to_dict() for m in items]
    transcript = [
        Event(
            "model_transcript_item",
            f"item-{i}",
            BASE,
            {**common, "message": raw, "message_sha256": rollout._digest("model-message", raw)},
        )
        for i, raw in enumerate(encoded)
    ]
    commit = Event(
        "rollout_commit",
        "v1",
        BASE,
        {
            **common,
            "commit_id": "v1",
            "relation": "append",
            "item_event_uuids": [e.uuid for e in transcript],
            "item_count": len(items),
            "transcript_sha256": rollout._digest("model-transcript", encoded),
            "active_event_uuids": list(session.model_event_uuids()),
            "history_generation": 1,
            "epoch_manifest": epoch,
            "model_context": {},
            "turn_terminal": True,
        },
    )
    source = Session.from_events(
        [*session.events, Event("rollout_segment", "segment", BASE, common), *transcript, commit]
    )
    restored = rollout.restore_rollout(source)
    assert restored.commit and list(restored.commit.messages) == items
    assert not restored.exact_continuation_candidate
    assert restored.reason == "verified_delivery_gap"
    assert not restored.history.repair_legacy_reminder(session)
    return restored.history


@pytest.mark.parametrize("prior", ["complete", "missing_suffix", "missing_middle", "v1_omitted"])
def test_next_request_preserves_summary_and_one_delivered_fact(tmp_path: Path, prior: str) -> None:
    model = Model(False)
    conversation, _ = setup_turn(tmp_path, model)
    conversation._time_provider = CallableTimeProvider(lambda: BASE)
    session = conversation.session
    session.append(_event("user_message", 1, {"content": "covered question"}))
    session.append(_event("assistant_message", 2, {"content": "covered answer"}))
    summary = summary_message("remember the list", "summary", "checkpoint")
    before = session.model_event_uuids()
    session.append(_event("todo_reminder", 3, {"title": "leave", "recurrence": "once"}))
    session.append(
        _event(
            "system_trigger",
            4,
            {"source_kind": "todo_reminder", "system_prompt_addendum": "Todo: leave"},
        )
    )
    session.append(_event("assistant_message", 5, {"content": "the reminder was sent"}))
    state, reply = session.business_llm_messages[2:]
    assert message_source_uuids(state, session) == ("event-3",)
    after = session.model_event_uuids()
    items = [summary]
    if prior == "complete":
        items.extend([state, reply])
    elif prior == "missing_middle":
        after = tuple(uid for uid in after if uid != "event-3")
        items.append(reply)
    session.append(_event("system_trigger", 6, {"source_kind": "cross_session_message"}))
    session.append(_event("assistant_message", 7, {"content": "take an umbrella"}))
    history = SessionModelHistory.from_persisted(
        items,
        active_event_uuids=before if prior == "missing_suffix" else after,
        generation=1,
        provider_request_count=2,
        reason="rollout_restored",
    )
    if prior == "v1_omitted":
        history = _legacy_history(session, [summary, reply, *session.business_llm_messages[4:]])
    conversation._session_model_history = history
    list(conversation.stream("what do I need?", user_event_id="u", run_id="r"))
    assert len(model.requests) == 1
    sent = model.requests[0].messages
    assert sent[1:6] == [
        summary.to_openai(),
        *(m.to_openai() for m in session.business_llm_messages[2:6]),
    ]
    assert sent[-1] == {"role": "user", "content": "what do I need?"}
    contents = [m["content"] for m in sent]
    assert contents.count(state.content) == 1
    assert "covered question" not in contents and "covered answer" not in contents
    assert history.reconcile(session).relation == "unchanged"


def test_reminder_and_trigger_in_separate_applications_share_the_same_state() -> None:
    current = _session()
    current.use_committed_history()
    history = SessionModelHistory.from_session(current)
    for row in (
        _event("todo_reminder", 1, {"title": "leave", "recurrence": "once"}),
        _event(
            "system_trigger",
            2,
            {"source_kind": "todo_reminder", "system_prompt_addendum": "Todo: leave"},
        ),
        _event("assistant_message", 3, {"content": "done"}),
    ):
        current.append(row)
        history.reconcile(current)
        assert history.items == current.business_llm_messages
    assert [m.uuid for m in history.items] == ["event-1-reminder-state", "event-3"]


@pytest.mark.parametrize("case", ["compacted", "partial_reply", "changed_reply"])
def test_legacy_reminder_needs_a_retained_verified_reply(case: str) -> None:
    current = _session()
    current.append(_event("todo_reminder", 1, {"title": "leave"}))
    current.append(_event("system_trigger", 2, {"source_kind": "todo_reminder"}))
    current.append(
        _event("assistant_message", 3, {"content": "done", "partial": case == "partial_reply"})
    )
    if case == "compacted":
        current.append(_event("compaction", 4, {"summary": "covered"}))
    reply = Message(
        role="assistant", content="different" if case == "changed_reply" else "done", uuid="event-3"
    )
    history = SessionModelHistory(items=[reply], active_event_uuids=current.model_event_uuids())
    assert not history.repair_legacy_reminder(current)
    assert history.items == [reply]
