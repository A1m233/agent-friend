from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent.attachments.models import AttachmentRef
from agent.errors import AgentError
from agent.session_requests.user_input import UserInput
from agent.sessions import Event, JsonlSessionStore, Session, SessionManager
from agent.sessions.continuation import continuation_target
from agent.sessions.errors import SessionCorruptError
from agent.sessions.events import EventType
from agent.sessions.model_history import SessionModelHistory
from agent.sessions.steering import (
    applied_input_event,
    received_input_event,
    received_user_input,
    restore_user_input,
    steered_rewrite_prefix,
)
from agent.skills.models import SkillSelection
from agent.system_prompt.surfaces import IM_QQ_SURFACE


def session_manager(root: Path) -> tuple[JsonlSessionStore, SessionManager]:
    store = JsonlSessionStore(root)
    store.create(Session.new("Steering", "default", "test/model", session_id="one"))
    return store, SessionManager(store)


def received(uid: str, run: str = "run", **payload: object) -> Event:
    return received_input_event(
        uid,
        run,
        {"content": uid, **payload},
        request_fingerprint=f"fingerprint-{uid}",
        source={"platform_message_keys": [f"qq:scope:{uid}"]},
    )


def fact(kind: EventType, uid: str, **payload: object) -> Event:
    return Event(kind, uid, datetime.now(UTC), payload, {"run_id": "run"})


def test_durable_receipts_are_idempotent_across_restart_and_keep_one_copy_of_the_content(
    tmp_path: Path,
) -> None:
    store, manager = session_manager(tmp_path)
    a = manager.append_received_input("one", received("a"))
    b = manager.append_received_input("one", received("b"))
    assert a.meta["input_starts_run"] and not b.meta["input_starts_run"]
    assert b.meta["previous_event_id"] == a.uuid
    reopened = SessionManager(JsonlSessionStore(tmp_path))
    assert reopened.append_received_input("one", received("a", run="retry")) == a
    assert reopened.reader.received_input_by_source("one", "qq:scope:a") == a
    assert reopened.reader.received_input_by_source("one", "other:scope:a") is None
    with pytest.raises(AgentError, match="input_identity_conflict"):
        reopened.append_received_input(
            "one",
            received_input_event(
                "a",
                "run",
                {"content": "different"},
                request_fingerprint="changed",
                source={},
            ),
        )
    mark = applied_input_event("run", 1, ["a", "b"])
    assert reopened.append_applied_inputs("one", mark) == mark
    assert reopened.append_applied_inputs("one", applied_input_event("run", 1, ["a", "b"])) == mark
    with pytest.raises(AgentError, match="input_already_applied"):
        reopened.append_applied_inputs("one", applied_input_event("run", 2, ["b"]))
    with pytest.raises(AgentError, match="input_receipt_missing"):
        reopened.append_applied_inputs("one", applied_input_event("run", 2, ["missing"]))
    events = store.load("one").events
    assert [event.uuid for event in events[1:]] == ["a", "b", mark.uuid]
    assert mark.payload == {"run_id": "run", "generation": 1, "message_ids": ["a", "b"]}


def test_resume_roundtrips_trusted_origin_without_exposing_it_in_chat(tmp_path: Path) -> None:
    store, manager = session_manager(tmp_path)
    attachment = AttachmentRef("file", "notes.txt", "document", "text/plain", 4, "hash")
    msg = UserInput(
        "qq-user",
        "notes",
        attachments=(attachment,),
        skills=(SkillSelection("sample", "1"),),
        source={"platform_message_keys": ["QQ/private:batch:1"]},
        surface=IM_QQ_SURFACE,
        interaction_destination_id="trusted destination",
        turn_context="host-only",
    )
    manager.append_received_input("one", received_user_input(msg, "run"))
    event = manager.reader.received_input_by_source("one", "QQ/private:batch:1")
    assert event is not None and restore_user_input(event) == msg
    corrupt = replace(event, meta={**event.meta, "input_route": {"surface": "elsewhere"}})
    with pytest.raises(SessionCorruptError):
        restore_user_input(corrupt)
    rendered = store.history_window("one", turn_limit=1).active_events[-1]
    assert rendered.type == "user_message" and rendered.payload["attachments"] == [
        attachment.to_dict()
    ]
    assert not {"input_source", "input_route", "request_fingerprint"}.intersection(rendered.meta)


