"""Explicit continuation only restores evidence from the surviving branch."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar

import pytest
from agent.errors import AgentError
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.tool_runtime import ToolRunContext
from agent.tool_runtime.evidence import evidence_result_meta, make_public_evidence
from agent.tools.builtin.web_fetch import ExtractedContent, WebFetchTool

from agent import ToolCallResult, ToolRegistry, ToolResult
from llm_providers import LLMStreamEvent, LLMTextDelta, LLMToolCallDelta, LLMTurnDone, ModelRequest

from .test_message_references import _reference
from .test_tool_calling_integration import _make_conversation, _ScriptedLLMClient


@pytest.mark.parametrize("buffered", [False, True])
def test_continue_after_failed_edit_revokes_original_input_and_tool_evidence(
    tmp_path: Path, buffered: bool
) -> None:
    keep = "https://example.org/retained"
    removed = "https://example.org/removed"
    old_result = make_public_evidence("https://example.org/inactive", source="web_search_result")
    contexts: list[ToolRunContext] = []
    opened: list[str] = []

    def capture(text: str) -> ToolRunContext:
        context = ToolRunContext.create(text)
        contexts.append(context)
        return context

    class Search:
        tool_access = "query"
        name: ClassVar[str] = "web_search"
        description: ClassVar[str] = "local search fixture"
        parameters_schema: ClassVar[dict[str, Any]] = {"type": "object"}

        def invoke(self, args: dict[str, Any]) -> ToolResult:
            return ToolResult("found", meta=evidence_result_meta([old_result]))

    class Provider:
        name: ClassVar[str] = "local"

        def extract(self, url: str, *, focus: str | None = None) -> ExtractedContent:
            opened.append(url)
            return ExtractedContent(url, url, "fixture")

    class Model(_ScriptedLLMClient):
        reject_next = False

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            if self.reject_next:
                self.reject_next = False
                raise RuntimeError("edit failed")
            yield from super().stream(request)

    model = Model(
        script=[
            [LLMTextDelta(text="acknowledged"), LLMTurnDone()],
            [
                LLMToolCallDelta(0, "search", "web_search", "{}"),
                LLMTurnDone(stop_reason="tool_use"),
            ],
            [LLMTextDelta(text="old answer"), LLMTurnDone()],
            [
                LLMToolCallDelta(
                    0,
                    "fetch",
                    "web_fetch",
                    json.dumps({"evidence_ref": old_result.evidence_ref}),
                ),
                LLMTurnDone(stop_reason="tool_use"),
            ],
            [LLMTextDelta(text="done"), LLMTurnDone()],
        ]
    )
    conv = _make_conversation(
        tmp_path,
        fake_llm=model,
        registry=ToolRegistry([Search(), WebFetchTool(Provider())]),
        tool_run_context_factory=capture,
    )
    list(conv.stream("an earlier link " + keep, user_event_id="keep", run_id="first"))
    text = "search " + removed
    buffer = None
    if buffered:
        buffer = RunInputBuffer(conv.session.session_id, "old")
        buffer.offer(UserInput("original", text))
    list(conv.stream(text, user_event_id="original", run_id="old", input_buffer=buffer))
    assert contexts[-1].resolve_evidence(old_result.evidence_ref) is not None
    quote = _reference(text=" earlier ", role="user")
    quote = replace(
        quote, source=replace(quote.source, message_event_uuid="keep", text_block_id="keep")
    )
    model.reject_next = True
    with pytest.raises(RuntimeError, match="edit failed"):
        list(conv.edit_resend_latest("edited request", run_id="edit", references=[quote]))
    conv.append_run_error_event(
        run_id="edit", code="interrupted", message="offline", recoverable=True, source="model"
    )
    assert not any(ev.uuid == "original" for ev in conv.session.active_events)
    output = list(conv.continue_after_tool_error(source_run_id="edit", run_id="resume"))
    assert opened == []
    result = next(ev for ev in output if isinstance(ev, ToolCallResult))
    assert result.is_error and result.error_code == "unknown_evidence_ref"
    context = contexts[-1]
    assert context.resolve_evidence(old_result.evidence_ref) is None
    assert context.public_evidence.find_url(removed) is None
    retained = context.public_evidence.find_url(keep)
    assert retained and retained.source_event_uuid == "keep"
    resumed = str(model.received[-2])
    assert "edited request" in resumed and removed not in resumed and "old answer" not in resumed
    assert resumed.count(" earlier ") == 2


def test_continue_rejects_ambiguous_identity_before_sampling(tmp_path: Path) -> None:
    model = _ScriptedLLMClient(script=[[LLMTextDelta(text="answer"), LLMTurnDone()]])
    conv = _make_conversation(tmp_path, fake_llm=model)
    list(conv.stream("question", user_event_id="same", run_id="first"))
    original = conv.session.raw_event_by_id("same")
    assert original is not None
    duplicate = replace(original, meta={"run_id": "second"})
    conv._store.append_event(conv.session.session_id, duplicate)
    conv.session.append(duplicate)
    conv.append_run_error_event(
        run_id="second", code="interrupted", message="offline", recoverable=True, source="model"
    )
    with pytest.raises(AgentError, match="恢复目标"):
        list(conv.continue_after_tool_error(source_run_id="second", run_id="third"))
    assert len(model.received) == 1
