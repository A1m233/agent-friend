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
    before, prior = tool_projection.project_tool_results(history, runtime)
    newly = ("result-1", "result-2", "result-3")
    expected, replay = tool_projection.project_tool_results(
        history,
        replace(
            runtime, prior_tool_context_edit=PriorToolContextEdit(("result-0", *newly, "result-6"))
        ),
    )
    cost_before, cost_after = _tool_cost(before), _tool_cost(expected)
    assert cost_before > 24_000 and cost_after <= 12_000
    projected, edit = tool_projection.compact_tool_results(
        before, runtime, protect_last_history_turn=True
    )
    assert projected == expected
    assert edit == ToolContextEditRecord(
        cleared_result_uuids=("result-0", *newly, "result-6"),
        newly_cleared_result_uuids=newly,
        tokens_before=cost_before,
        tokens_after=cost_after,
        cleared_tokens=cost_before - cost_after,
        high_water_tokens=24_000,
        low_water_tokens=12_000,
        policy_version=2,
    )
    assert prior.cleared == 2 and prior.truncated == 1
    assert replay.cleared == 5 and replay.truncated == 0
    assert not projected[5].images and "result_ref=result-3" in projected[5].content

    result = SummarizingContextManager().build_messages(history, "sys", runtime=runtime)
    # An ordinary request replays the old checkpoint and single-result cap,
    # even when the low-water algorithm could clear more.
    assert result.new_tool_context_edit is None and result.new_compaction is None
    assert [item.to_openai() for item in result.messages] == [
        {"role": "system", "content": "sys"},
        *(item.to_openai() for item in before),
    ]
    assert [message.to_dict() for message in history] == raw


def test_too_small_batch_leaves_no_new_placeholders() -> None:
    history = [_tool(i) for i in range(4)]
    assert _tool_cost(history) > 24_000
    projected, edit = tool_projection.compact_tool_results(
        history, _runtime(), protect_last_history_turn=False
    )
    assert projected == history
    assert edit is None


def test_compaction_cut_cannot_expose_current_or_protected_results_to_clearing() -> None:
    history = [Message(role="user", content="older"), *_tool_batch(0, 0)]
    history.append(Message(role="user", content="current"))
    cut = len(history)
    for index in range(1, 10):
        history.extend(_tool_batch(index, index))
    # A cut inside a task leaves the user message on the other side. The
    # current turn must still be protected beyond the last three batches.
    tail, edit = tool_projection.compact_tool_results(
        history, _runtime(), start=cut, protect_last_history_turn=True
    )
    assert tail == history[cut:] and edit is None

    history[cut + 1] = _tool(1, retention="pinned")
    history[cut + 3] = replace(_tool(2), meta={"tool_name": "unknown", "tool_call_id": "call-2"})
    tail, edit = tool_projection.compact_tool_results(
        history, _runtime(), start=cut, protect_last_history_turn=False
    )
    assert edit and edit.newly_cleared_result_uuids == tuple(f"result-{i}" for i in range(3, 7))
    assert tail[:4] == history[cut : cut + 4]
    assert tail[-6:] == history[-6:]


def test_duplicate_occurrences_share_an_edit_but_count_both_costs() -> None:
    first = _tool(0, size=12_000)
    history = [first, first, _tool(1), _tool(2), _tool(3)]
    projected, edit = tool_projection.compact_tool_results(
        history, _runtime(), protect_last_history_turn=False
    )
    assert edit is not None
    assert edit.newly_cleared_result_uuids == ("result-0",)
    assert edit.cleared_result_uuids == ("result-0", "result-0")
    assert projected[0] == projected[1] != first
    assert edit.tokens_after == _tool_cost(projected)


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
    projected, edit = tool_projection.compact_tool_results(
        history, _runtime(), protect_last_history_turn=False
    )
    assert edit and edit.tokens_after == _tool_cost(projected)
    assert placeholders == len(edit.newly_cleared_result_uuids) == count - 3
    assert count <= estimated <= count + placeholders