def test_indexed_and_cold_history_show_user_inputs_and_retain_tool_ownership(
    tmp_path: Path,
) -> None:
    store, manager = session_manager(tmp_path)
    manager.append_received_input("one", received("a"))
    manager.append_applied_inputs("one", applied_input_event("run", 0, ["a"]))
    store.append_event("one", fact("tool_call_request", "tool", tool_call_id="call"))
    manager.append_received_input("one", received("b", turn_context="private host routing"))
    store.append_event("one", fact("run_terminal", "end", status="interrupted", run_id="run"))
    for _ in range(2):
        page = store.history_window("one", turn_limit=1)
        assert [event.uuid for event in page.active_events] == ["b", "end"]
        assert page.active_events[0].type == "user_message"
        assert page.active_events[0].payload == {"content": "b"}
        assert "request_fingerprint" not in page.active_events[0].meta
        assert page.recovery is None
        store.discard_business_index("one")
    with (
        manager.reader.snapshot("one") as read,
        pytest.raises(AgentError, match="工具执行结果待确认"),
    ):
        read.continuation()
    assert manager.reader.messages("one").counts["user"] == 2
    assert [event.type for _, event in manager.reader.messages("one").messages] == [
        "user_message"
    ] * 2
    assert [event.type for event in manager.reader.recall_text("one").events] == [
        "user_message"
    ] * 2
    with pytest.raises(AgentError, match="工具执行结果待确认"):
        continuation_target(store.load("one").active_events)
    store.append_event("one", fact("tool_call_result", "result", tool_call_id="call"))
    with manager.reader.snapshot("one") as read:
        assert read.continuation().user_event.uuid == "a"


def test_assistant_sources_use_explicit_input_owner_even_across_other_receipts(
    tmp_path: Path,
) -> None:
    store, manager = session_manager(tmp_path)
    manager.append_received_input("one", received("a"))
    manager.append_received_input("one", received("b"))
    for owner in ("b", "a"):
        store.append_event(
            "one",
            Event(
                "assistant_message",
                f"reply-{owner}",
                datetime.now(UTC),
                {"content": f"answer for {owner}"},
                {
                    "run_id": "run",
                    "assistant_segment_id": f"seg-{owner}",
                    "reply_to_user_message_id": owner,
                },
            ),
        )
    for owner in ("a", "b"):
        assert [e.uuid for e in manager.reader.assistant_turn("one", owner)] == [f"reply-{owner}"]


def test_recovery_reconstructs_only_applied_inputs_in_model_order(tmp_path: Path) -> None:
    store, manager = session_manager(tmp_path)
    manager.append_received_input("one", received("first"))
    manager.append_applied_inputs("one", applied_input_event("run", 0, ["first"]))
    store.append_event(
        "one",
        fact(
            "assistant_message",
            "visible",
            content="I found",
            partial=True,
            interruption_reason="sampling_preempted",
        ),
    )
    before = SessionModelHistory.from_business_session(store.load("one"))
    manager.append_received_input("one", received("second"))
    manager.append_received_input("one", received("third"))
    assert before.reconcile(store.load("one")).relation == "unchanged"
    assert [m.content for m in before.items] == ["first", "I found"]
    manager.append_applied_inputs("one", applied_input_event("run", 1, ["second", "third"]))
    manager.append_received_input("one", received("only displayed"))
    session = store.load("one")
    assert before.reconcile(session).relation == "append"
    assert [m.content for m in session.llm_messages] == ["first", "I found", "second", "third"]
    assert [(m.uuid, m.role, m.content) for m in before.items] == [
        (m.uuid, m.role, m.content) for m in session.llm_messages
    ]
    assert [m.content for m in session.messages][-1] == "only displayed"
    assert all(
        "input_source" not in m.meta and "request_fingerprint" not in m.meta for m in before.items
    )


def test_received_during_tool_wait_enters_model_only_after_tool_result(tmp_path: Path) -> None:
    store, manager = session_manager(tmp_path)
    manager.append_received_input("one", received("first"))
    manager.append_applied_inputs("one", applied_input_event("run", 0, ["first"]))
    store.append_event(
        "one",
        fact(
            "tool_call_request",
            "request",
            tool_name="lookup",
            tool_call_id="call",
            args={},
        ),
    )
    manager.append_received_input("one", received("correction"))
    store.append_event(
        "one",
        fact(
            "tool_call_result",
            "result",
            tool_name="lookup",
            tool_call_id="call",
            text="real result",
        ),
    )
    manager.append_applied_inputs("one", applied_input_event("run", 1, ["correction"]))
    messages = store.load("one").llm_messages
    assert [m.role for m in messages] == ["user", "assistant", "tool", "user"]
    assert messages[-1].uuid == "correction"


def test_only_explicit_successor_can_consume_pending_receipts_on_restart(tmp_path: Path) -> None:
    store, manager = session_manager(tmp_path)
    manager.append_received_input("one", received("already seen"))
    manager.append_applied_inputs("one", applied_input_event("run", 0, ["already seen"]))
    manager.append_received_input("one", received("pending one"))
    manager.append_received_input("one", received("pending two"))
    restored = SessionManager(JsonlSessionStore(tmp_path))
    first = restored.reader.unapplied_inputs("one", "run", limit=1)
    assert [ev.uuid for _, ev in first] == ["pending one"]
    assert [
        ev.uuid for _, ev in restored.reader.unapplied_inputs("one", "run", after=first[-1][0])
    ] == ["pending two"]
    batch = applied_input_event("successor", 0, ["pending one", "pending two"])
    with pytest.raises(AgentError, match="input_run_mismatch"):
        restored.append_applied_inputs("one", batch)
    store.append_event(
        "one",
        Event(
            "run_started",
            "start",
            datetime.now(UTC),
            {"run_id": "successor", "source_run_id": "run"},
            {"run_id": "successor"},
        ),
    )
    restored.append_applied_inputs("one", batch)
    assert not restored.reader.unapplied_inputs("one", "run")
    assert [m.uuid for m in store.load("one").llm_messages] == [
        "already seen",
        "pending one",
        "pending two",
    ]


