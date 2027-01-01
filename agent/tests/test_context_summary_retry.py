"""Input refusals, admission and recovery must agree on the effective window."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent.context import ContextCompactionUnavailableError, SummarizingContextManager
from agent.context.checkpoints import resolve_prior_summary, summary_message
from agent.context.protocol import BuildResult, PriorSummary, RuntimeContext
from agent.context.usage_anchor import InputEstimate
from agent.message_references import QuotedTextLocator, QuotedTextReference, QuotedTextSource
from agent.messages import Message
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.sessions import Event
from agent.sessions.rollout import SessionRolloutRecorder, restore_rollout
from agent.system_prompt import DESKTOP_CHAT_SURFACE
from llm_providers.error_normalization import map_provider_error
from llm_providers.errors import LLMIncompleteResponseError
from llm_providers.responses.stream import _ResponseFailure

from llm_providers import (
    LLMContextWindowError,
    LLMError,
    LLMNetworkError,
    LLMStreamEvent,
    LLMTextDelta,
    ModelRequest,
    ModelResponse,
)

from .test_context_summarizing import _FakeLLM, _make_conversation, _seed_turns
from .test_context_task_compaction import SummaryModel, _runtime
from .test_tool_result_context_edit import _tool_batch


def _provider_error(code: str = "context_length_exceeded") -> LLMError:
    return map_provider_error(_ResponseFailure({"type": "error", "code": code}, None))


def _exchange(index: int) -> list[Event]:
    run_id = f"old-{index}"
    stamp = datetime.now(UTC)
    return [
        Event(
            type="user_message",
            uuid=f"u{index}",
            ts=stamp,
            payload={"content": f"question {index}"},
            meta={"run_id": run_id},
        ),
        Event(
            type="assistant_message",
            uuid=f"a{index}",
            ts=stamp,
            payload={"content": f"answer {index}"},
            meta={"run_id": run_id, "reply_to_user_message_id": f"u{index}"},
        ),
        Event(
            type="run_terminal",
            uuid=f"terminal{index}",
            ts=stamp,
            payload={"run_id": run_id, "status": "completed"},
            meta={"run_id": run_id},
        ),
    ]


def _scenario(model: SummaryModel) -> tuple[list[Message], list[Event], RuntimeContext]:
    current = Message(role="user", uuid="goal", content="只核实进度，不要发布。")
    events = [event for i in range(5) for event in _exchange(i)]
    history = [
        Message(
            role="user" if e.type == "user_message" else "assistant",
            content=e.payload["content"],
            uuid=e.uuid,
            meta=e.meta.copy(),
        )
        for e in events
        if e.type != "run_terminal"
    ]
    events.append(
        Event(
            type="user_message",
            uuid="goal",
            ts=datetime.now(UTC),
            payload={"content": current.content},
            meta={"run_id": "new"},
        )
    )
    runtime = _runtime(model, current, mode="compact_then_resume")
    # Require a cut after the penultimate exchange, retaining the last one.
    runtime.request_assessment = lambda items: InputEstimate(
        runtime.budget.effective_window if any(m.uuid == "a3" for m in items) else 100,
        "full_estimate",
        "fixture",
    )
    assert runtime.compaction_control is not None
    runtime.compaction_control.read_active_events = lambda: events
    runtime.compaction_control.validate_source = lambda: True
    return history, events, runtime


def _build(history: list[Message], runtime: RuntimeContext) -> BuildResult:
    return SummarizingContextManager().build_messages(
        history, "system", new_user_input="只核实进度，不要发布。", runtime=runtime
    )


def _tool_scenario(model: SummaryModel) -> tuple[list[Message], RuntimeContext]:
    # 66k of old tool results crosses the full 64k trigger. Cleaning five
    # before the budget check would incorrectly bypass summarization.
    history = [Message(role="user", content="look up results", uuid="search")]
    for index in range(8):
        history.extend(_tool_batch(index, index, size=11_000))
    history.append(Message(role="user", content="newer turn", uuid="recent"))
    runtime = _runtime(model, Message(role="user", uuid="goal", content="只核实进度，不要发布。"))
    runtime.tool_result_recovery_available = True
    return history, runtime


@pytest.mark.parametrize("refused", [False, True])
def test_summary_sees_original_tool_evidence_until_input_is_rejected(refused: bool) -> None:
    model = SummaryModel(context_window=80_000, outcomes=[_provider_error()] if refused else [])
    history, runtime = _tool_scenario(model)
    original = copy.deepcopy(history)

    result = _build(history, runtime)

    assert history == original
    assert result.new_compaction and result.new_compaction.retained_from_uuid == "recent"
    assert result.new_tool_context_edit is None
    assert len(model.requests) == 1 + int(refused)
    first = model.requests[0].messages[1]["content"]
    assert all(m.content in first for m in history if m.role == "tool")
    assert "tool result cleared" not in first
    if refused:
        retry = model.requests[1].messages[1]["content"]
        assert len(retry) < len(first)
        assert retry.count("tool result cleared") == 5
        for index in range(8):
            assert f"result_ref=result-{index}" in retry
            assert (f"result-{index}-xxxx" in retry) == (index >= 5)
        assert result.notes["summary_input"] == "trimmed_prefix"
        assert result.notes["summary_tool_results_cleared"] == 5


@pytest.mark.parametrize(
    ("reason", "attempts"),
    [
        ("summary_context_window_exceeded", 1),
        ("source_changed", 1),
        ("summary_input_too_large", 2),
    ],
)
def test_failed_tool_retry_never_commits_or_skips_unverified_turns(
    reason: str, attempts: int
) -> None:
    errors: list[str | Exception] = [_provider_error(), _provider_error()]
    if reason == "summary_context_window_exceeded":
        errors = [LLMContextWindowError("local estimate")]
    model = SummaryModel(context_window=80_000, outcomes=errors)
    history, runtime = _tool_scenario(model)
    original = copy.deepcopy(history)
    control = runtime.compaction_control
    assert control is not None
    if reason == "source_changed":
        control.validate_source = lambda: len(model.requests) < 1

    with pytest.raises(ContextCompactionUnavailableError) as caught:
        _build(history, runtime)

    assert caught.value.reason == reason
    assert len(model.requests) == control.summary_requests == attempts
    assert not control.summary_text and not control.omitted_turns
    assert history == original


@pytest.mark.parametrize("materialized", [False, True])
@pytest.mark.parametrize("refused", [False, True])
def test_old_summary_survives_fold_and_only_safe_whole_turn_is_skipped(
    materialized: bool,
    refused: bool,
) -> None:
    model = SummaryModel(outcomes=[_provider_error()] if refused else [])
    history, _, runtime = _scenario(model)
    runtime.prior_summary = PriorSummary(
        summary="protect this",
        covered_through_uuid="a0",
        checkpoint_id="prior",
        summary_message_uuid="s",
        checkpoint_version=3,
        materialized=materialized,
        scope="model",
    )
    if materialized:
        history = [summary_message("protect this", "s", "prior"), *history[2:]]
    original = copy.deepcopy(history)
    result = _build(history, runtime)
    assert history == original
    assert len(model.requests) == 1 + int(refused)
    for index, request in enumerate(model.requests):
        text = request.messages[1]["content"]
        assert text.count("protect this") == 1 and "question 0" not in text
        assert ("question 1" in text) == ("answer 1" in text) == (index == 0)
        assert "question 2" in text and "answer 3" in text and "不要发布" in text
        assert "question 4" not in text
        assert request.control.retry_limit == 0
    record = result.new_compaction
    assert record and record.covered_through_uuid == "a3" and record.retained_from_uuid == "u4"
    assert record.omitted_before_count == int(refused)
    if refused:
        assert record.checkpoint_version == 5 and record.coverage
        assert record.coverage.parent_checkpoint_id == "prior"
        assert record.coverage.replaced_uuids == ("s", "u1", "a1", "u2", "a2", "u3", "a3")
        assert record.coverage.omitted_turns == (("u1", "a1"),)
        assert record.coverage.summary_source_uuids == ("s", "u2", "a2", "u3", "a3")
        assert len(str(model.requests[1].messages)) < len(str(model.requests[0].messages))
    else:
        assert record.coverage is None
    # A host-only addition to the retained tail can require another admission
    # attempt. Folding the same raw source must not spend a new summary request.
    history.append(Message(role="system", content="tail addition"))
    repeated = _build(history, runtime)
    assert repeated.new_compaction and repeated.new_compaction.coverage == record.coverage
    assert len(model.requests) == 1 + int(refused)


@pytest.mark.parametrize(
    "issue",
    [
        "missing_terminal",
        "interrupted",
        "partial",
        "different_reply",
        "same_execution",
        "unapplied",
        "continued_task",
        "protected_anchor",
        "pending_tool",
        "host_message",
        "current_goal",
        "quoted",
        "goal_changed",
    ],
)
def test_uncertain_oldest_turn_blocks_skipping_later_exchanges(issue: str) -> None:
    model = SummaryModel(outcomes=[_provider_error()])
    history, events, runtime = _scenario(model)
    if issue == "missing_terminal":
        del events[2]
    elif issue == "interrupted":
        events[2].payload["status"] = "interrupted"
    elif issue == "partial":
        events[1].payload["partial"] = True
    elif issue == "different_reply":
        events[1].meta["reply_to_user_message_id"] = "u1"
    elif issue == "same_execution":
        events[-1].meta["run_id"] = "old-0"
    elif issue == "unapplied":
        events[0] = replace(events[0], type="user_input_received")
        events[0].meta["input_starts_run"] = True
    elif issue == "continued_task":
        events.insert(
            -1,
            Event(
                type="run_started",
                uuid="continued",
                ts=datetime.now(UTC),
                payload={"source_run_id": "old-0"},
                meta={"run_id": "new"},
            ),
        )
    elif issue == "protected_anchor":
        history[-1].meta["source_user_event_uuid"] = "u0"
    elif issue == "pending_tool":
        events.insert(1, replace(events[1], type="tool_execution_checkpoint", uuid="call"))
    elif issue == "host_message":
        history.insert(1, Message(role="system", content="protected"))
    elif issue == "quoted":
        history[-2].references.append(
            QuotedTextReference(
                reference_id="quote",
                quoted_text="answer 0",
                source_role="assistant",
                availability="available",
                source=QuotedTextSource(kind="session_message", message_event_uuid="a0"),
                locator=QuotedTextLocator(kind="whole_message"),
            )
        )
    elif issue == "goal_changed":
        events[-1].payload["content"] = "改为后续核实"
    else:
        assert runtime.compaction_control is not None
        runtime.compaction_control.current_user = history[0]
    with pytest.raises(ContextCompactionUnavailableError) as caught:
        _build(history, runtime)
    assert caught.value.reason == "summary_input_too_large"
    assert len(model.requests) == 1
    assert runtime.compaction_control and not runtime.compaction_control.omitted_turns


@pytest.mark.parametrize(
    "error",
    [
        LLMContextWindowError("local estimate"),
        _provider_error("unknown"),
        _provider_error("rate_limit_exceeded"),
        LLMIncompleteResponseError("missing_terminal"),
    ],
)
def test_unverified_capacity_never_reads_fallback_evidence(error: LLMError) -> None:
    model = SummaryModel(outcomes=[error])
    history, _, runtime = _scenario(model)
    assert runtime.compaction_control
    runtime.compaction_control.read_active_events = lambda: pytest.fail("unexpected trim")
    with pytest.raises(ContextCompactionUnavailableError):
        _build(history, runtime)
    assert len(model.requests) == 1


def test_capacity_error_after_output_is_not_a_rejection_of_summary_input() -> None:
    class InterruptedSummary(SummaryModel):
        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            self.requests.append(request)
            yield LLMTextDelta(text="<summary>partial")
            raise _provider_error()

    model = InterruptedSummary()
    history, _, runtime = _scenario(model)
    with pytest.raises(ContextCompactionUnavailableError) as caught:
        _build(history, runtime)
    assert caught.value.reason == "summary_incomplete"
    assert len(model.requests) == 1


def test_one_budget_for_network_output_and_verified_input_refusals() -> None:
    model = SummaryModel(
        context_window=200_000,
        outcomes=[
            LLMNetworkError("offline"),
            _provider_error(),
            LLMIncompleteResponseError("length"),
            _provider_error(),
        ],
    )
    history, _, runtime = _scenario(model)
    original = copy.deepcopy(history)
    with pytest.raises(ContextCompactionUnavailableError) as caught:
        _build(history, runtime)
    assert caught.value.reason == "summary_attempt_limit"
    assert history == original and runtime.compaction_control
    assert not runtime.compaction_control.omitted_turns
    assert not runtime.compaction_control.summary_text
    assert len(model.requests) == runtime.compaction_control.summary_requests == 4
    first, network, shorter, output = model.requests
    assert first.messages == network.messages != shorter.messages == output.messages
    assert shorter.settings["max_tokens"] < output.settings["max_tokens"]
    assert "question 0" not in str(output.messages) and "question 1" in str(output.messages)
    with pytest.raises(ContextCompactionUnavailableError):
        _build(history, runtime)
    assert len(model.requests) == 4


def test_each_new_provider_refusal_may_skip_only_one_more_turn() -> None:
    model = SummaryModel(outcomes=[_provider_error()] * 3)
    history, _, runtime = _scenario(model)
    result = _build(history, runtime)
    assert result.new_compaction and result.new_compaction.coverage
    assert len(result.new_compaction.coverage.omitted_turns) == 3
    assert len(model.requests) == 4
    for attempt, request in enumerate(model.requests):
        for index in range(4):
            assert (f"question {index}" in str(request.messages)) == (index >= attempt)


@pytest.mark.parametrize("changed_after", [1, 2])
def test_source_change_discards_trimmed_attempt(changed_after: int) -> None:
    model = SummaryModel(outcomes=[_provider_error()])
    history, _, runtime = _scenario(model)
    assert runtime.compaction_control
    runtime.compaction_control.validate_source = lambda: len(model.requests) < changed_after
    with pytest.raises(ContextCompactionUnavailableError) as caught:
        _build(history, runtime)
    assert caught.value.reason == "source_changed"
    assert len(model.requests) == changed_after
    assert not runtime.compaction_control.summary_text


class _RejectSummaryOnce(_FakeLLM):
    def summary_response(self, request: ModelRequest) -> ModelResponse:
        response = super().summary_response(request)
        if self.complete_calls == 1:
            raise _provider_error()
        return response


@pytest.mark.parametrize("reject_main", [False, True])
def test_only_accepted_shortened_summary_survives_restart_with_raw_history(
    tmp_path: Path, reject_main: bool
) -> None:
    class Model(_RejectSummaryOnce):
        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            trace = request.control.trace_context
            if (
                reject_main
                and self.complete_calls == 2
                and trace
                and trace.operation != "context_compaction"
            ):
                raise RuntimeError("rejected main request")
            yield from super().stream(request)

    model = Model(context_window=14_000)
    conv, session, store = _make_conversation(
        tmp_path, fake_llm=model, context_manager=SummarizingContextManager()
    )
    # A real adopted receipt has a separate model identity. Both must survive
    # the round trip, even if the earlier assistant reply has been pruned.
    buf = RunInputBuffer(session.session_id, "r")
    buf.offer(UserInput("first", "two plus two?", surface=DESKTOP_CHAT_SURFACE))
    conv.append_run_started_event(
        run_id="r", started_at=datetime.now(UTC), owner_runtime_instance_id="test"
    )
    list(
        conv.stream(
            "two plus two?",
            run_id="r",
            user_event_id="first",
            surface=DESKTOP_CHAT_SURFACE,
            input_buffer=buf,
        )
    )
    conv.append_run_terminal_event(
        run_id="r", status="completed", reason_code="completed", owner_runtime_instance_id="test"
    )
    old_user = next(
        item.uuid
        for item in conv._session_model_history.items
        if item.meta.get("source_user_event_uuid") == "first"
    )
    _seed_turns(session, store, n=60, size=100)
    conv._rollout_recorder = SessionRolloutRecorder(store=store, session=session)
    goal = "只核实进度，不要发布。"
    if reject_main:
        with pytest.raises(RuntimeError, match="rejected main request"):
            list(conv.stream(goal, run_id="new"))
        loaded = store.load(session.session_id)
        assert len(model.generate_requests) == 2 and loaded.latest_compaction() is None
        history = restore_rollout(loaded).history.snapshot()
        assert old_user in {message.uuid for message in history}
        assert history[-1].content == goal
        return
    list(conv.stream(goal, run_id="new"))
    assert len(model.received) == 2 and len(model.generate_requests) == 2
    assert "two plus two?" in str(model.generate_requests[0].messages)
    assert "two plus two?" not in str(model.generate_requests[1].messages)
    for _ in range(10):
        loaded = store.load(session.session_id)
        assert any(row.uuid == "first" for row in loaded.active_events)
        history = restore_rollout(loaded).history.snapshot()
        assert not any(m.uuid == old_user for m in history)
        prior = resolve_prior_summary(loaded.active_events, history, scope="model")
        assert prior.status == "materialized" and prior.prior_summary is not None
        assert prior.prior_summary.checkpoint_version == 5
        assert prior.prior_summary.business_covered_through_uuid == ""
