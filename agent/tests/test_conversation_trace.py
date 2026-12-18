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
