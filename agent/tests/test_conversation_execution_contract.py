"""Exercise successive runs through the public Conversation entry point."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent.approvals.models import SessionApprovalModeState
from agent.attachments import AttachmentRef
from agent.conversation_events import AssistantSegmentStarted, TextDelta, TurnDone
from agent.message_references import QuotedTextLocator, QuotedTextReference, QuotedTextSource
from agent.runtime.cancellation import CancellationToken, CancelReason, RunCancelled
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.system_prompt import DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE
from agent.time_provider import CallableTimeProvider
from agent.tool_runtime.policy import ToolRunPolicy

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    Session,
    ToolRegistry,
)
from llm_providers import (
    LLMContentPolicyError,
    LLMNetworkError,
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
    ModelResponse,
    ModelRuntimeConfig,
)

from .test_tool_calling_integration import SpySocialAuthRequestTool

_NOW = datetime(2026, 12, 18, 6, 10, tzinfo=UTC)
_OVERRIDE = ModelRuntimeConfig("deepseek/deepseek-flash", "high")


class _BoundModel:
    context_window = 128_000

    def __init__(self, *outputs: list[LLMStreamEvent] | Exception) -> None:
        self.outputs = iter(outputs)
        self.requests: list[ModelRequest] = []
        self.bound = False

    @contextmanager
    def bind_execution(self) -> Iterator[_BoundModel]:
        assert not self.bound
        self.bound = True
        try:
            yield self
        finally:
            self.bound = False

    def generate(self, request: ModelRequest) -> ModelResponse:
        raise AssertionError("unexpected non-streaming request")

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        assert self.bound
        self.requests.append(request)
        output = next(self.outputs)
        if isinstance(output, Exception):
            raise output
        yield from output


def _action(key: str) -> list[LLMStreamEvent]:
    return [
        LLMToolCallDelta(
            index=0,
            tool_call_id=key,
            tool_name="request_social_auth",
            args_json_delta='{"platform":"xiaohongshu","missing_capabilities":["note_body"],"reason":"fixture"}',
        ),
        LLMTurnDone(stop_reason="tool_use"),
    ]


def _reply(text: str) -> list[LLMStreamEvent]:
    return [LLMTextDelta(text=text), LLMTurnDone(stop_reason="end_turn")]


def _conversation(
    tmp_path: Path, default: _BoundModel, override: _BoundModel, tool: SpySocialAuthRequestTool
) -> Conversation:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(
        title="contract",
        persona="default",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        model="deepseek/deepseek-chat",
        session_id="room",
        created_at=_NOW,
    )
    store.create(session)
    catalog = PersonaCatalog(external_dir=tmp_path / "personas")
    return Conversation(
        session=session,
        store=store,
        llm_client=default,
        llm_client_factory=lambda _: override,
        prompt_builder=MarkdownPromptBuilder(
            persona_id=BUILTIN_DEFAULT_PERSONA_ID, catalog=catalog
        ),
        catalog=catalog,
        context_manager=NaiveContextManager(),
        tool_registry=ToolRegistry([tool]),
        tool_run_policy=ToolRunPolicy(max_model_continuations=1),
        time_provider=CallableTimeProvider(lambda: _NOW),
        approval_mode_provider=SessionApprovalModeState,
    )


def _latest_permission(request: ModelRequest) -> str:
    return next(
        str(message["content"])
        for message in reversed(request.messages)
        if str(message.get("content")).startswith("<agent_friend_permission_context ")
    )


def test_edit_replaces_target_once_while_retaining_quoted_input_and_attachment(
    tmp_path: Path,
) -> None:
    model = _BoundModel(_reply("first"), _reply("old-reply"), _reply("updated"))
    conv = _conversation(tmp_path, model, _BoundModel(), SpySocialAuthRequestTool())
    list(conv.stream("source text", user_event_id="source-id", run_id="source-run"))
    quote = QuotedTextReference(
        reference_id="reference",
        quoted_text="source text",
        source_role="unknown",
        availability="available",
        source=QuotedTextSource(kind="session_message", message_event_uuid="source-id"),
        locator=QuotedTextLocator(kind="whole_message"),
    )
    document = AttachmentRef(
        asset_id="a" * 64,
        display_name="report.pdf",
        kind="document",
        media_type="application/pdf",
        size_bytes=10,
        sha256="a" * 64,
    )
    list(
        conv.stream(
            "original-question",
            user_event_id="target",
            run_id="old-run",
            attachments=[document],
            references=[quote],
        )
    )
    list(conv.edit_resend_latest("edited-question", expected_user_uuid="target", run_id="edit"))
    for request, wording in zip(
        model.requests[1:], ("original-question", "edited-question"), strict=True
    ):
        users = [str(m["content"]) for m in request.messages if m["role"] == "user"]
        assert users.count("source text") == 1
        assert sum(content.count(wording) for content in users) == 1
        assert sum(content.count("report.pdf") for content in users) == 1
        assert wording in users[-1] and "report.pdf" in users[-1]
        assert users[-1].count("source text") == 1
        assert '"source_role":"user"' in users[-1]
        assert "source-id" not in users[-1]
    assert "original-question" not in str(model.requests[-1].messages)
    assert "old-reply" not in str(model.requests[-1].messages)


def test_steering_in_tool_free_finalization_does_not_reopen_tools_or_affect_next_run(
    tmp_path: Path,
) -> None:
    tool = SpySocialAuthRequestTool()
    first = _BoundModel(_action("one"), _action("two"), _reply("partial"), _reply("revised"))
    second = _BoundModel(_action("three"), _reply("next"))
    conv = _conversation(tmp_path, second, first, tool)
    inputs = RunInputBuffer("room", "run-one")
    inputs.offer(UserInput("msg-one", "begin", surface=DESKTOP_CHAT_SURFACE))
    stream = conv.stream(
        "begin",
        user_event_id="msg-one",
        run_id="run-one",
        surface=DESKTOP_CHAT_SURFACE,
        input_buffer=inputs,
        model_override=_OVERRIDE,
        approval_mode_override=SessionApprovalModeState("auto_review", 7),
    )
    messages = []
    results = []
    for event in stream:
        if isinstance(event, TextDelta) and event.text == "partial":
            inputs.offer(
                UserInput(
                    "msg-two",
                    "revise",
                    surface=IM_QQ_SURFACE,
                    interaction_destination_id="qq|bind|c2c|chat|im:qq:chat",
                )
            )
        if isinstance(event, AssistantSegmentStarted):
            messages.append(event.reply_to_user_message_id)
        if isinstance(event, TurnDone):
            results.append((event.stop_reason, event.total_tool_calls))
    assert messages == ["msg-one", "msg-two"]
    assert results == [("budget_exhausted", 2)]
    assert not first.bound
    assert [bool(req.tools) for req in first.requests] == [True, True, False, False]
    assert [req.control.allow_output_retries for req in first.requests] == [True, True, True, False]
    assert 'approval_mode="auto_review"' in _latest_permission(first.requests[-1])
    assert sum(row.get("content") == "revise" for row in first.requests[-1].messages) == 1

    events = list(
        conv.stream(
            "again", user_event_id="msg-three", run_id="run-two", surface=DESKTOP_CHAT_SURFACE
        )
    )
    assert [(e.stop_reason, e.total_tool_calls) for e in events if isinstance(e, TurnDone)] == [
        ("end_turn", 1)
    ]
    assert len(tool.seen_args) == 3
    assert "__agent_friend_interaction_destination_id" not in tool.seen_args[-1]
    assert 'approval_mode="per_request"' in _latest_permission(second.requests[0])
    assert second.requests[0].tools == first.requests[0].tools
    assert not second.bound
    saved = JsonlSessionStore(tmp_path / "sessions").load("room")
    replies = [ev for ev in saved.active_events if ev.type == "assistant_message"]
    assert [
        (
            ev.payload["content"],
            ev.payload.get("partial", False),
            ev.meta.get("reply_to_user_message_id"),
        )
        for ev in replies
    ] == [("partial", True, "msg-one"), ("revised", False, "msg-two"), ("next", False, None)]


@pytest.mark.parametrize("exit_kind", ["reject", "error", "stop", "close"])
def test_early_exit_releases_override_and_routing_before_next_run(
    tmp_path: Path, exit_kind: str
) -> None:
    tool = SpySocialAuthRequestTool()
    responses: dict[str, Exception | list[LLMStreamEvent]] = {
        "reject": LLMContentPolicyError("blocked"),
        "error": LLMNetworkError("offline"),
        "stop": _reply("draft"),
        "close": _reply("draft"),
    }
    first = _BoundModel(responses[exit_kind])
    second = _BoundModel(_action("fresh"), _reply("next"))
    conv = _conversation(tmp_path, second, first, tool)
    token = CancellationToken()
    stream = conv.stream(
        "old",
        user_event_id="old",
        run_id="old-run",
        surface=IM_QQ_SURFACE,
        interaction_destination_id="qq|bind|c2c|chat|im:qq:chat",
        model_override=_OVERRIDE,
        approval_mode_override=SessionApprovalModeState("auto_review", 7),
        cancel_check=token.raise_if_cancelled,
    )
    error = responses[exit_kind]
    if isinstance(error, Exception):
        with pytest.raises(type(error)):
            list(stream)
    else:
        assert next(e for e in stream if isinstance(e, TextDelta)).text == "draft"
        if exit_kind == "stop":
            token.cancel(CancelReason.EXPLICIT_REQUEST)
            with pytest.raises(RunCancelled):
                list(stream)
        else:
            assert isinstance(stream, Generator)
            stream.close()
    assert not first.bound
    assert not first.requests[0].control.allow_output_retries
    assert 'approval_mode="auto_review"' in _latest_permission(first.requests[0])
    events = list(conv.stream("new", run_id="new-run", user_event_id="new"))
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["next"]
    assert len(second.requests) == 2
    assert 'approval_mode="per_request"' in _latest_permission(second.requests[0])
    assert len(tool.seen_args) == 1
    assert "__agent_friend_interaction_destination_id" not in tool.seen_args[0]
    assert tool.seen_args[0]["__agent_friend_interaction_surface"] == ""
    assert not second.bound
