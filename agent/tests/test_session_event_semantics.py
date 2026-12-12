"""Exercise the business views of the same persisted conversation."""

from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest
from agent.approvals.reviewer import visible_review_transcript
from agent.memory_feed import project_core_action_input, project_turn
from agent.session_requests.user_input import UserInput
from agent.sessions import Event, JsonlSessionStore, Session, SessionManager
from agent.sessions.diagnostic_export import export_prefix
from agent.sessions.events import ALLOWED_EVENT_TYPES, EventType
from agent.sessions.manager import delivered_message_events
from agent.sessions.recall.snapshot import conversation_event
from agent.sessions.rollout import restore_rollout
from agent.sessions.steering import applied_input_event, received_user_input

from agent import SessionCatalog, SessionSearchService


def fact(kind: EventType, uid: str, run: str, **payload: object) -> Event:
    return Event(kind, uid, datetime.now(UTC), payload, {"run_id": run})


def reply(uid: str, run: str, target: str, *, partial: bool = False) -> Event:
    return Event(
        "assistant_message",
        uid,
        datetime.now(UTC),
        {"content": uid, "partial": partial},
        {"run_id": run, "reply_to_user_message_id": target},
    )


@pytest.fixture
def store(tmp_path: Path) -> JsonlSessionStore:
    return JsonlSessionStore(tmp_path)


@pytest.fixture
def interrupted(store: JsonlSessionStore, tmp_path: Path) -> SessionManager:
    store.create(Session.new("Meeting", "default", "test/model", session_id="s"))
    manager = SessionManager(store)
    store.append_event("s", fact("user_message", "legacy", "old", content="Previous question"))
    manager.append_received_input(
        "s", received_user_input(UserInput("first", "Schedule a meeting"), "r")
    )
    store.append_event("s", fact("run_started", "start", "r", run_id="r"))
    manager.append_applied_inputs("s", applied_input_event("r", 0, ["first"]))
    manager.append_received_input(
        "s", received_user_input(UserInput("correction", "Use Tuesday"), "r")
    )
    manager.append_applied_inputs("s", applied_input_event("r", 1, ["correction"]))
    store.append_event("s", reply("considering", "r", "correction", partial=True))
    manager.append_received_input(
        "s",
        received_user_input(
            UserInput("pending", "After lunch", source={"platform_message_keys": ["qq:pending"]}),
            "r",
        ),
    )
    store.append_event("s", fact("run_terminal", "stopped", "r", run_id="r", status="interrupted"))
    return SessionManager(JsonlSessionStore(tmp_path))


def test_interrupted_turn_preserves_raw_words_and_their_application_boundary(
    interrupted: SessionManager, store: JsonlSessionStore
) -> None:
    reader = interrupted.reader
    words = ["legacy", "first", "correction", "pending"]
    with reader.snapshot("s") as read:
        pending = read.received_input_by_source("qq:pending")
        assert pending is not None and pending.uuid == "pending"
        assert read.latest_editable_input() == pending
        assert read.latest_human_input_at() == pending.ts
        assert read.applied_checkpoint_id("pending") is None
        assert read.applied_checkpoint_id("legacy") is None
    search = SessionSearchService(store, SessionCatalog(store))
    assert [m.anchor_event_uuid for m in search.search("After lunch").message_results] == [
        "pending"
    ]
    assert [e.uuid for e in reader.recall_text("s").events] == words
    assert [e.uuid for _, e in reader.unapplied_inputs("s", "r")] == ["pending"]

    session = store.load("s")
    turn = [event for event in session.active_events if event.meta.get("run_id") == "r"]
    observed = project_turn(turn, session_id="s", persona_id="default")
    assert [(u.text, u.source_ref) for u in observed.utterances] == [
        ("Schedule a meeting", "s#first"),
        ("Use Tuesday", "s#correction"),
        ("After lunch", "s#pending"),
    ]
    action = project_core_action_input(turn, session_id="s", persona_id="default")
    assert [u.source_ref for u in action.utterances] == ["s#first", "s#correction"]
    assert [m.uuid for m in session.llm_messages if m.role == "user"] == words[:-1]
    restored = restore_rollout(session)
    assert restored.commit is None and not restored.exact_continuation_candidate
    assert [
        e["event_id"] for e in visible_review_transcript(turn) if e["event_type"] == "user_message"
    ] == ["first", "correction"]


