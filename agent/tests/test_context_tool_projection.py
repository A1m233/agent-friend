"""Tool projection preserves the request and spends linear work on low-water edits."""

from __future__ import annotations

from dataclasses import replace

import pytest
from agent.attachments import AttachmentRef
from agent.context import (
    PriorToolContextEdit,
    SummarizingContextManager,
    ToolContextEditRecord,
    estimate_tokens,
    tool_projection,
)
from agent.messages import Message

from .test_tool_result_context_edit import _runtime, _tool, _tool_batch


def _tool_cost(messages: list[Message]) -> int:
    return sum(estimate_tokens([item]) for item in messages if item.role == "tool")


def test_edit_matches_full_replay_including_cap_images_and_negative_savings() -> None:
    image = AttachmentRef("a" * 64, "frame.png", "image", "image/png", 128, "a" * 64)
    history = [Message(role="user", content="old"), *_tool_batch(0, 0, 1, 2, 3)]
    history[3] = _tool(1, size=1)  # Replacing this short result increases the cost.
    history[4] = _tool(2, size=32_000)  # The cap applies before the edit.
    history[5] = replace(_tool(3), images=(image, image))
    history.extend(_tool_batch(1, 4, 5, 6, size=1_000))
    history.extend(_tool_batch(2, 7, 8, size=1_000))
    history.extend(_tool_batch(3, 9, size=1_000))
    history.extend(_tool_batch(4, 10, size=1_000))
    history.extend([Message(role="user", content="current"), *_tool_batch(5, 11, size=1_000)])
    raw = [message.to_dict() for message in history]
    runtime = _runtime(prior=PriorToolContextEdit(("inactive", "result-0", "result-6")))
    before, prior = tool_projection.project_tool_results(history, runtime, allow_new_edit=False)
    newly = ("result-1", "result-2", "result-3")
    expected, _ = tool_projection.project_tool_results(
        history,
        runtime,
        allow_new_edit=False,
        additional_cleared_result_uuids=newly,
    )
    cost_before, cost_after = _tool_cost(before), _tool_cost(expected)
    assert cost_before > 24_000 and cost_after <= 12_000
    projected, stats = tool_projection.project_tool_results(history, runtime)
    assert projected == expected
    assert stats.new_edit == ToolContextEditRecord(
        cleared_result_uuids=("result-0", *newly, "result-6"),
        newly_cleared_result_uuids=newly,
        tokens_before=cost_before,
        tokens_after=cost_after,
        cleared_tokens=cost_before - cost_after,
        high_water_tokens=24_000,
        low_water_tokens=12_000,
        policy_version=2,
    )
    assert stats.effective_cleared_result_uuids == stats.new_edit.cleared_result_uuids
    assert stats.cleared_tokens == prior.cleared_tokens + cost_before - cost_after
    assert stats.cleared == 5 and stats.truncated == 1
    assert not projected[5].images and "result_ref=result-3" in projected[5].content

    result = SummarizingContextManager().build_messages(history, "sys", runtime=runtime)
    assert result.new_tool_context_edit == stats.new_edit
    assert [item.to_openai() for item in result.messages] == [
        {"role": "system", "content": "sys"},
        *(item.to_openai() for item in expected),
    ]
    assert [message.to_dict() for message in history] == raw


def test_too_small_batch_leaves_no_new_placeholders() -> None:
    history = [_tool(i) for i in range(4)]
    assert _tool_cost(history) > 24_000
    projected, stats = tool_projection.project_tool_results(history, _runtime())
    assert projected == history
    assert stats == tool_projection.ToolProjectionStats()


def test_duplicate_occurrences_share_an_edit_but_count_both_costs() -> None:
    first = _tool(0, size=12_000)
    history = [first, first, _tool(1), _tool(2), _tool(3)]
    projected, stats = tool_projection.project_tool_results(history, _runtime())
    assert stats.new_edit is not None
    assert stats.new_edit.newly_cleared_result_uuids == ("result-0",)
    assert stats.new_edit.cleared_result_uuids == ("result-0", "result-0")
    assert projected[0] == projected[1] != first
    assert stats.new_edit.tokens_after == _tool_cost(projected)


@pytest.mark.parametrize("count", [32, 128])
def test_low_water_work_scales_with_results(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    history = [message for i in range(count) for message in _tool_batch(i, i)]
    estimated = placeholders = 0
    render = tool_projection._cleared_placeholder

    def count_tokens(messages: list[Message]) -> int:
        nonlocal estimated
        estimated += len(messages)
        return estimate_tokens(messages)

    def count_placeholders(message: Message, original_tokens: int) -> str:
        nonlocal placeholders
        placeholders += 1
        return render(message, original_tokens)

    monkeypatch.setattr(tool_projection, "estimate_tokens", count_tokens)
    monkeypatch.setattr(tool_projection, "_cleared_placeholder", count_placeholders)
    projected, stats = tool_projection.project_tool_results(history, _runtime())
    assert stats.cleared == count - 3
    assert stats.new_edit is not None and stats.new_edit.tokens_after == _tool_cost(projected)
    assert count <= estimated <= count + stats.cleared
    assert placeholders == stats.cleared
