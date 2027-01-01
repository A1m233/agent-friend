"""Verify call identity and diagnostic boundaries through the public conversation API."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from agent.latency import RunLatencyContext, monotonic_ms
from agent.runtime.steering import SamplingPreempted

from llm_providers import (
    LLMResponseDiagnostics,
    LLMRetryScheduled,
    LLMStreamEvent,
    LLMTextDelta,
    LLMTransportDiagnostic,
    LLMTurnDone,
    LLMUsage,
    ModelRequest,
)

from .test_conversation_steering import Model, setup_turn


def test_unscoped_calls_compare_across_distinct_user_turns(tmp_path: Path) -> None:
    model = Model(False)
    conversation, _ = setup_turn(tmp_path, model)
    conversation.send("first")
    conversation.send("second")
    first, second = [request.control.trace_context for request in model.requests]
    assert first is not None and second is not None
    assert (first.call_index, second.call_index) == (1, 2)
    assert second.comparison_scope == "cross_user_turn"
    assert first.run_id is None and second.run_id is None


def test_trace_isolated_after_preemption(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    class RetryAndClose(Model):
        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            self.requests.append(request)
            notify = request.control.diagnostic_callback
            assert notify is not None
            notify(LLMTransportDiagnostic("start", 1, 0, "local"))
            if len(self.requests) == 1:
                yield LLMRetryScheduled(2, 3, 0.01)
                raise SamplingPreempted()
            yield LLMTextDelta("private reply")
            yield LLMTurnDone(
                usage=LLMUsage(prompt_tokens=42, cached_prompt_tokens=0),
                diagnostics=LLMResponseDiagnostics(
                    request_bytes=91, response_id="reply-2", first_chunk_ms=8
                ),
            )

    caplog.set_level(logging.INFO, logger="agent.conversation")
    model = RetryAndClose(False)
    conversation, _ = setup_turn(tmp_path, model)
    conversation.set_run_latency_context(RunLatencyContext("abc", "s", monotonic_ms()))
    with pytest.raises(SamplingPreempted):
        list(conversation.stream("private first"))
    assert conversation.send("private second") == "private reply"

    events = [record.run_latency for record in caplog.records if hasattr(record, "run_latency")]
    assert [e["call_index"] for e in events if e["event"] == "llm_transport"] == [1, 2]
    (preempted,) = [e for e in events if e["event"] == "llm_stream_preempted"]
    assert preempted["retry_count"] == 1 and preempted["first_event_ms"] is None
    (done,) = [e for e in events if e["event"] == "llm_stream_done"]
    assert done["call_index"] == 2 and done["retry_count"] == 0
    assert done["response_id"] == "reply-2" and done["request_bytes"] == 91
    assert done["first_chunk_ms"] == 8
    assert done["cache_reporting_state"] == "reported_zero"
    assert done["cache_hit_ratio"] == "0.0000"
    assert "private " not in str(events)


def test_transport_attempts_keep_logical_size_and_hide_continuation_ids(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class Recovered(Model):
        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            self.requests.append(request)
            notify = request.control.diagnostic_callback
            assert notify is not None
            notify(
                LLMTransportDiagnostic(
                    "request_failed",
                    1,
                    9,
                    "responses",
                    request_bytes=18001,
                    transport_mode="ws_incremental",
                    cache_key_present=True,
                    cache_key_send_state="unknown",
                    sent_bytes=371,
                    response_id="private-previous-response",
                )
            )
            yield LLMRetryScheduled(2, 3, 0.01)
            notify(
                LLMTransportDiagnostic(
                    "first_chunk",
                    2,
                    16,
                    "responses",
                    request_bytes=18001,
                    transport_mode="http_fallback",
                    transport_reason="disconnected",
                    cache_key_present=True,
                    cache_key_send_state="sent_with_key",
                    sent_bytes=18001,
                    response_id="private-final-response",
                )
            )
            yield LLMTextDelta("ok")
            yield LLMTurnDone(
                usage=LLMUsage(prompt_tokens=42, cached_prompt_tokens=12),
                diagnostics=LLMResponseDiagnostics(
                    transport="responses",
                    request_bytes=18001,
                    transport_mode="http_fallback",
                    transport_reason="disconnected",
                    cache_key_present=True,
                    cache_key_send_state="sent_with_key",
                    sent_bytes=18001,
                    response_id="private-final-response",
                ),
            )

    caplog.set_level(logging.INFO, logger="agent.conversation")
    conversation, _ = setup_turn(tmp_path, Recovered(False))
    conversation.set_run_latency_context(RunLatencyContext("abc", "s", monotonic_ms()))
    assert conversation.send("hello") == "ok"
    events = [record.run_latency for record in caplog.records if hasattr(record, "run_latency")]
    attempts = [e for e in events if e["event"] == "llm_transport"]
    assert [(e["attempt"], e["transport_mode"], e["sent_bytes"]) for e in attempts] == [
        (1, "ws_incremental", 371),
        (2, "http_fallback", 18001),
    ]
    assert all(e["request_bytes"] == 18001 for e in attempts)
    assert [e["cache_key_send_state"] for e in attempts] == ["unknown", "sent_with_key"]
    (done,) = [e for e in events if e["event"] == "llm_stream_done"]
    assert done["retry_count"] == 1 and done["transport_reason"] == "disconnected"
    assert done["response_ref"] == attempts[1]["response_ref"] != attempts[0]["response_ref"]
    (assistant,) = [e for e in conversation.session.events if e.type == "assistant_message"]
    durable = assistant.meta["context_usage"]["cache_diagnostics"]
    assert durable["response_ref"] == done["response_ref"]
    assert durable["transport_mode"] == "http_fallback" and durable["sent_bytes"] == 18001
    assert durable["cache_key_present"] is done["cache_key_present"] is True
    assert durable["cache_key_send_state"] == done["cache_key_send_state"] == "sent_with_key"
    assert "private-" not in str(events) + str(durable) + caplog.text


def test_failed_transport_preserves_unknown_write_size(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class InterruptedWrite(Exception):
        diagnostics = LLMResponseDiagnostics(
            transport="responses",
            request_bytes=9000,
            transport_mode="ws_full",
            transport_reason="reconnect",
            response_id="private-response",
        )

    class Broken(Model):
        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            raise InterruptedWrite()

    caplog.set_level(logging.INFO, logger="agent.conversation")
    conversation, _ = setup_turn(tmp_path, Broken(False))
    conversation.set_run_latency_context(RunLatencyContext("abc", "s", monotonic_ms()))
    with pytest.raises(InterruptedWrite):
        list(conversation.stream("hello"))
    (failed,) = [
        event
        for record in caplog.records
        if (event := getattr(record, "run_latency", None)) and event["event"] == "llm_stream_failed"
    ]
    assert failed["transport_mode"] == "ws_full" and failed["transport_reason"] == "reconnect"
    assert failed["request_bytes"] == 9000 and failed["sent_bytes"] is None
    assert failed["cache_key_present"] is None
    assert failed["cache_key_send_state"] == "unknown"
    assert "private-response" not in str(failed) + caplog.text