@pytest.fixture
def continued(interrupted: SessionManager, store: JsonlSessionStore) -> SessionManager:
    store.append_event(
        "s",
        fact("run_started", "resumed", "next", run_id="next", source_run_id="r", root_run_id="r"),
    )
    interrupted.append_applied_inputs("s", applied_input_event("next", 0, ["pending"]))
    return interrupted


def test_qq_reply_sources_follow_the_execution_that_adopted_a_receipt(
    continued: SessionManager,
    store: JsonlSessionStore,
) -> None:
    store.append_event("s", reply("own", "r", "correction"))
    store.append_event("s", reply("draft", "next", "pending", partial=True))
    store.append_event("s", reply("answer", "next", "pending"))
    store.append_event("s", reply("foreign", "unrelated", "pending"))
    assert [e.uuid for e in continued.reader.assistant_turn("s", "correction")] == ["own"]
    assert [e.uuid for e in continued.reader.assistant_turn("s", "pending")] == ["answer"]


def test_core_action_sources_include_receipts_adopted_on_explicit_continue(
    continued: SessionManager,
    store: JsonlSessionStore,
) -> None:
    continued.append_received_input(
        "s", received_user_input(UserInput("not-adopted", "Actually use Friday"), "next")
    )
    events = store.load("s").active_events
    # Conversation supplies the original task suffix when explicitly continuing it.
    start = next(i for i, event in enumerate(events) if event.uuid == "first")
    action = project_core_action_input(events[start:], session_id="s", persona_id="default")
    assert [(u.text, u.source_ref) for u in action.utterances] == [
        ("Schedule a meeting", "s#first"),
        ("Use Tuesday", "s#correction"),
        ("After lunch", "s#pending"),
    ]


@pytest.mark.parametrize(
    ("declared_run", "source", "order"),
    [
        ("second", "unrelated", ("receipt", "start", "apply")),
        ("unrelated", "first", ("receipt", "start", "apply")),
        ("second", "first", ("receipt", "apply", "start")),
        ("second", "first", ("start", "apply", "receipt")),
    ],
    ids=["wrong-source", "mismatched-start", "late-start", "late-receipt"],
)
def test_unproven_cross_run_adoption_is_not_action_evidence(
    declared_run: str, source: str, order: tuple[str, ...]
) -> None:
    events = {
        "receipt": received_user_input(UserInput("input", "Example owner identity"), "first"),
        "start": fact("run_started", "start", "second", run_id=declared_run, source_run_id=source),
        "apply": applied_input_event("second", 0, ["input"]),
    }
    action = project_core_action_input(
        [events[k] for k in order], session_id="s", persona_id="default"
    )
    assert action.is_empty()


def test_independent_deferred_share_preserves_only_adopted_human_action_evidence(
    continued: SessionManager, store: JsonlSessionStore
) -> None:
    continued.append_delivered_message(
        "s",
        delivery_id="share",
        content="External claim",
        source_session_id="inner",
        source_run_id="wake",
        during_execution=True,
    )
    continued.append_received_input(
        "s", received_user_input(UserInput("not-adopted", "Wait for me"), "next")
    )
    events = store.load("s").active_events
    start = next(i for i, e in enumerate(events) if e.uuid == "first")
    action = project_core_action_input(events[start:], session_id="s", persona_id="default")
    assert [u.source_ref for u in action.utterances] == ["s#first", "s#correction", "s#pending"]
    assert all(u.speaker == "user" for u in action.utterances)


