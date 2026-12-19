"""Check request-local reads against a fresh application of the active journal."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agent.approvals.reviewer import visible_review_transcript
from agent.context.checkpoints import (
    checkpoint_prefix_digest,
    resolve_prior_summary,
    summary_message,
)
from agent.context.task_anchor import (
    TASK_ANCHOR_VERSION,
    anchor_content_digest,
    task_anchor_message,
    user_source_digest,
)
from agent.context.usage_components import digest
from agent.messages import Message
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.sessions import Event, Session, SessionCorruptError
from agent.sessions.errors import HistoryRecoveryError
from agent.sessions.events import EventType
from agent.sessions.history_sequence import HistorySequence
from agent.sessions.model_history import SessionModelHistory, message_source_uuids
from agent.sessions.steering import events_at_application
from agent.system_prompt import DESKTOP_CHAT_SURFACE
from agent.time_provider import CallableTimeProvider

from .test_conversation_steering import Model, setup_turn

NOW = datetime(2026, 12, 18, tzinfo=UTC)


def _event(kind: EventType, uid: str, **payload: Any) -> Event:
    return Event(kind, uid, NOW, payload, {"run_id": "run"})


def _session() -> Session:
    session = Session.new("test", "test", "fake", session_id="s", created_at=NOW)
    session.use_committed_history()
    return session


def test_history_candidates_are_isolated_and_stale_even_after_an_append() -> None:
    session = _session()
    session.append(_event("user_message", "old", content="old"))
    history = SessionModelHistory.from_session(session)
    messages = history.snapshot()
    messages[0].meta["nested"] = {"value": [1]}
    candidate = history.prepare(messages, stable_system_prompt="")
    messages[0].meta["nested"]["value"].clear()
    assert candidate.items[0].meta["nested"]["value"] == [1]
    assert "nested" not in history.items[0].meta
    staged = copy.copy(history)
    staged.append([Message(role="assistant", content="answer")])
    assert len(history.items) == 1
    staged.note_provider_request()
    history.publish_committed(staged)
    assert history.provider_request_count == 1
    with pytest.raises(HistoryRecoveryError) as exc:
        history.commit(candidate)
    assert exc.value.reason == "stale_history"
    assert [m.content for m in history.items] == ["old", "answer"]


def test_reconciliation_requires_a_verified_branch_and_unique_source() -> None:
    session = _session()
    first = _event("user_message", "u", content="covered raw text")
    session.append(first)
    summary = summary_message("summary", "summary", "cp")
    history = SessionModelHistory(items=[summary], active_event_uuids=session.model_event_uuids())
    session.append(first)
    assert history.reconcile(session).relation == "unchanged"
    before = history.active_event_uuids
    session.append(_event("user_message", "u", content="conflict"))
    with pytest.raises(HistoryRecoveryError) as exc:
        history.reconcile(session)
    assert exc.value.reason == "source_conflict"
    session.append(_event("turn_rewrite", "edit", inactive_event_uuids=["u"]))
    with pytest.raises(HistoryRecoveryError) as exc:
        history.reconcile(session)
    assert exc.value.reason == "unverified_model_prefix"
    assert history.items == [summary]
    assert history.active_event_uuids == before
    replacement = Session.new("another", "test", "fake", session_id="s")
    with pytest.raises(HistoryRecoveryError) as exc:
        history.reconcile(replacement)
    assert exc.value.reason == "session_replaced"


def test_source_projection_uses_applied_order_and_newly_closed_tool_groups() -> None:
    session = _session()
    session.append(_event("user_input_received", "early", content="pending"))
    history = SessionModelHistory.from_session(session)
    indirect = Message(role="user", content="pending", meta={"source_user_event_uuid": "early"})
    assert message_source_uuids(indirect, session) == ()
    session.append(_event("user_message", "first", content="first"))
    session.append(_event("input_applied", "apply", message_ids=["early"]))
    session.append(_event("assistant_message", "a", content="inspect"))
    args = {"tool_call_id": "call", "event_tool_call_id": "stable", "tool_name": "read"}
    session.append(_event("tool_call_request", "q", **args))
    with pytest.raises(HistoryRecoveryError) as exc:
        history.reconcile(session)
    assert exc.value.reason == "unverified_response"
    assert history.items == []
    session.append(_event("tool_call_result", "r", **args, content="ok"))
    assert history.reconcile(session).relation == "append"
    assert [m.uuid for m in history.items] == ["first", "early", "a", "r"]
    assert message_source_uuids(history.items[2], session) == ("a", "q")
    assert message_source_uuids(indirect, session) == ("early",)
    assert message_source_uuids(replace(indirect, content="forged"), session) == ()
    assert history.items == session.llm_messages


@pytest.mark.parametrize("size", [0, 1_000, 100_000])
def test_incremental_reminder_work_ignores_unrelated_business_history(
    size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _session()
    for i in range(size):
        session.append(_event("run_started", f"irrelevant-{i}"))
    history = SessionModelHistory.from_session(session)
    counts = _measure(monkeypatch)
    session.append(_event("todo_reminder", "fact", title="test"))
    session.append(_event("system_trigger", "trigger", source_kind="todo_reminder"))
    session.append(_event("assistant_message", "reply", content="done"))
    history.reconcile(session)
    assert [message_source_uuids(item, session) for item in history.items] == [
        ("fact",),
        ("reply",),
    ]
    assert counts["visits"] <= 6 and counts["copied"] == 0


def test_reused_provider_id_does_not_steal_another_proposals_result() -> None:
    session = _session()
    args = {"tool_call_id": "same", "tool_name": "read"}
    session.append(_event("tool_call_request", "old", **args, event_tool_call_id="one"))
    session.append(_event("tool_call_result", "done", **args, event_tool_call_id="one"))
    session.append(_event("tool_call_request", "new", **args, event_tool_call_id="two"))
    request = Message(
        role="assistant",
        content="",
        meta={
            "provider_run_id": "run",
            "tool_calls": [{"name": "read", "id": "same", "source_event_uuid": "new"}],
        },
    )
    assert message_source_uuids(request, session) == ("new",)
    history = SessionModelHistory(items=[request], active_event_uuids=session.model_event_uuids())
    session.append(_event("tool_call_result", "wrong", **args, event_tool_call_id="one"))
    with pytest.raises(HistoryRecoveryError):
        history.reconcile(session)
    assert history.items == [request]
    session.append(_event("turn_rewrite", "undo", inactive_event_uuids=["wrong"]))
    session.append(_event("tool_call_result", "expected", **args, event_tool_call_id="two"))
    history.reconcile(session)
    assert history.items[1].uuid == "expected"


def test_suffix_group_cannot_substitute_a_different_stable_identity() -> None:
    session = _session()
    history = SessionModelHistory.from_session(session)
    args = {"tool_call_id": "call", "tool_name": "read"}
    session.append(_event("tool_call_request", "q", **args, event_tool_call_id="one"))
    session.append(_event("tool_call_result", "r", **args, event_tool_call_id="two"))
    with pytest.raises(HistoryRecoveryError) as exc:
        history.reconcile(session)
    assert exc.value.reason == "unverified_response"
    assert not history.items and history.active_event_uuids == ("s",)


def test_unaccepted_host_material_and_cancel_before_first_delta_are_not_replayed() -> None:
    session = _session()
    history = SessionModelHistory.from_session(session)
    session.append(_event("user_message", "accepted", content="hello"))
    session.append(_event("skill_context", "prepared", rendered="candidate only"))
    session.append(_event("assistant_message", "cancel", partial=True, content=""))
    history.reconcile(session)
    assert [message.uuid for message in history.items] == ["accepted"]
    assert history.active_event_uuids == session.model_event_uuids()


@pytest.mark.parametrize("size", [10, 1000, 10_000])
@pytest.mark.parametrize("buffered", [False, True])
def test_warm_send_does_not_replay_the_business_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int, buffered: bool
) -> None:
    model = Model(False)
    conv, _ = setup_turn(tmp_path, model)
    for i in range(size):
        conv.session.append(_event("run_started", str(i)))
    conv._session_model_history.reconcile(conv.session)
    list(conv.stream("warm", user_event_id="warm", run_id="warm-r"))
    buffer = None
    if buffered:
        buffer = RunInputBuffer("s", "new-r")
        buffer.offer(UserInput("new", "new", surface=DESKTOP_CHAT_SURFACE))
    counts = _measure(monkeypatch)
    list(conv.stream("new", user_event_id="new", run_id="new-r", input_buffer=buffer))
    assert counts["copied"] == 0 and counts["visits"] <= 40
    assert len(model.requests) == 2
    users = [m["content"] for m in model.requests[-1].messages if m["role"] == "user"]
    assert users.count("new") == users.count("warm") == 1
    assert [m.uuid for m in conv.session.business_llm_messages if m.role == "user"] == [
        "warm",
        "new",
    ]


@pytest.mark.parametrize("size", [10, 1000, 10_000])
def test_tool_user_evidence_uses_the_current_adoptions_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    conv, _ = setup_turn(tmp_path, Model(False))
    session = conv.session
    session.append(_event("user_message", "old", content="prior turn"))
    session.append(_event("user_input_received", "early", content="received earlier"))
    for i in range(size):
        session.append(_event("run_started", str(i)))
    assert session.compaction_source()[0] == ("old",)
    start = len(session.events)
    session.append(_event("user_message", "direct", content="start"))
    session.append(_event("user_input_received", "next", content="new"))
    session.append(_event("input_applied", "checkpoint", message_ids=["next", "early"]))
    session.append(_event("user_input_received", "pending", content="not accepted"))
    inputs = conv.execution().inputs
    counts = _measure(monkeypatch)
    for _ in range(2):
        selected = inputs.current_tool_user_events(start)
        assert [row.uuid for row in selected] == ["direct", "next", "early"]
        assert all(row.type == "user_message" for row in selected)
    # Index, activity and application each see the four new events once.
    # Both requests then read the two matching raw rows by position.
    assert counts["visits"] <= 3 * (len(session.events) - start) + 2 * 2
    assert counts["copied"] == 0


def test_accepted_tail_requires_a_single_confirmed_user_message() -> None:
    session = _session()
    session.append(_event("user_input_received", "m", content="initial"))
    assert session.projected_input_tail("m") is None
    session.append(_event("input_applied", "applied", message_ids=["m"]))
    assert session.projected_input_tail("m") == session.business_llm_messages[-1]
    session.append(_event("assistant_message", "answer", content="done"))
    assert session.projected_input_tail("m") is None
    session.append(_event("run_error", "error", run_id="run", sanitize_failed_model_call=True))
    session.append(_event("user_message", "unsafe", content="reused run"))
    assert session.projected_input_tail("unsafe") is None


def test_failed_input_identity_cannot_bypass_failure_normalization() -> None:
    session = _session()
    session.append(_event("user_message", "same", content="removed"))
    error = _event("run_error", "error", run_id="run", sanitize_failed_model_call=True)
    session.append(error)
    assert session.projected_input_tail("same") is None
    # The caller may reuse its payload after the error has been committed.
    error.payload["run_id"] = "new"
    session.append(
        replace(_event("user_message", "same", content="conflict"), meta={"run_id": "new"})
    )
    assert session.projected_input_tail("same") is None
    assert not any(m.uuid == "same" for m in session.business_llm_messages)
    session.append(
        replace(_event("user_message", "valid", content="allowed"), meta={"run_id": "new"})
    )
    assert session.projected_input_tail("valid") == session.business_llm_messages[-1]


def test_old_malformed_run_identity_uses_full_history_normalization() -> None:
    session = _session()
    session.append(replace(_event("user_message", "m", content="legacy"), meta={"run_id": []}))
    assert session.projected_input_tail("m") is None
    assert session.business_llm_messages[-1].content == "legacy"


def _fresh_source(session: Session) -> tuple[tuple[str, ...], Event | None]:
    rows = events_at_application(Session.from_events(session.events).active_events)
    ids = tuple(
        row.uuid
        for row in rows
        if row.type
        in {
            "user_message",
            "assistant_message",
            "tool_call_request",
            "tool_call_result",
            "provider_reasoning_state",
            "turn_rewrite",
            "system_trigger",
        }
    )
    return ids, next(
        (row for row in reversed(rows) if row.type in {"user_message", "system_trigger"}), None
    )


def test_incremental_source_and_approval_match_replay_after_each_commit() -> None:
    current = _session()
    original = _event("user_message", "old", content="old")
    delivery = replace(
        _event("assistant_message", "share", content="shared"),
        meta={"deferred_delivery": True, "message_source": "external"},
    )
    for event in (
        original,
        _event("run_started", "r"),
        _event("system_trigger", "timer"),
        _event("user_input_received", "a", content="a"),
        _event("tool_call_request", "request", tool_name="work"),
        delivery,
        _event("provider_reasoning_state", "hidden"),
        _event("model_transcript_item", "internal"),
        _event("user_input_received", "b", content="b"),
        _event("tool_call_result", "result", result="ok"),
        _event("input_applied", "apply", message_ids=["b", "a"], delivery_event_ids=["share"]),
        _event("assistant_message", "reply", content="reply"),
        _event("turn_rewrite", "edit", inactive_event_uuids=["share", "b", "reply", "old"]),
        _event("user_message", "old", content="replacement"),
    ):
        current.append(event)
        ordered, boundary = _fresh_source(current)
        assert current.compaction_source() == (ordered, boundary)
        assert current.compaction_anchor() == (digest(ordered), boundary)
        assert visible_review_transcript(current) == visible_review_transcript(
            Session.from_events(current.events).active_events
        )
        assert current.raw_event_by_id("old") == original
    # The invalidated identity stays invalid even if another row reuses it.
    assert current.compaction_source()[0] == ("timer", "request", "hidden", "result", "a")
    assert current.raw_event_by_id("internal") is not None
    assert current.raw_event_by_id("missing") is None


def test_bad_application_never_publishes_stale_review_or_source() -> None:
    current = _session()
    current.append(_event("user_input_received", "a", content="received"))
    current.append(_event("input_applied", "ok", message_ids=["a"]))
    assert current.compaction_source()[0] == ("a",)
    frozen = current.reversed_review_events()
    current.append(_event("assistant_message", "reply", content="done"))
    current.append(_event("input_applied", "bad", message_ids=["missing"]))
    for _ in range(2):
        with pytest.raises(SessionCorruptError):
            visible_review_transcript(current)
        with pytest.raises(SessionCorruptError):
            current.compaction_source()
    assert [e.uuid for e in frozen] == ["a"]
    current.append(_event("turn_rewrite", "edit", inactive_event_uuids=["bad"]))
    assert current.compaction_source()[0] == ("a", "reply")
    assert [item["event_id"] for item in visible_review_transcript(current)] == ["a", "reply"]
    current.events[-3:] = [_event("system_trigger", "swap")]
    assert current.committed_event_generation is None
    assert current.raw_event_by_id("reply") is None
    assert current.compaction_source() == _fresh_source(current)
    assert visible_review_transcript(current) == visible_review_transcript(current.active_events)


def test_frozen_review_keeps_its_order_budget_and_original_arguments() -> None:
    current = _session()
    for i in range(12):
        current.append(_event("assistant_message", str(i), content="字" * 6200))
    args = {"path": ["original"]}
    current.append(_event("tool_call_request", "request", arguments=args))
    current.append(_event("user_input_received", "later", content="allow"))
    frozen = visible_review_transcript(current)
    assert frozen == visible_review_transcript(current.active_events)
    assert frozen[0] == {"omitted": "<guardian_truncated prior_history />"}
    assert len(frozen[1]["content"]["excerpt"]) == 6000
    current.append(_event("input_applied", "apply", message_ids=["later"]))
    args["path"].append("changed")
    assert visible_review_transcript(current)[-1]["event_id"] == "later"
    assert frozen[-1]["event_id"] == "request"
    assert frozen[-1]["content"] == {"arguments": {"path": ["original"]}}


def _with_summary(current: Session, *, version: int = 3) -> list[Message]:
    receipt = _event("user_input_received", "input", content="goal")
    current.append(receipt)
    current.append(_event("input_applied", "apply", message_ids=["input"]))
    user = Message(role="user", content="goal", uuid="input", timestamp=NOW)
    anchor = task_anchor_message(user)
    checkpoint = _event(
        "compaction",
        "cp",
        summary="facts",
        checkpoint_version=version,
        scope="model",
        covered_through_uuid="input",
        summary_source_from_uuid="input",
        summary_message_uuid="summary",
        model_prefix_sha256=checkpoint_prefix_digest(["input"]),
        business_covered_through_uuid="input",
        business_prefix_sha256=checkpoint_prefix_digest(e.uuid for e in current.active_events[:-1]),
        task_anchor_version=TASK_ANCHOR_VERSION,
        task_anchor_uuid=anchor.uuid,
        task_anchor_sha256=anchor_content_digest(anchor),
        source_user_event_uuid="input",
        source_user_sha256=user_source_digest(receipt.payload),
    )
    current.append(checkpoint)
    return [user]


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_model_validation_is_fresh_for_every_view_and_after_rewrite(version: int) -> None:
    current = _session()
    history = _with_summary(current, version=version)
    proof = current.model_summary(history)
    assert proof.status == ("legacy_revalidated" if version == 1 else "valid")
    assert proof.prior_summary is not None
    assert proof.prior_summary.business_covered_through_uuid == "input"
    if version == 4:
        assert proof.prior_summary.task_anchor is not None
        proof.prior_summary.task_anchor.meta["synthetic"] = "changed"
        again = current.model_summary(history).prior_summary
        assert again is not None and again.task_anchor is not None
        assert again.task_anchor.meta["synthetic"] == "task_anchor"
    for view in (history, history * 2, [], [summary_message("changed", "summary", "cp")]):
        actual = current.model_summary(view)
        expected = resolve_prior_summary(current.active_events, view, scope="model")
        if expected.prior_summary and expected.prior_summary.task_anchor:
            # A reconstructed anchor gets the local construction time.
            assert actual.prior_summary and actual.prior_summary.task_anchor
            expected.prior_summary.task_anchor.timestamp = (
                actual.prior_summary.task_anchor.timestamp
            )
        assert actual == expected
    current.append(_event("turn_rewrite", "edit", inactive_event_uuids=["input"]))
    result = current.model_summary(history)
    if version >= 3:
        assert result.invalid_reason == (
            "task_anchor_source_mismatch" if version == 4 else "business_prefix_mismatch"
        )
    else:
        assert result.prior_summary and not result.prior_summary.business_covered_through_uuid
    current.append(_event("turn_rewrite", "undo", inactive_event_uuids=["cp"]))
    assert current.latest_compaction() is None
    assert current.model_summary(history).status == "none"
    current.append(_event("compaction", "replacement"))
    assert current.model_summary(history).invalid_reason == "missing_summary_or_covered_boundary"


def test_tool_checkpoint_sources_follow_active_results_and_order() -> None:
    session = _session()
    for uid in ("a", "b", "c"):
        session.append(_event("tool_call_result", uid))
    targets = ["b", "missing", "a", "a"]
    session.append(_event("tool_context_edit", "cleanup", cleared_result_uuids=targets))
    assert session.active_tool_result_ids(targets) == ("b", "a")
    session.append(_event("turn_rewrite", "edit", inactive_event_uuids=["a", "cleanup"]))
    assert session.latest_tool_context_edit() is None
    assert session.active_tool_result_ids(targets) == ("b",)
    session.events[2] = _event("run_started", "other")
    assert session.active_tool_result_ids(targets) == ()


def _measure(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts = {"visits": 0, "copied": 0}

    def iteration(rows: HistorySequence[Event]) -> Iterator[Event]:
        for row in list.__iter__(rows):
            counts["visits"] += 1
            yield row

    def reverse(rows: HistorySequence[Event]) -> Iterator[Event]:
        for row in list.__reversed__(rows):
            counts["visits"] += 1
            yield row

    def item(rows: HistorySequence[Event], pos: int | slice) -> Event | list[Event]:
        if isinstance(pos, int):
            counts["visits"] += 1
        else:
            counts["copied"] += len(range(*pos.indices(len(rows))))
        return list.__getitem__(rows, pos)

    def copy(rows: HistorySequence[Event]) -> list[Event]:
        counts["copied"] += len(rows)
        return list.copy(rows)

    monkeypatch.setattr(HistorySequence, "__iter__", iteration)
    monkeypatch.setattr(HistorySequence, "__reversed__", reverse)
    monkeypatch.setattr(HistorySequence, "__getitem__", item)
    monkeypatch.setattr(HistorySequence, "copy", copy)
    return counts


@pytest.mark.parametrize("size", [10, 1000, 10_000])
def test_warm_business_proof_and_incremental_access(
    size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = _session()
    for i in range(size):
        current.append(_event("run_started", str(i)))
    history = _with_summary(current, version=4)
    current.append(_event("tool_context_edit", "cleanup"))
    assert current.model_summary(history).status == "valid"
    assert current.raw_event_by_id("missing") is None
    assert current.compaction_source()[0] == ("input",)
    expected = visible_review_transcript(current)
    counts = _measure(monkeypatch)
    for _ in range(3):
        assert current.model_summary(history).status == "valid"
        assert current.latest_compaction() and current.latest_tool_context_edit()
        assert current.active_tool_result_ids(["result"]) == ()
        assert current.compaction_source()[0] == ("input",)
        assert visible_review_transcript(current) == expected
        assert current.raw_event_by_id("missing") is None
    assert counts == {"visits": 0, "copied": 0}
    current.append(_event("tool_call_result", "result", result="now"))
    assert current.model_summary(history).status == "valid"
    assert current.raw_event_by_id("result")
    assert current.compaction_source()[0] == ("input", "result")
    assert current.active_tool_result_ids(["result"]) == ("result",)
    assert visible_review_transcript(current)[-1]["event_id"] == "result"
    assert counts["visits"] <= 3 and counts["copied"] == 0


@pytest.mark.parametrize("size", [10, 1000, 10_000])
@pytest.mark.parametrize("noise", ["run_started", "user_input_received"])
def test_runtime_build_and_review_growth(
    tmp_path: Path, size: int, noise: EventType, monkeypatch: pytest.MonkeyPatch
) -> None:
    conv, _ = setup_turn(tmp_path, Model(False))
    current = conv.session
    for i in range(size):
        current.append(_event(noise, str(i), content="unrelated"))
    if noise == "run_started":
        _with_summary(current)
    else:
        current.append(_event("user_input_received", "input", content="goal"))
        current.append(_event("input_applied", "apply", message_ids=["input"]))
    current.append(_event("tool_context_edit", "cleanup", cleared_result_uuids=["absent"]))
    history = conv._session_model_history
    history.reconcile(current)
    conv._time_provider = CallableTimeProvider(lambda: NOW)
    execution = conv.execution()
    control = execution.context.build_runtime_context().compaction_control
    rendered = execution.context.assemble()
    execution.pending.discard()
    assert control and control.current_user and control.current_user.content == "goal"
    assert control.source_fingerprint == digest(
        {
            "generation": history.generation,
            "messages": [m.uuid for m in history.items],
            "events": digest(_fresh_source(current)[0]),
            "input_scope": execution.usage.usage_scope(None, compatibility_only=True),
        }
    )
    expected = visible_review_transcript(current.active_events)
    assert len(expected) == 1 and expected[0]["event_id"] == "input"
    counts = _measure(monkeypatch)
    material = 0
    original = Session.reversed_review_events

    def observed_review(session: Session) -> Iterator[Event]:
        nonlocal material
        for row in original(session):
            material += 1
            yield row

    monkeypatch.setattr(Session, "reversed_review_events", observed_review)
    for i in range(3):
        if i:
            current.append(_event(noise, f"more-{i}"))
        runtime = execution.context.build_runtime_context()
        assert runtime.compaction_control is control
        assert (runtime.prior_summary is not None) == (noise == "run_started")
        assert runtime.prior_tool_context_edit is not None
        assert runtime.prior_tool_context_edit.cleared_result_uuids == ()
        assert visible_review_transcript(current) == expected
    assert counts["copied"] == 0 and counts["visits"] <= 10
    assert material == 3
    counts["visits"] = 0
    assert execution.context.assemble() == rendered
    execution.pending.discard()
    assert counts["copied"] == 0 and counts["visits"] <= 10
    counts["visits"] = 0
    current.append(_event("user_input_received", "later", content="new"))
    current.append(_event("input_applied", "application", message_ids=["later"]))
    updated = execution.context.build_runtime_context().compaction_control
    assert updated and updated.current_user and updated.current_user.content == "new"
    assert updated.source_fingerprint != control.source_fingerprint
    assert visible_review_transcript(current)[-1]["event_id"] == "later"
    assert counts["copied"] == 0 and counts["visits"] <= 15
    assert material == 5
