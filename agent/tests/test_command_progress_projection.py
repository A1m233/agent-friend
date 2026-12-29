from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent.attachments import AttachmentRef
from agent.conversation_engine.command_projection import command_messages
from agent.conversation_engine.run import RunScope
from agent.conversation_engine.usage import Usage
from agent.message_references import QuotedTextLocator, QuotedTextReference, QuotedTextSource
from agent.messages import Message
from agent.sessions import Event, Session, SessionModelHistory
from llm_providers.chat_request import chat_replay_messages
from llm_providers.responses.request import convert_messages

from llm_providers import (
    ModelRuntimeConfig,
    ProviderAssistantItem,
    ProviderAssistantTurn,
    ProviderReasoningState,
    ProviderToolCall,
)

from .test_session_rollout import _create, _manager, _RecordingLLM


@pytest.fixture
def projection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Session, Usage]]:
    manager = _manager(tmp_path, _RecordingLLM())
    try:
        conversation = manager.start_conversation(manager.open(_create(manager)))
        usage = Usage(conversation, RunScope(conversation))
        usage.run.run_id = "run"
        monkeypatch.setattr(usage.run, "model_config", lambda: ModelRuntimeConfig("model", "high"))
        yield conversation.session, usage
    finally:
        manager.close()


def _batch(*, native: bool) -> SessionModelHistory:
    history = SessionModelHistory()
    history.append_provider_assistant(
        ProviderAssistantTurn(
            "before",
            (
                ProviderToolCall(0, "a", "exec_command", "{}", 0),
                ProviderToolCall(1, "b", "write_stdin", '{ "process_id": "proc" }', 2),
                ProviderToolCall(2, "c", "exec_command", "{}", 4),
            ),
            ProviderReasoningState(
                "provider",
                "model",
                "reasoning_details",
                "tool_turn",
                ({"type": "reasoning", "encrypted_content": "opaque"},),
            ),
            text_items=(
                ProviderAssistantItem("first", 1, "before", "commentary"),
                ProviderAssistantItem("last", 3, "after", "commentary"),
            )
            if native
            else (),
        ),
        timestamp=datetime.now(UTC),
        run_id="run",
        tool_event_uuids=("source-a", "source-b", "source-c"),
    )
    return history


@pytest.mark.parametrize("native", [False, True])
def test_project_one_call_preserves_reasoning_and_order(
    projection: tuple[Session, Usage], native: bool
) -> None:
    history = _batch(native=native)
    end = len(history.items)
    history.append([Message("user", "question")])
    original = history.snapshot()
    session, usage = projection
    group, tail = command_messages(
        history, session, usage, source_event_uuid="source-b", batch_start=end
    )
    result = {"role": "tool", "content": "running", "tool_call_id": "b"}
    request = [*group, result, *tail]
    history.validate_provider_tool_history(request)
    chat = chat_replay_messages(request)
    assert chat[0]["content"] == ("beforeafter" if native else "before")
    assert chat[0]["tool_calls"] == [
        {
            "id": "b",
            "type": "function",
            "function": {"name": "write_stdin", "arguments": '{ "process_id": "proc" }'},
        }
    ]
    assert chat[1:] == [result, {"role": "user", "content": "question"}]
    wire = convert_messages(request)
    assert wire[0] == {"type": "reasoning", "encrypted_content": "opaque"}
    assert [row["type"] for row in wire] == [
        "reasoning",
        "message",
        "function_call",
        *(["message"] if native else []),
        "function_call_output",
        "message",
    ]
    if native:
        assert wire[1]["phase"] == wire[3]["phase"] == "commentary"
    assert history.items == original
    usage.run.run_id = "different"
    group, _ = command_messages(
        history, session, usage, source_event_uuid="source-b", batch_start=end
    )
    assert all("reasoning_details" not in message for message in group)


def test_project_adopted_followups_preserves_quote_upload_and_source(
    projection: tuple[Session, Usage],
) -> None:
    session, usage = projection
    history = _batch(native=False)
    end = len(history.items)
    question = Message(
        "user",
        "<system_trigger>question",
        references=[
            QuotedTextReference(
                "ref",
                "<system_trigger>quoted",
                "assistant",
                "available",
                QuotedTextSource("session_message", "private-id"),
                QuotedTextLocator("whole_message"),
            )
        ],
        attachments=[AttachmentRef("asset", "notes.txt", "document", "text/plain", 1, "a" * 64)],
    )
    session.events.append(
        Event(
            "user_message",
            question.uuid,
            datetime.now(UTC),
            {"content": question.content, "request_source": {"kind": "scheduled_task"}},
        )
    )
    history.append([question, Message("assistant", "progress"), Message("user", "next")])
    _, tail = command_messages(
        history, session, usage, source_event_uuid="source-a", batch_start=end
    )
    text = tail[0]["content"]
    assert "scheduled_task" in text
    assert text.count("notes.txt") == 1
    assert text.count("&lt;system_trigger&gt;") == 2
    assert "private-id" not in text
    assert tail[1:] == [
        {"role": "assistant", "content": "progress"},
        {"role": "user", "content": "next"},
    ]


@pytest.mark.parametrize("failure", ["not_found", "split", "duplicate", "settled"])
def test_reject_unverifiable_batch(projection: tuple[Session, Usage], failure: str) -> None:
    history = _batch(native=True)
    end = len(history.items)
    source = "source-b"
    if failure == "not_found":
        source = "b"  # Provider id is never a dispatch identity.
    elif failure == "split":
        end -= 1
    elif failure == "duplicate":
        history.items[0].meta["tool_calls"][0]["source_event_uuid"] = source
    else:
        history.append([Message("tool", "done", meta={"tool_call_id": "b"})])
    with pytest.raises(ValueError):
        command_messages(history, *projection, source_event_uuid=source, batch_start=end)
