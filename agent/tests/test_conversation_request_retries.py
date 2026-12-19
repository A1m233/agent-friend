"""Logical recovery must keep the exact accepted turn and discard rejected candidates."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from agent.approvals.models import SessionApprovalModeState
from agent.attachments import AttachmentRef
from agent.context.errors import ContextCompactionUnavailableError
from agent.image_reading import ImageReadingService
from agent.message_references import QuotedTextLocator, QuotedTextReference, QuotedTextSource
from agent.sessions.mutations import append_to_session
from agent.time_provider import CallableTimeProvider
from agent.tools.protocol import ToolResult
from llm_providers.connections.directory import custom_tool_image_capabilities
from llm_providers.errors import LLMImageInputUnsupportedError
from llm_providers.multimodal.tool_images import ToolImageSupport

from agent import AttachmentStore, Event
from llm_providers import (
    LLMContextWindowError,
    LLMEmptyResponseError,
    LLMStreamEvent,
    ModelRequest,
    MultimodalInputAdapter,
    ProviderSpec,
)
from memory import Memory, MemoryContext

from .test_conversation_execution_contract import _NOW, _action, _BoundModel, _conversation, _reply
from .test_generated_images import png
from .test_tool_calling_integration import SpySocialAuthRequestTool


class _Recall:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def retrieve(self, query: str, **kwargs: Any) -> MemoryContext:
        self.queries.append(query)
        return MemoryContext(f"recall-{len(self.queries)}", [])

    def observe(self, *args: Any, **kwargs: Any) -> None:
        pass


class _ImageModel(_BoundModel):
    spec = ProviderSpec(
        "openai/fixture",
        "fixture",
        context_window=128_000,
        attachment_capabilities=replace(
            custom_tool_image_capabilities(), multimodal_tool_results=True
        ),
    )

    def __init__(self, *outputs: list[LLMStreamEvent] | Exception) -> None:
        super().__init__(*outputs)
        self.tool_image_support = ToolImageSupport()


@pytest.mark.parametrize(
    "case", ["overflow", "image", "empty_then_overflow", "overflow_then_image"]
)
def test_retry_preserves_one_frozen_turn(tmp_path: Path, case: str) -> None:
    outcomes: dict[str, list[Exception]] = {
        "overflow": [LLMContextWindowError("capacity")],
        "image": [LLMImageInputUnsupportedError("unsupported")],
        "empty_then_overflow": [LLMEmptyResponseError("empty"), LLMContextWindowError("capacity")],
        "overflow_then_image": [
            LLMContextWindowError("capacity"),
            LLMImageInputUnsupportedError("unsupported"),
        ],
    }
    model = _ImageModel(_reply("quoted"), *outcomes[case], _reply("reply"))
    conv = _conversation(tmp_path, model, model, SpySocialAuthRequestTool())
    list(conv.stream("original", user_event_id="source", run_id="previous"))
    recall = _Recall()
    conv._memory = cast(Memory, recall)
    conv._time_provider = CallableTimeProvider(lambda: _NOW + timedelta(days=len(model.requests)))
    document = AttachmentRef(
        asset_id="a" * 64,
        display_name="report.pdf",
        kind="document",
        media_type="application/pdf",
        size_bytes=10,
        sha256="a" * 64,
    )
    quote = QuotedTextReference(
        reference_id="reference",
        quoted_text="original",
        source_role="unknown",
        availability="available",
        source=QuotedTextSource(kind="session_message", message_event_uuid="source"),
        locator=QuotedTextLocator(kind="whole_message"),
    )
    list(
        conv.stream(
            "goal",
            user_event_id="target",
            run_id="turn",
            turn_context="current-only",
            references=[quote],
            attachments=[document],
        )
    )
    attempts = model.requests[1:]
    assert len(attempts) == len(outcomes[case]) + 1
    assert len(recall.queries) == 1
    for attempt, request in enumerate(attempts):
        assert request.control.retry_attempt_offset == attempt
        assert request.settings == attempts[0].settings
        assert request.tools == attempts[0].tools
        assert request.messages[: len(attempts[0].messages)] == attempts[0].messages
        suffix = request.messages[len(attempts[0].messages) :]
        if attempt and case == "empty_then_overflow":
            assert len(suffix) == 1
            assert 'kind="response_recovery"' in suffix[0]["content"]
        else:
            assert not suffix
    final = attempts[-1].messages
    for text in ("current-only", "recall-1", "report.pdf", "goal"):
        assert sum(text in str(row["content"]) for row in final if row.get("content")) == 1
    history = conv._session_model_history.snapshot()
    assert sum(message.content == "current-only" for message in history) == 1
    assert sum(message.content == "reply" for message in history) == 1
    assert [item for message in history for item in message.attachments] == [document]


@pytest.mark.parametrize("enabled", [False, True])
def test_retry_preserves_system_trigger(tmp_path: Path, enabled: bool) -> None:
    model = _BoundModel(LLMContextWindowError("capacity"), _reply("reply"))
    conv = _conversation(tmp_path, model, model, SpySocialAuthRequestTool())
    list(
        conv.dispatch_system_turn(
            source_kind="todo_reminder",
            system_prompt_addendum="trigger-payload",
            tool_mode="normal" if enabled else "disabled",
            presentation="conversation",
            run_id="trigger",
        )
    )
    first, retry = model.requests
    assert first.messages == retry.messages
    assert retry.messages[-1] == {"role": "user", "content": "trigger-payload"}
    assert bool(first.tools) == bool(retry.tools) == enabled


def test_direct_system_retry_adopts_missing_reminder_once(tmp_path: Path) -> None:
    model = _BoundModel(LLMContextWindowError("capacity"), _reply("reply"))
    conv = _conversation(tmp_path, model, model, SpySocialAuthRequestTool())
    append_to_session(
        conv._store,
        conv.session,
        Event(
            type="todo_reminder",
            uuid="reminder",
            ts=_NOW,
            payload={"title": "leave", "recurrence": "once"},
        ),
    )
    state = conv.session.business_llm_messages[-1]
    list(
        conv.dispatch_system_turn(
            source_kind="todo_reminder",
            system_prompt_addendum="Todo: leave",
            presentation="conversation",
            tool_mode="disabled",
            run_id="trigger",
        )
    )
    first, retry = model.requests
    assert first.messages == retry.messages
    assert retry.messages.count(state.to_openai()) == 1
    assert retry.messages[-1] == {"role": "user", "content": "Todo: leave"}
    assert conv._session_model_history.reconcile(conv.session).relation == "unchanged"


def test_retry_keeps_tool_groups_and_no_tool_finalization(tmp_path: Path) -> None:
    model = _BoundModel(
        _action("one"),
        LLMContextWindowError("capacity"),
        _action("two"),
        LLMContextWindowError("capacity"),
        _reply("reply"),
    )
    tool = SpySocialAuthRequestTool()
    conv = _conversation(tmp_path, model, model, tool)
    list(conv.stream("target", user_event_id="input", run_id="run"))
    _, continuation, resumed, final, last = model.requests
    assert resumed.messages == continuation.messages
    assert resumed.tools == continuation.tools and resumed.tools
    assert final.messages == last.messages
    assert final.tools is last.tools is None
    assert 'kind="tool_finalization"' in last.messages[-1]["content"]
    assert [m["tool_call_id"] for m in last.messages if m["role"] == "tool"] == ["one", "two"]
    assert len(tool.seen_args) == 2


def test_rejected_tool_image_keeps_original_and_reprojects_once(tmp_path: Path) -> None:
    assets = AttachmentStore(tmp_path / "assets")
    image = ImageReadingService(assets).snapshot(png(), display_name="sample.png").image

    class ImageFixture(SpySocialAuthRequestTool):
        def invoke(self, args: dict[str, Any]) -> ToolResult:
            self.seen_args.append(args)
            return ToolResult("sample image", images=(image,))

    model = _ImageModel(
        _action("once"), LLMImageInputUnsupportedError("unsupported"), _reply("no image")
    )
    tool = ImageFixture()
    conv = _conversation(tmp_path, model, model, tool)
    adapter = MultimodalInputAdapter(open_asset=assets.open)
    conv._message_renderer = adapter.render_message
    conv._message_budget_renderer = adapter.render_budget_message
    list(conv.stream("inspect", user_event_id="input", run_id="run"))
    _, first, retry = model.requests
    assert "data:image/png;base64," in str(first.messages)
    assert "data:image/" not in str(retry.messages)
    assert "未提供" in str(retry.messages)
    assert len(tool.seen_args) == 1
    assert [m["tool_call_id"] for m in retry.messages if m["role"] == "tool"] == ["once"]
    history = conv._session_model_history.snapshot()
    assert [m.images for m in history if m.role == "tool"] == [(image,)]
    assert "未提供" not in next(m.content for m in history if m.role == "tool")


def test_rejected_retries_do_not_publish_host_advice(tmp_path: Path) -> None:
    model = _BoundModel(
        LLMEmptyResponseError("empty"),
        LLMContextWindowError("capacity"),
        LLMContextWindowError("capacity"),
        _reply("reply"),
    )
    conv = _conversation(tmp_path, model, model, SpySocialAuthRequestTool())
    with pytest.raises(LLMContextWindowError):
        list(conv.stream("original goal", user_event_id="input", run_id="failed"))
    assert len(model.requests) == 3
    list(conv.stream("new goal", user_event_id="new", run_id="next"))
    final = model.requests[-1].messages
    assert sum(m.get("content") == "original goal" for m in final) == 1
    assert "response_recovery" not in str(final)


def test_permission_change_invalidates_retry(tmp_path: Path) -> None:
    state = SessionApprovalModeState()

    class RevokedModel(_BoundModel):
        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            nonlocal state
            state = SessionApprovalModeState("auto_review", 1)
            yield from super().stream(request)

    model = RevokedModel(LLMContextWindowError("capacity"), _reply("unexpected"))
    conv = _conversation(tmp_path, model, model, SpySocialAuthRequestTool())
    conv._approval_mode_provider = lambda: state
    with pytest.raises(ContextCompactionUnavailableError) as error:
        list(conv.stream("target", user_event_id="input", run_id="run"))
    assert error.value.reason == "source_changed"
    assert len(model.requests) == 1


def test_recall_cannot_bind_a_newer_adopted_input(tmp_path: Path) -> None:
    model = _BoundModel(_reply("unexpected"))
    conv = _conversation(tmp_path, model, model, SpySocialAuthRequestTool())

    class InterruptedRecall(_Recall):
        def retrieve(self, query: str, **kwargs: Any) -> MemoryContext:
            append_to_session(
                conv._store,
                conv.session,
                Event(
                    type="user_message",
                    uuid="newer",
                    ts=_NOW,
                    payload={"content": "corrected goal"},
                ),
            )
            return super().retrieve(query, **kwargs)

    conv._memory = cast(Memory, InterruptedRecall())
    with pytest.raises(ContextCompactionUnavailableError) as error:
        list(conv.stream("first goal", user_event_id="original", run_id="run"))
    assert error.value.reason == "source_changed"
    assert not model.requests
    assert [m.content for m in conv.session.business_llm_messages if m.role == "user"] == [
        "first goal",
        "corrected goal",
    ]