def test_unverified_delivery_or_another_system_trigger_keeps_core_action_excluded() -> None:
    user = fact("user_message", "u", "human", content="My account")
    marker, share = [
        replace(e, meta={**e.meta, "deferred_delivery": True})
        for e in delivered_message_events("share", "External claim", "inner", "wake")
    ]
    autonomy = fact("system_trigger", "awake", "inner", source_kind="companionship")
    untrusted: list[list[Event]] = [
        [marker, share, autonomy],
        [marker],
        [replace(marker, meta={**marker.meta, "deferred_delivery": False}), share],
        [replace(marker, payload={"source_kind": "companionship"}), share],
        [marker, replace(share, meta={**share.meta, "message_source": {}})],
        [replace(marker, meta={**marker.meta, "run_id": "other"}), share],
    ]
    for tail in untrusted:
        action = project_core_action_input([user, *tail], session_id="s", persona_id="default")
        assert action.is_empty(), [e.to_jsonl() for e in tail]


def test_edited_receipt_and_independent_delivery_keep_their_audit_and_display_scopes(
    interrupted: SessionManager,
    store: JsonlSessionStore,
) -> None:
    for event in delivered_message_events("share", "Here are the minutes", "inner", "wake"):
        store.append_event("s", event)
    store.append_event(
        "s", fact("turn_rewrite", "edit", "edit-run", inactive_event_uuids=["pending"])
    )
    store.append_event("s", fact("user_message", "edited", "edit-run", content="Before lunch"))
    with interrupted.reader.snapshot("s") as read:
        last = read.latest_editable_input()
        assert last is not None and last.uuid == "edited"
        assert read.event("pending") is None
        visible = [event.uuid for event in read.search_events()]
        assert "pending" not in visible and "delivery-share" in visible
    recalled = [e.uuid for e in interrupted.reader.recall_text("s").events]
    assert recalled == ["legacy", "first", "correction", "delivery-share", "edited"]
    audit = {e["uuid"]: e for e in interrupted.diagnostic_export("s", turn_limit=None)["events"]}
    assert audit["pending"]["payload"]["content"] == "After lunch"
    assert "input_source" not in audit["pending"]["meta"]
    assert audit["edit"]["payload"]["inactive_event_uuids"] == ["pending"]
    assert audit["delivery-share"]["meta"]["message_source"]["kind"] == "agent_initiated"


def test_new_event_kinds_require_a_recall_memory_and_diagnostic_visibility_decision() -> None:
    # Give every kind a text sentinel. An unrelated event carrying text must not
    # silently become a conversation utterance (or expose an internal snapshot).
    dialogue: set[EventType] = {"user_message", "user_input_received", "assistant_message"}
    internal_body: set[EventType] = {
        "model_context",
        "provider_reasoning_state",
        "skill_catalog_state",
        "rollout_segment",
        "model_transcript_item",
        "rollout_request_prepared",
        "rollout_commit",
        "rollout_value",
    }
    other_records: set[EventType] = {
        "session_meta",
        "input_applied",
        "delivery_applied",
        "assistant_phase",
        "image_delivery",
        "persona_change",
        "model_change",
        "model_config_change",
        "channel_change",
        "tool_call_request",
        "tool_call_result",
        "tool_execution_checkpoint",
        "model_output_rejection",
        "compaction",
        "tool_context_edit",
        "system_trigger",
        "memory_observation",
        "turn_rewrite",
        "run_error",
        "run_terminal",
        "run_started",
        "todo_reminder",
        "skill_context",
    }
    kinds = dialogue | internal_body | other_records
    assert kinds == ALLOWED_EVENT_TYPES
    events = [fact("session_meta", "session_meta", "r", content="session_meta")]
    events.extend(fact(k, k, "r", content=k) for k in sorted(kinds - {"session_meta"}))
    lean = [text for e in events if (text := conversation_event(e)) is not None]
    observed = project_turn(events, session_id="s", persona_id="default")
    assert {text.payload["content"] for text in lean} == dialogue
    assert {u.text for u in observed.utterances} == dialogue
    raw = ("\n".join(event.to_jsonl() for event in events) + "\n").encode()
    records = export_prefix(BytesIO(raw), len(raw), None)["events"]
    assert {
        e["type"] for e in records if e["payload"].get("diagnosticSummaryOnly")
    } == internal_body
    assert {e["payload"]["content"] for e in records if "content" in e["payload"]} == (
        dialogue | other_records
    )
