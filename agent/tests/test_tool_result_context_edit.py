"""040：陈旧 tool result 的低水位上下文投影。"""

from __future__ import annotations

import json
from typing import Any, cast

import pytest
from agent.context import (
    FifoContextManager,
    PriorToolContextEdit,
    RuntimeContext,
    SummarizingContextManager,
    make_budget_snapshot,
)
from agent.context.tool_projection import compact_tool_results
from agent.messages import Message
from llm_providers.responses.continuation import prepare_frame
from llm_providers.responses.request import prepare_request
from llm_providers.spec import ProviderSpec, ResponsesRoute


def _runtime(
    *,
    prior: PriorToolContextEdit | None = None,
    recovery_available: bool = True,
) -> RuntimeContext:
    return RuntimeContext(
        budget=make_budget_snapshot(100_000, None),
        llm_client=cast(Any, object()),
        prior_tool_context_edit=prior,
        tool_result_recovery_available=recovery_available,
    )


def _tool(index: int, *, retention: str = "recoverable", size: int = 8_000) -> Message:
    return Message(
        role="tool",
        content=f"result-{index}-" + "x" * size,
        uuid=f"result-{index}",
        meta={
            "tool_name": "web_search",
            "tool_call_id": f"call-{index}",
            "context_retention": retention,
        },
    )


def _tool_batch(batch: int, *result_indices: int, size: int = 8_000) -> list[Message]:
    tool_calls = [
        {"id": f"call-{index}", "name": "web_search", "args": {}} for index in result_indices
    ]
    return [
        Message(
            role="assistant",
            content="",
            uuid=f"assistant-{batch}",
            meta={"tool_calls": tool_calls},
        ),
        *[_tool(index, size=size) for index in result_indices],
    ]


@pytest.mark.parametrize("manager", [SummarizingContextManager(), FifoContextManager()])
def test_crossing_tool_watermark_preserves_incremental_request(
    manager: SummarizingContextManager | FifoContextManager,
) -> None:
    runtime = _runtime()
    runtime.budget = make_budget_snapshot(500_000, None)
    history = [Message(role="user", content="old")]
    for index in range(8):
        history.extend(_tool_batch(index, index, size=6_000 if index < 5 else 16_000))
    history.append(Message(role="user", content="continue"))
    first = manager.build_messages(history, "sys", runtime=runtime)
    assert first.new_compaction is None and first.new_tool_context_edit is None
    assert [m.content for m in first.messages[1:]] == [m.content for m in history]
    history.extend(_tool_batch(8, 8, size=12_000))
    # This is the old policy's counterfactual: five previously sent results
    # would change solely because the new result pushed the total over 64k.
    _, old = compact_tool_results(history, runtime, protect_last_history_turn=True)
    assert old and old.tokens_before > old.high_water_tokens == 64_000
    assert old.newly_cleared_result_uuids == tuple(f"result-{i}" for i in range(5))
    second = manager.build_messages(history, "sys", runtime=runtime)
    assert second.new_tool_context_edit is None and second.new_compaction is None
    assert second.dropped_count == 0

    spec = ProviderSpec(
        model="openai/demo",
        api_key="fixture",
        responses=ResponsesRoute("demo", "http://localhost/v1"),
    )
    before = prepare_request(spec, [m.to_openai() for m in first.messages], None, {})
    after = prepare_request(spec, [m.to_openai() for m in second.messages], None, {})
    frame = prepare_frame(spec, before, None)
    checkpoint = frame.checkpoint(
        {"id": "r", "status": "completed", "output": [after["input"][-2]]}
    )
    resumed = prepare_frame(spec, after, checkpoint)
    assert resumed.witness.relation_to(frame.witness) == "strict_extension"
    assert resumed.incremental
    assert json.loads(resumed.payload)["input"] == [after["input"][-1]]


def test_low_water_clears_oldest_recoverable_results_without_mutating_raw_history() -> None:
    history = [Message(role="user", content="old turn", uuid="user-old")]
    history.extend(_tool(index) for index in range(9))
    raw_contents = [message.content for message in history]

    messages, edit = compact_tool_results(history, _runtime(), protect_last_history_turn=False)
    assert edit is not None
    assert edit.newly_cleared_result_uuids == tuple(f"result-{i}" for i in range(6))
    assert edit.cleared_tokens >= 16_000
    projected = {message.uuid: message for message in messages if message.role == "tool"}
    assert "result_ref=result-0" in projected["result-0"].content
    assert "recover_tool_result" in projected["result-0"].content
    assert projected["result-6"].content.startswith("result-6-")
    assert [message.content for message in history] == raw_contents


def test_low_water_keeps_pinned_and_current_turn_results() -> None:
    old_history: list[Message] = [Message(role="user", content="old", uuid="old-user")]
    old_history.extend(_tool(index) for index in range(5))
    old_history.append(_tool(5, retention="pinned", size=20_000))
    old_history.append(Message(role="user", content="current", uuid="current-user"))
    old_history.extend(_tool(index) for index in range(6, 11))

    messages, edit = compact_tool_results(old_history, _runtime(), protect_last_history_turn=True)

    projected = {message.uuid: message for message in messages if message.role == "tool"}
    assert projected["result-5"].content.startswith("result-5-")
    assert all(
        projected[f"result-{index}"].content.startswith(f"result-{index}-")
        for index in range(6, 11)
    )
    assert edit is not None
    assert set(edit.newly_cleared_result_uuids) <= {f"result-{index}" for index in range(5)}


def test_low_water_keeps_current_turn_plus_three_recent_historical_batches() -> None:
    history: list[Message] = [Message(role="user", content="old", uuid="old-user")]
    for batch, result_indices in enumerate(((0, 1), (2, 3), (4, 5), (6, 7), (8, 9))):
        history.extend(_tool_batch(batch, *result_indices, size=16_000))
    history.append(Message(role="user", content="current", uuid="current-user"))
    history.extend(_tool_batch(5, 10, 11, 12, 13, 14, size=16_000))

    messages, edit = compact_tool_results(history, _runtime(), protect_last_history_turn=True)

    projected = {message.uuid: message for message in messages if message.role == "tool"}
    assert edit is not None
    assert edit.policy_version == 2
    assert set(edit.newly_cleared_result_uuids) == {
        "result-0",
        "result-1",
        "result-2",
        "result-3",
    }
    assert all(
        projected[f"result-{index}"].content.startswith(f"result-{index}-")
        for index in range(4, 15)
    )


def test_prior_edit_reapplies_stable_placeholders_without_new_checkpoint() -> None:
    history = [Message(role="user", content="old", uuid="user-old")]
    history.extend(_tool(index) for index in range(6))
    prior = PriorToolContextEdit(cleared_result_uuids=("result-0", "result-1"))

    result = FifoContextManager().build_messages(
        history=history,
        system_prompt="sys",
        new_user_input="continue",
        runtime=_runtime(prior=prior),
    )

    projected = {message.uuid: message for message in result.messages if message.role == "tool"}
    assert "result_ref=result-0" in projected["result-0"].content
    assert "result_ref=result-1" in projected["result-1"].content
    assert result.new_tool_context_edit is None


def test_new_edit_is_disabled_when_recovery_tool_is_unavailable() -> None:
    history = [Message(role="user", content="old", uuid="user-old")]
    history.extend(_tool(index) for index in range(9))

    messages, edit = compact_tool_results(
        history, _runtime(recovery_available=False), protect_last_history_turn=False
    )

    assert edit is None and messages == history
