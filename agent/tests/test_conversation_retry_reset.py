"""A published retraction must survive interruption and a cold history read."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from agent.conversation_events import AssistantMessageReset, ModelResponseStatus, TextDelta
from agent.runtime.cancellation import CancellationToken, CancelReason, RunCancelled
from agent.system_prompt import DESKTOP_CHAT_SURFACE

from agent import JsonlSessionStore
from llm_providers import LLMRetryScheduled, LLMTextDelta, LLMTurnDone

from .test_conversation_execution_contract import _BoundModel, _conversation
from .test_tool_calling_integration import SpySocialAuthRequestTool


@pytest.mark.parametrize("stop", [False, True])
@pytest.mark.parametrize("at", ["draft", "reset", "retrying", "new"])
def test_interrupt_at_retry_boundary(tmp_path: Path, at: str, stop: bool) -> None:
    model = _BoundModel(
        [
            LLMTextDelta(text="draft"),
            LLMRetryScheduled(attempt=2, max_attempts=4, delay_seconds=0),
            LLMTextDelta(text="new"),
            LLMTurnDone(stop_reason="end_turn"),
        ]
    )
    conv = _conversation(tmp_path, model, model, SpySocialAuthRequestTool())
    token = CancellationToken()
    stream = conv.stream(
        "send",
        user_event_id="input",
        run_id="run",
        surface=DESKTOP_CHAT_SURFACE,
        cancel_check=token.raise_if_cancelled,
    )
    messages = {}
    for event in stream:
        if isinstance(event, TextDelta):
            messages[event.text] = event.message_id
            if at == event.text:
                break
        elif isinstance(event, AssistantMessageReset):
            assert event.message_ids == (messages["draft"],)
            if at == "reset":
                break
        elif isinstance(event, ModelResponseStatus) and event.phase == at:
            break
    else:
        pytest.fail(f"did not see {at}")
    if stop:
        token.cancel(CancelReason.EXPLICIT_REQUEST)
        with pytest.raises(RunCancelled):
            list(stream)
    else:
        assert isinstance(stream, Generator)
        stream.close()
    assert not model.bound
    expected = [at] if at in {"draft", "new"} else [""] if stop else []
    for session in (conv.session, JsonlSessionStore(tmp_path / "sessions").load("room")):
        replies = [e for e in session.events if e.type == "assistant_message"]
        assert [e.payload["content"] for e in replies] == expected
        assert all(e.payload["partial"] for e in replies)
        if at in messages:
            assert replies[0].uuid == messages[at]
        if at != "draft":
            assert messages["draft"] not in {e.uuid for e in replies}
