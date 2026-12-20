"""Projection boundaries for long tool-image histories."""

from __future__ import annotations

import base64
from dataclasses import replace

import pytest
from agent.attachments import AttachmentRef
from agent.context import ContextInputTooLargeError, FifoContextManager, SummarizingContextManager
from agent.context.image_history import image_cut, inline_bytes
from agent.context.tool_projection import bound_tool_images, project_tool_results
from agent.messages import Message
from llm_providers.multimodal.tool_images import ImageHistoryLimits

from .test_tool_result_context_edit import _runtime, _tool

IMAGE = AttachmentRef("a" * 64, "frame.png", "image", "image/png", 128, "a" * 64)


@pytest.mark.parametrize("length", [1, 2, 3, 4, 5, 10000])
def test_data_uri_measurement_includes_padding(length: int) -> None:
    data = b"data:image/png;base64," + base64.b64encode(bytes(length))
    assert inline_bytes(replace(IMAGE, size_bytes=length)) == len(data)


def test_whole_request_limits_reserve_user_images_and_protect_latest_group() -> None:
    history = [replace(_tool(i), images=(IMAGE,)) for i in range(4)]
    user = Message(role="user", content="inspect", attachments=[IMAGE])
    request = [*history, user]
    positions = list(range(4))
    assert image_cut(history, positions, request, ImageHistoryLimits(max_count=4)) == 2
    assert image_cut(history, positions, request, ImageHistoryLimits(max_count=5)) == 0
    cap = ImageHistoryLimits(max_bytes=4 * inline_bytes(IMAGE))
    assert image_cut(history, positions, request, cap) == 3
    with pytest.raises(ContextInputTooLargeError):
        image_cut(history, positions, request, ImageHistoryLimits(max_count=1))
    assert user.attachments == [IMAGE]


def test_latest_group_can_cross_soft_limit_but_not_route_limit() -> None:
    large = replace(IMAGE, size_bytes=8 * 1024 * 1024)
    latest = replace(_tool(1), images=(large,) * 4)
    history = [replace(_tool(0), images=(IMAGE,)), latest]
    result, count = bound_tool_images(history)
    assert count == 1 and result[-1] == latest
    with pytest.raises(ContextInputTooLargeError):
        image_cut(history, [0, 1], history, ImageHistoryLimits(max_bytes=32 * 1024 * 1024))


@pytest.mark.parametrize("strategy", [FifoContextManager, SummarizingContextManager])
def test_release_older_images_before_whole_turn_compaction(
    strategy: type[FifoContextManager] | type[SummarizingContextManager],
) -> None:
    history = [Message(role="user", content="start")]
    history.extend(replace(_tool(i, size=20), images=(IMAGE,)) for i in range(6))
    runtime = _runtime()

    def total(items: list[Message]) -> int:
        assert items[0].content == "system" and items[-1].content == "continue"
        return 35_000 + sum(len(m.images) * 10_000 for m in items)

    runtime.request_estimator = total
    result = strategy().build_messages(history, "system", "continue", runtime=runtime)
    assert not result.dropped_count and result.new_compaction is None
    assert result.notes["tool_image_groups_omitted"] == 3
    assert total(result.messages) == 65_000
    assert all("result_ref=" in m.content for m in result.messages[2:5])
    assert result.messages[-2].images == (IMAGE,)
    assert all(m.images for m in history[1:])
    # Published placeholders remain stable when the next request has spare room.
    runtime.request_estimator = lambda _: 1
    again = strategy().build_messages(result.messages[1:-1], "system", "continue", runtime=runtime)
    assert again.messages[1:-1] == result.messages[1:-1]


def test_small_images_do_not_trigger_text_only_cleanup_on_measured_routes() -> None:
    history = [replace(_tool(i, size=20), images=(IMAGE,)) for i in range(50)]
    runtime = _runtime()
    runtime.request_estimator = lambda _: 60_000
    projected, stats = project_tool_results(history, runtime, protect_last_history_turn=False)
    assert projected == history and not stats.new_edit