def test_reopened_pages_distinguish_applied_and_unprocessed_interjections(tmp_path: Path) -> None:
    store, manager = session_manager(tmp_path)
    manager.append_received_input("one", received("a"))
    manager.append_received_input("one", received("b"))
    manager.append_applied_inputs("one", applied_input_event("run", 1, ["a", "b"]))
    manager.append_received_input("one", received("c"))
    store.append_event("one", fact("run_terminal", "end", status="interrupted", run_id="run"))

    def user_statuses(reader: JsonlSessionStore) -> dict[str, str]:
        page = reader.history_window("one", turn_limit=1)
        result: dict[str, str] = {}
        while True:
            result.update(
                (e.uuid, e.meta["input_status"])
                for e in page.active_events
                if e.type == "user_message"
            )
            if not page.history_cursor:
                return result
            page = reader.history_window(
                "one", turn_limit=1, before=page.history_cursor, history_epoch=page.history_epoch
            )

    expected = {"a": "applied", "b": "applied", "c": "received"}
    assert user_statuses(store) == expected
    store.discard_business_index("one")
    fresh = JsonlSessionStore(tmp_path)
    assert user_statuses(fresh) == expected
    assert user_statuses(fresh) == expected


def test_editing_last_of_a_batch_preserves_other_inputs_and_earlier_tool_result(
    tmp_path: Path,
) -> None:
    store, manager = session_manager(tmp_path)
    manager.append_received_input("one", received("initial"))
    manager.append_applied_inputs("one", applied_input_event("run", 0, ["initial"]))
    store.append_event(
        "one", fact("tool_call_request", "t", tool_call_id="call", tool_name="lookup", args={})
    )
    for uid in ("a", "b"):
        manager.append_received_input("one", received(uid))
    store.append_event(
        "one",
        fact("tool_call_result", "tr", tool_call_id="call", tool_name="lookup", text="answer"),
    )
    manager.append_applied_inputs("one", applied_input_event("run", 1, ["a", "b"]))
    store.append_event("one", fact("assistant_message", "reply", content="replace me"))
    active = store.load("one").active_events
    prefix, inactive = steered_rewrite_prefix(
        active, next(i for i, ev in enumerate(active) if ev.uuid == "b"), control_types=frozenset()
    )
    assert [m.uuid for m in Session.from_events(prefix).llm_messages if m.role == "user"] == [
        "initial",
        "a",
    ]
    assert set(inactive) == {"b", "reply"}
    store.append_event("one", fact("turn_rewrite", "edited", inactive_event_uuids=inactive))
    recovered = store.load("one")
    assert [m.role for m in recovered.llm_messages] == ["user", "assistant", "tool", "user"]
    assert recovered.llm_messages[-1].uuid == "a"
    assert any(e.uuid == "tr" for e in recovered.active_events)
    assert recovered.events[-3].payload["message_ids"] == ["a", "b"]


@pytest.mark.parametrize(
    "target", [received("edit me"), fact("user_message", "edit me", content="old")]
)
def test_edit_preserves_independent_deliveries_and_prior_dispatched_work(target: Event) -> None:
    session = Session.new("edit", "default", "test/model")
    preceding = replace(
        fact("tool_call_request", "start", tool_call_id="shared"), meta={"run_id": "previous"}
    )
    previous_result = replace(
        fact("tool_call_result", "previous-result", tool_call_id="shared"),
        meta={"run_id": "previous"},
    )
    unrelated = replace(
        fact("system_trigger", "reminder"),
        meta={"run_id": "reminder-run", "deferred_delivery": True},
    )
    reminder = replace(
        fact("assistant_message", "reminder-answer"),
        meta={"run_id": "reminder-run", "deferred_delivery": True},
    )
    adoption = fact("delivery_applied", "apply", delivery_event_ids=["reminder", "reminder-answer"])
    events = [
        session.events[0],
        preceding,
        target,
        previous_result,
        fact("tool_call_result", "target-result", tool_call_id="shared"),
        unrelated,
        reminder,
        adoption,
        fact("assistant_message", "target-answer"),
    ]
    prefix, inactive = steered_rewrite_prefix(events, 2, control_types=frozenset())
    assert inactive == ["edit me", "target-result", "target-answer"]
    assert [e.uuid for e in prefix] == [
        session.session_id,
        "start",
        "previous-result",
        "reminder",
        "reminder-answer",
        "apply",
    ]
