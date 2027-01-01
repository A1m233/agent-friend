from __future__ import annotations

import asyncio
import copy
import json
import threading
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from llm_providers.catalog import PROVIDER_DEFINITIONS
from llm_providers.errors import (
    LLMAuthError,
    LLMBadRequestError,
    LLMIncompleteResponseError,
    LLMModelUnavailableError,
    LLMOutputBudgetExhaustedError,
    LLMProviderError,
    LLMRateLimitError,
    LLMStreamInterruptedAfterOutputError,
    LLMTransientProviderError,
)
from llm_providers.responses.request import prepare_request
from llm_providers.responses.stream import ResponsesState
from llm_providers.spec import ProviderSpec, ResponsesRoute
from llm_providers.stream_events import LLMResponseDiagnostics, LLMRetryScheduled
from llm_providers.usage import extract_responses_usage

from llm_providers import (
    LanguageModelCapabilities,
    LLMClient,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelCallControl,
    ModelCallTraceContext,
    ModelRequest,
    build_provider_spec,
    get_model_capabilities,
    public_model_catalog,
)


@pytest.mark.parametrize("streaming", [True, False])
def test_overload_budget_counts_http_separately_from_retry_plans(
    http_mock: Any,
    caplog: pytest.LogCaptureFixture,
    streaming: bool,
) -> None:
    caplog.set_level("INFO", logger="llm_providers.call_observation")
    requests = http_mock(
        [
            terminal(
                [],
                "failed",
                error={
                    "code": "server_is_overloaded",
                    "message": "private failure sk-secret",
                },
            )
        ]
    )
    client = LLMClient(
        build_provider_spec(provider_id="deepseek", api_key="fixture"),
        engine_overload_retry_backoff_seconds=0,
    )
    request = ModelRequest(
        messages=[{"role": "user", "content": "private prompt"}],
        control=ModelCallControl(
            retry_limit=2, trace_context=ModelCallTraceContext(operation="conversation")
        ),
    )
    with pytest.raises(LLMTransientProviderError):
        if streaming:
            list(client.stream(request))
        else:
            client.generate(request)
    assert len(requests) == 3
    records = [
        json.loads(record.message.split("model_call_observation ", 1)[1])
        for record in caplog.records
        if "model_call_observation " in record.message
    ]
    assert len(records) == 1
    assert records[0]["http_attempts"] == 3
    assert records[0]["retry_plans"] == 2
    assert records[0]["operation"] == "conversation"
    assert records[0]["error"]["category"] == "overload"
    assert "private failure" not in caplog.text and "sk-secret" not in caplog.text


def test_cancelling_a_planned_retry_does_not_count_another_http_send(
    http_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class UserCancelled(Exception):
        pass

    cancelled = False

    def check() -> None:
        if cancelled:
            raise UserCancelled()

    caplog.set_level("INFO", logger="llm_providers.call_observation")
    requests = http_mock([{"type": "error", "code": "server_is_overloaded", "message": "private"}])
    client = LLMClient(
        build_provider_spec(provider_id="deepseek", api_key="fixture"),
        engine_overload_retry_backoff_seconds=0,
    )
    stream = client.stream(
        ModelRequest(
            messages=[{"role": "user", "content": "hi"}],
            control=ModelCallControl(cancel_check=check),
        )
    )
    while not isinstance(next(stream), LLMRetryScheduled):
        pass
    cancelled = True
    with pytest.raises(UserCancelled):
        next(stream)
    assert len(requests) == 1
    record = next(
        json.loads(r.message.split("model_call_observation ", 1)[1])
        for r in caplog.records
        if "model_call_observation " in r.message
    )
    assert record["http_attempts"] == 1 and record["retry_plans"] == 1
    assert record["stop_reason"] == "cancelled"


@pytest.mark.parametrize("streaming", [True, False])
def test_zero_retry_budget_is_not_mislabeled_server_cooldown(
    http_mock: Any,
    caplog: pytest.LogCaptureFixture,
    streaming: bool,
) -> None:
    caplog.set_level("INFO", logger="llm_providers.call_observation")
    requests = http_mock([terminal([], "failed", error={"code": "server_error"})])
    client = LLMClient(
        build_provider_spec(provider_id="deepseek", api_key="fixture"),
        network_retries=0,
        engine_overload_retries=0,
    )
    request = ModelRequest(messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(LLMTransientProviderError):
        if streaming:
            list(client.stream(request))
        else:
            client.generate(request)
    assert len(requests) == 1
    record = next(
        json.loads(r.message.split("model_call_observation ", 1)[1])
        for r in caplog.records
        if "model_call_observation " in r.message
    )
    assert record["stop_reason"] == "retry_exhausted"
    assert record["retry_plans"] == 0


def test_closing_after_terminal_is_a_completed_call(
    http_mock: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="llm_providers.call_observation")
    requests = http_mock(text_events())
    client = LLMClient(build_provider_spec(provider_id="deepseek", api_key="fixture"))
    stream = client.stream(ModelRequest(messages=[{"role": "user", "content": "hi"}]))
    for event in stream:
        if isinstance(event, LLMTurnDone):
            break
    stream.close()  # type: ignore[attr-defined]
    assert len(requests) == 1
    record = next(
        json.loads(r.message.split("model_call_observation ", 1)[1])
        for r in caplog.records
        if "model_call_observation " in r.message
    )
    assert record["stop_reason"] == "completed"


def message(identity: str, text: str, phase: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": identity,
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    if phase is not None:
        result["phase"] = phase
    return result


def added(item: dict[str, Any], index: int) -> dict[str, Any]:
    initial = {**item, "status": "in_progress"}
    if item["type"] == "message":
        initial["content"] = []
    elif item["type"] == "function_call":
        initial["arguments"] = ""
    return {"type": "response.output_item.added", "output_index": index, "item": initial}


def delta(identity: str, index: int, text: str) -> dict[str, Any]:
    return {
        "type": "response.output_text.delta",
        "item_id": identity,
        "output_index": index,
        "content_index": 0,
        "delta": text,
    }


def terminal(
    items: list[dict[str, Any]], status: str = "completed", **extra: Any
) -> dict[str, Any]:
    return {
        "type": f"response.{status}",
        "response": {
            "id": "resp-1",
            "model": "fixture-model",
            "object": "response",
            "created_at": 1,
            "status": status,
            "output": items,
            **extra,
        },
    }


def text_events(phase: str | None = "final_answer") -> list[dict[str, Any]]:
    item = message("m1", "hello", phase)
    return [
        added(item, 0),
        delta("m1", 0, "hel"),
        delta("m1", 0, "lo"),
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        terminal(
            [item],
            usage={
                "input_tokens": 100,
                "output_tokens": 3,
                "total_tokens": 103,
                "input_tokens_details": {"cached_tokens": 70},
            },
        ),
    ]


@pytest.fixture
def http_mock(monkeypatch: pytest.MonkeyPatch) -> Any:
    requests: list[httpx.Request] = []

    def install(
        events: list[dict[str, Any]], status: int = 200, error: dict[str, str] | None = None
    ) -> list[httpx.Request]:
        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if status != 200:
                return httpx.Response(
                    status,
                    json={"error": error or {"type": "invalid_api_key", "message": "fixture"}},
                )
            if json.loads(request.content).get("stream") is False:
                return httpx.Response(
                    200, json=events[-1]["response"], headers={"x-request-id": "req-1"}
                )
            data = "".join(
                f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
            )
            return httpx.Response(
                200,
                content=data.encode(),
                headers={"content-type": "text/event-stream", "x-request-id": "req-1"},
            )

        class MockClient(httpx.AsyncClient):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", MockClient)
        return requests

    return install


@pytest.mark.parametrize("code", ["request_timeout", "fixture_unknown_error"])
@pytest.mark.parametrize("after_output", [False, True])
def test_stream_timeout_retry_and_diagnostic_boundary(
    http_mock: Any,
    caplog: pytest.LogCaptureFixture,
    code: str,
    after_output: bool,
) -> None:
    caplog.set_level("INFO", logger="llm_providers.call_observation")
    events = text_events()[:2] if after_output else []
    events.append({"type": "error", "code": code, "message": "private body sk-secret"})
    requests = http_mock(events)
    client = LLMClient(
        build_provider_spec(provider_id="deepseek", api_key="fixture"),
        network_retry_backoff_seconds=0,
    )
    expected = (
        LLMStreamInterruptedAfterOutputError
        if code == "request_timeout" and after_output
        else LLMTransientProviderError
        if code == "request_timeout"
        else LLMProviderError
    )
    with pytest.raises(expected) as caught:
        list(client.stream(ModelRequest(messages=[], control=ModelCallControl(retry_limit=1))))
    assert type(caught.value) is expected
    retry_expected = code == "request_timeout" and not after_output
    assert len(requests) == (2 if retry_expected else 1)
    record = next(
        json.loads(r.message.split("model_call_observation ", 1)[1])
        for r in caplog.records
        if "model_call_observation " in r.message
    )
    assert record["http_attempts"] == len(requests)
    assert record["retry_plans"] == int(retry_expected)
    assert record["stop_reason"] == (
        "retry_exhausted"
        if retry_expected
        else "output_committed"
        if code == "request_timeout"
        else "not_retryable"
    )
    evidence = record["error"]
    assert evidence["code"] == (
        "request_timeout"
        if code == "request_timeout"
        else "sha256:" + sha256(code.encode()).hexdigest()[:24]
    )
    assert evidence["request_ref"] == "sha256:" + sha256(b"req-1").hexdigest()[:24]
    assert "private body" not in caplog.text and "sk-secret" not in caplog.text


@pytest.mark.parametrize(
    "provider,model,path",
    [
        ("deepseek", "deepseek/deepseek-flash", "/responses"),
        ("deepseek", "deepseek/deepseek-v4-pro", "/responses"),
        ("kimi", "kimi/kimi-k3", "/v1/responses"),
    ],
)
def test_native_sdk_wire_and_normalized_events(
    patch_completion: Any,
    http_mock: Any,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    model: str,
    path: str,
) -> None:
    requests = http_mock(text_events())
    patch_completion(lambda **_: pytest.fail("Chat bridge called"))
    client = LLMClient(build_provider_spec(provider_id=provider, model_id=model, api_key="fixture"))
    events = list(client.stream(ModelRequest(messages=[{"role": "user", "content": "hi"}])))
    assert len(requests) == 1
    assert requests[0].url.path == path
    body = json.loads(requests[0].content)
    assert body["stream"] is True
    assert "messages" not in body and "stream_options" not in body
    assert body["input"] == [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    ]
    assert [(event.text, event.phase) for event in events if isinstance(event, LLMTextDelta)] == [
        ("hel", "final_answer"),
        ("lo", "final_answer"),
    ]
    done = events[-1]
    assert isinstance(done, LLMTurnDone)
    assert done.stop_reason == "end_turn"
    assert done.usage and done.usage.prompt_tokens == 100 and done.usage.cached_prompt_tokens == 70
    assert done.diagnostics and done.diagnostics.provider_request_id == "req-1"
    assert (
        done.diagnostics.request_witness
        and done.diagnostics.request_witness.transcript_field == "input"
    )


@pytest.mark.parametrize("phase", ["commentary", "final_answer", None, "future-phase"])
def test_phase_is_only_from_its_item(phase: str | None) -> None:
    state = ResponsesState(build_provider_spec(provider_id="deepseek", api_key="fixture"))
    events = [event for raw in text_events(phase) for event in state.feed(raw)]
    assert [event.phase for event in events if isinstance(event, LLMTextDelta)] == [
        phase if phase in {"commentary", "final_answer"} else None
    ] * 2


@pytest.mark.parametrize(
    "start,done,completed,expected_phase,expected_origin",
    [
        (None, None, None, None, "absent"),
        ("future", None, None, None, "unrecognized"),
        (None, "future", None, None, "unrecognized"),
        (None, None, "future", None, "unrecognized"),
        (None, None, "", None, "unrecognized"),
        (None, None, {"other": True}, None, "unrecognized"),
        ("commentary", None, None, None, "withdrawn"),
        (None, "final_answer", None, None, "withdrawn"),
        ("final_answer", "future", None, None, "withdrawn"),
        (None, "commentary", "future", None, "withdrawn"),
        ("future", None, "commentary", "commentary", None),
        ("commentary", None, "final_answer", "final_answer", None),
    ],
)
def test_completed_phase_evidence_stays_local_to_the_item(
    start: str | None,
    done: str | None,
    completed: object,
    expected_phase: str | None,
    expected_origin: str | None,
) -> None:
    spec = build_provider_spec(provider_id="kimi", model_id="kimi/kimi-k3", api_key="fixture")
    state = ResponsesState(spec)
    state.feed(added(message("m1", "hello", start), 0))
    item = message("m1", "hello", done)
    state.feed({"type": "response.output_item.done", "output_index": 0, "item": item})
    # Also exercise null vs omitted fields and an item seen only in the terminal snapshot.
    state.feed(terminal([{**message("m1", "hello"), "phase": completed}, message("m2", "world")]))
    turn = state.finish(LLMResponseDiagnostics()).assistant_turn
    assert turn is not None
    assert [(item.phase, item.phase_origin) for item in turn.text_items] == [
        (expected_phase, expected_origin),
        (None, "absent"),
    ]
    request = prepare_request(spec, turn.to_openai_messages(), None, {})
    assert request["input"] == [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "hello"}],
            **({"phase": expected_phase} if expected_phase else {}),
        },
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "world"}],
        },
    ]


def test_sdk_preserves_phase_evidence_without_promoting_an_unverified_route(http_mock: Any) -> None:
    items = [
        message("m1", "a", "future"),
        message("m2", "b", "commentary"),
        message("m3", "c"),
        message("m4", "d", "final_answer"),
    ]
    requests = http_mock(
        [added(item, i) for i, item in enumerate(items)]
        + [terminal([message("m1", "a"), message("m2", "b"), *items[2:]])]
    )
    spec = build_provider_spec(provider_id="kimi", model_id="kimi/kimi-k3", api_key="fixture")
    client = LLMClient(spec)
    events = list(client.stream(ModelRequest(messages=[{"role": "user", "content": "hi"}])))
    assert len(requests) == 1
    assert client.capabilities.assistant_message_phase == "unverified"
    done = events[-1]
    assert isinstance(done, LLMTurnDone) and done.assistant_turn is not None
    assert [(item.phase, item.phase_origin) for item in done.assistant_turn.text_items] == [
        (None, "unrecognized"),
        (None, "withdrawn"),
        (None, "absent"),
        ("final_answer", None),
    ]


def test_interleaved_items_do_not_share_phase() -> None:
    state = ResponsesState(ProviderSpec("fixture", "fixture"))
    first, second = message("m1", "ab", "commentary"), message("m2", "xy", "final_answer")
    raw = [
        added(first, 0),
        added(second, 1),
        delta("m2", 1, "x"),
        delta("m1", 0, "a"),
        delta("m2", 1, "y"),
        delta("m1", 0, "b"),
        terminal([first, second]),
    ]
    events = [event for item in raw for event in state.feed(item)]
    assert [(event.text, event.phase) for event in events if isinstance(event, LLMTextDelta)] == [
        ("x", "final_answer"),
        ("a", "commentary"),
        ("y", "final_answer"),
        ("b", "commentary"),
    ]
    assert [
        (event.item_id, event.output_index) for event in events if isinstance(event, LLMTextDelta)
    ] == [
        ("m2", 1),
        ("m1", 0),
        ("m2", 1),
        ("m1", 0),
    ]
    done = state.finish(LLMResponseDiagnostics())
    assert done.assistant_turn is not None
    assert [
        (item.item_id, item.content, item.phase) for item in done.assistant_turn.text_items
    ] == [
        ("m1", "ab", "commentary"),
        ("m2", "xy", "final_answer"),
    ]
    assert [event.type for event in events].count("assistant_item_start") == 2
    assert [event.type for event in events].count("assistant_item_done") == 2


def test_parallel_functions_and_replay_request() -> None:
    spec = build_provider_spec(provider_id="deepseek", api_key="fixture")
    state = ResponsesState(spec)
    calls = [
        {
            "type": "function_call",
            "id": f"fc{i}",
            "call_id": f"call{i}",
            "name": "lookup",
            "arguments": f'{{"n":{i}}}',
            "status": "completed",
        }
        for i in range(2)
    ]
    raw = [added(item, index) for index, item in enumerate(calls)]
    for i in (1, 0):
        raw.extend(
            [
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": f"fc{i}",
                    "output_index": i,
                    "delta": '{"n":',
                },
                {
                    "type": "response.function_call_arguments.done",
                    "item_id": f"fc{i}",
                    "output_index": i,
                    "arguments": f'{{"n":{i}}}',
                },
            ]
        )
    raw.append(terminal(calls))
    events = [event for item in raw for event in state.feed(item)]
    for index in range(2):
        assert (
            "".join(
                event.args_json_delta
                for event in events
                if isinstance(event, LLMToolCallDelta) and event.index == index
            )
            == f'{{"n":{index}}}'
        )
    done = state.finish(LLMResponseDiagnostics())
    assert done.stop_reason == "tool_use" and done.assistant_turn
    history = [
        done.assistant_turn.to_openai_message(),
        {"role": "tool", "tool_call_id": "call0", "content": "ok"},
    ]
    request = prepare_request(spec, history, None, {})  # type: ignore[arg-type]
    assert request["input"][-1] == {
        "type": "function_call_output",
        "call_id": "call0",
        "output": "ok",
    }
    assert request["input"][0]["call_id"] == "call0"


def test_request_preserves_schema_images_settings_and_source() -> None:
    spec = build_provider_spec(
        provider_id="deepseek", api_key="fixture", model_id="deepseek/deepseek-flash"
    )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "read"},
                {"type": "file", "file": {"file_id": "file-image"}},
            ],
        }
    ]
    schema = {
        "type": "object",
        "properties": {"optional": {"type": "string"}},
        "additionalProperties": False,
    }
    tools = [
        {
            "type": "function",
            "function": {"name": "lookup", "description": "Find a record", "parameters": schema},
        }
    ]
    before = copy.deepcopy((messages, tools))
    request = prepare_request(spec, messages, tools, {"max_tokens": 80, "temperature": 0.3})
    assert request["max_output_tokens"] == 80
    assert request["input"][0]["content"][1] == {"type": "input_image", "file_id": "file-image"}
    assert request["tools"][0]["parameters"] == schema and "strict" not in request["tools"][0]
    assert (messages, tools) == before
    assert request["reasoning"] == {"effort": "none"}
    assert "extra_body" not in request


@pytest.mark.parametrize(
    "preset,effort", [("off", "none"), ("low", "low"), ("high", "high"), ("max", "max")]
)
def test_deepseek_thinking_preset_maps_to_native_reasoning(preset: str, effort: str) -> None:
    spec = build_provider_spec(provider_id="deepseek", api_key="fixture", reasoning_preset=preset)
    request = prepare_request(spec, [{"role": "user", "content": "hi"}], None, {})
    assert request["reasoning"] == {"effort": effort}
    assert "extra_body" not in request and "thinking" not in request


@pytest.mark.parametrize(
    "settings",
    [
        {"reasoning_effort": "high"},
        {"parallel_tool_calls": False},
        {"metadata": {"run": "fixture"}},
        {"prompt_cache_key": "fixture"},
    ],
)
def test_deepseek_rejects_conflicting_or_silently_ignored_options(settings: dict[str, Any]) -> None:
    with pytest.raises(LLMBadRequestError):
        prepare_request(
            build_provider_spec(provider_id="deepseek", api_key="fixture"), [], None, settings
        )


@pytest.mark.parametrize(
    "settings",
    [
        {"reasoning_effort": "none"},
        {"reasoning_effort": "medium"},
        {"parallel_tool_calls": False},
        {"temperature": 0.5},
        {"top_p": 0.8},
        {"metadata": {}},
        {"store": False},
        {"response_format": {"type": "json_object"}},
    ],
)
def test_kimi_rejects_settings_outside_documented_responses_contract(
    settings: dict[str, Any],
) -> None:
    spec = build_provider_spec(provider_id="kimi", model_id="kimi/kimi-k3", api_key="fixture")
    with pytest.raises(LLMBadRequestError):
        prepare_request(spec, [], None, settings)


def test_kimi_reasoning_cache_and_structured_output_mapping() -> None:
    spec = build_provider_spec(
        provider_id="kimi", model_id="kimi/kimi-k3", api_key="fixture", reasoning_preset="low"
    )
    schema = {"type": "object", "properties": {"value": {"type": "number"}}}
    result = prepare_request(
        spec,
        [],
        None,
        {
            "max_tokens": 100,
            "prompt_cache_key": "fixture-session",
            "tool_choice": "auto",
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "result", "schema": schema},
            },
        },
    )
    assert result["reasoning"] == {"effort": "low"}
    assert result["prompt_cache_key"] == "fixture-session"
    assert result["max_output_tokens"] == 100
    assert result["text"]["format"] == {"type": "json_schema", "name": "result", "schema": schema}


@pytest.mark.parametrize(
    ("provider", "model", "expected"),
    [("deepseek", "deepseek/deepseek-flash", None), ("kimi", "kimi/kimi-k3", "session-key")],
)
def test_responses_auto_key_respects_provider_contract(
    http_mock: Any, provider: str, model: str, expected: str | None
) -> None:
    requests = http_mock(text_events())
    client = LLMClient(build_provider_spec(provider_id=provider, model_id=model, api_key="fixture"))
    events = list(client.stream(ModelRequest(messages=[], cache_key="session-key")))
    done = events[-1]
    assert isinstance(done, LLMTurnDone) and done.diagnostics is not None
    assert done.diagnostics.cache_key_present is True
    body = json.loads(requests[0].content)
    if expected is None:
        assert "prompt_cache_key" not in body
        assert done.diagnostics.cache_key_send_state == "sent_without_key"
    else:
        assert body["prompt_cache_key"] == expected
        assert done.diagnostics.cache_key_send_state == "sent_with_key"


@pytest.mark.parametrize(
    ("request_override", "internal_key"), [(True, True), (False, True), (True, False)]
)
def test_responses_explicit_key_wins_without_exposing_key(
    http_mock: Any, caplog: pytest.LogCaptureFixture, request_override: bool, internal_key: bool
) -> None:
    caplog.set_level("INFO", logger="llm_providers")
    requests = http_mock(text_events())
    spec = ProviderSpec(
        model="openai/fixture",
        api_key="fixture",
        defaults={"prompt_cache_key": "default-private"},
        responses=ResponsesRoute("fixture", "https://fixture.invalid/v1"),
    )
    request = ModelRequest(
        messages=[],
        cache_key="internal-private" if internal_key else None,
        settings={"prompt_cache_key": "override-private"} if request_override else {},
    )
    done = list(LLMClient(spec).stream(request))[-1]
    assert isinstance(done, LLMTurnDone) and done.diagnostics is not None
    assert done.diagnostics.cache_key_present is internal_key
    assert done.diagnostics.cache_key_send_state == "sent_with_key"
    assert json.loads(requests[0].content)["prompt_cache_key"] == (
        "override-private" if request_override else "default-private"
    )
    assert "-private" not in repr(done.diagnostics) + caplog.text


@pytest.mark.parametrize("effort", ["low", "high", "max"])
def test_k3_native_stream_keeps_reasoning_without_chat_compatibility_settings(
    http_mock: Any, monkeypatch: pytest.MonkeyPatch, effort: str
) -> None:
    requests = http_mock(text_events())
    monkeypatch.setattr(
        "llm_providers.client.prepare_litellm_request",
        lambda *_: pytest.fail("Native Responses must not use Chat request preparation"),
    )
    spec = build_provider_spec(
        provider_id="kimi", model_id="kimi/kimi-k3", api_key="fixture", reasoning_preset=effort
    )

    events = list(
        LLMClient(spec).stream(ModelRequest(messages=[{"role": "user", "content": "hi"}]))
    )

    assert isinstance(events[-1], LLMTurnDone)
    assert len(requests) == 1
    assert requests[0].url.path == "/v1/responses"
    body = json.loads(requests[0].content)
    assert body["reasoning"] == {"effort": effort}
    assert "allowed_openai_params" not in body and "drop_params" not in body
    assert "allowed_openai_params" not in spec.defaults


@pytest.mark.parametrize(
    "settings",
    [
        {"max_tokens": 1, "max_output_tokens": 2},
        {"extra_body": {"input": "override"}},
        {"unsupported": True},
        {"store": True},
        {"previous_response_id": "resp-old"},
        {"conversation": "conv-old"},
    ],
)
def test_invalid_settings_fail_before_transport(settings: dict[str, Any]) -> None:
    with pytest.raises(LLMBadRequestError):
        prepare_request(
            build_provider_spec(provider_id="deepseek", api_key="fixture"), [], None, settings
        )


@pytest.mark.parametrize("cache", [None, 0, 70])
def test_responses_usage_is_inclusive(cache: int | None) -> None:
    usage = extract_responses_usage(
        {
            "usage": {
                "input_tokens": 100,
                "output_tokens": 7,
                "total_tokens": 107,
                "input_tokens_details": {"cached_tokens": cache, "cache_write_tokens": 10},
            }
        }
    )
    assert usage and usage.prompt_tokens == 100 and usage.total_tokens == 107
    assert usage.cached_prompt_tokens == cache and usage.cache_write_prompt_tokens == 10


@pytest.mark.parametrize(
    "status,details,expected",
    [
        ("incomplete", {"reason": "max_output_tokens"}, LLMOutputBudgetExhaustedError),
        ("incomplete", {"reason": "content_filter"}, LLMIncompleteResponseError),
        ("cancelled", {}, LLMIncompleteResponseError),
    ],
)
def test_non_success_never_emits_done(
    http_mock: Any, status: str, details: dict[str, str], expected: type[Exception]
) -> None:
    http_mock([terminal([], status, incomplete_details=details)])
    client = LLMClient(build_provider_spec(provider_id="deepseek", api_key="fixture"))
    with pytest.raises(expected):
        list(client.stream(ModelRequest(messages=[])))


def test_eof_does_not_complete(http_mock: Any) -> None:
    requests = http_mock(text_events()[:-1])
    client = LLMClient(build_provider_spec(provider_id="deepseek", api_key="fixture"))
    with pytest.raises(LLMIncompleteResponseError):
        list(client.stream(ModelRequest(messages=[])))
    assert len(requests) == 1


def test_http_auth_error_does_not_fallback(http_mock: Any) -> None:
    requests = http_mock([], 401)
    with pytest.raises(LLMAuthError) as caught:
        list(
            LLMClient(build_provider_spec(provider_id="deepseek", api_key="fixture")).stream(
                ModelRequest(messages=[])
            )
        )
    assert len(requests) == 1
    diagnostics = getattr(caught.value, "diagnostics", None)
    assert diagnostics is not None and diagnostics.cache_key_send_state == "sent_without_key"


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("status", [400, 408])
def test_http_generic_request_timeout_uses_bounded_retries(
    http_mock: Any, caplog: pytest.LogCaptureFixture, streaming: bool, status: int
) -> None:
    caplog.set_level("INFO", logger="llm_providers.call_observation")
    requests = http_mock(
        [], status, error={"type": "invalid_request_error", "message": "private sk-secret"}
    )
    client = LLMClient(
        build_provider_spec(provider_id="deepseek", api_key="fixture"),
        network_retry_backoff_seconds=0,
    )
    request = ModelRequest(messages=[], control=ModelCallControl(retry_limit=2))
    expected = LLMTransientProviderError if status == 408 else LLMBadRequestError
    with pytest.raises(expected):
        if streaming:
            list(client.stream(request))
        else:
            client.generate(request)

    assert len(requests) == (3 if status == 408 else 1)
    record = next(
        json.loads(item.message.split("model_call_observation ", 1)[1])
        for item in caplog.records
        if "model_call_observation " in item.message
    )
    assert record["http_attempts"] == len(requests)
    assert record["retry_plans"] == (2 if status == 408 else 0)
    assert record["stop_reason"] == ("retry_exhausted" if status == 408 else "not_retryable")
    assert record["error"]["category"] == ("timeout" if status == 408 else "request")
    assert record["error"]["status_code"] == status
    assert record["error"]["error_type"] == "invalid_request_error"
    assert "private" not in caplog.text and "sk-secret" not in caplog.text


@pytest.mark.parametrize("streaming", [True, False])
def test_http_model_not_found_does_not_retry_or_expose_provider_text(
    http_mock: Any, caplog: pytest.LogCaptureFixture, streaming: bool
) -> None:
    caplog.set_level("INFO", logger="llm_providers.call_observation")
    requests = http_mock(
        [],
        400,
        error={
            "type": "invalid_request_error",
            "code": "model_not_found",
            "message": "unknown provider for model private-model",
            "param": "model",
        },
    )
    spec = replace(
        build_provider_spec(provider_id="deepseek", api_key="fixture"),
        provider_id="custom/fixture",
    )
    client = LLMClient(spec, network_retries=2, network_retry_backoff_seconds=0)
    request = ModelRequest(messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(LLMModelUnavailableError) as caught:
        if streaming:
            list(client.stream(request))
        else:
            client.generate(request)

    assert caught.value.availability_code == "model_not_found"
    assert len(requests) == 1
    record = next(
        json.loads(item.message.split("model_call_observation ", 1)[1])
        for item in caplog.records
        if "model_call_observation " in item.message
    )
    assert record["stop_reason"] == "not_retryable"
    assert record["retry_plans"] == 0
    assert record["error"]["code"] == "model_not_found"
    assert record["error"]["category"] == "model_unavailable"
    assert "private-model" not in caplog.text + str(caught.value)


def test_unknown_item_fails_but_completed_phase_can_change() -> None:
    state = ResponsesState(ProviderSpec("fixture", "fixture"))
    with pytest.raises(LLMProviderError, match="unknown"):
        state.feed(delta("unknown", 0, "text"))
    item = message("m1", "hi", "commentary")
    state.feed(added(item, 0))
    state.feed(delta("m1", 0, "hi"))
    state.feed(terminal([{**item, "phase": "final_answer"}]))
    done = state.finish(LLMResponseDiagnostics())
    assert done.assistant_turn is not None
    assert done.assistant_turn.text_items[0].phase == "final_answer"


@pytest.mark.parametrize("complete_phase", ["commentary", "final_answer", None, "illegal"])
@pytest.mark.parametrize("split", range(6))
def test_phase_updates_at_item_and_response_completion(
    complete_phase: str | None, split: int
) -> None:
    from llm_providers import LLMAssistantItemDone

    state = ResponsesState(ProviderSpec("fixture", "fixture"))
    start = message("m1", "hello", "final_answer")
    item_done = message("m1", "hello", "commentary")
    events = state.feed(added(start, 0))
    events += state.feed(delta("m1", 0, "hello"[:split]))
    events += state.feed(delta("m1", 0, "hello"[split:]))
    events += state.feed(
        {"type": "response.output_item.done", "output_index": 0, "item": item_done}
    )
    events += state.feed(terminal([message("m1", "hello", complete_phase)]))
    assert "".join(event.text for event in events if isinstance(event, LLMTextDelta)) == "hello"
    assert [event.phase for event in events if isinstance(event, LLMAssistantItemDone)] == [
        "commentary"
    ]
    done = state.finish(LLMResponseDiagnostics())
    assert done.assistant_turn is not None
    assert done.assistant_turn.text_items[0].phase == (
        complete_phase if complete_phase in {"commentary", "final_answer"} else None
    )


@pytest.mark.parametrize(
    "change",
    [
        {"id": "different"},
        {"role": "user"},
        {"content": [{"type": "output_text", "text": "different"}]},
    ],
)
def test_phase_update_does_not_allow_other_completed_snapshot_changes(
    change: dict[str, Any],
) -> None:
    state = ResponsesState(ProviderSpec("fixture", "fixture"))
    item = message("m1", "hello", "final_answer")
    state.feed(added(item, 0))
    state.feed({"type": "response.output_item.done", "output_index": 0, "item": item})
    with pytest.raises(LLMProviderError):
        state.feed(terminal([{**item, "phase": "commentary", **change}]))


def test_catalog_capabilities_and_hidden_legacy_provider() -> None:
    for provider in PROVIDER_DEFINITIONS.values():
        for model in provider.models:
            spec = build_provider_spec(
                provider_id=provider.provider_id, model_id=model.id, api_key="fixture"
            )
            expected = provider.provider_id == "deepseek" or model.id == "kimi/kimi-k3"
            assert (spec.responses is not None) == expected
            capability = get_model_capabilities(LLMClient(spec)).assistant_message_phase
            if provider.provider_id == "deepseek":
                assert capability == "native"
            elif model.id == "kimi/kimi-k3":
                assert capability == "unverified"
            else:
                assert capability == "unavailable"
            usage_scope = get_model_capabilities(LLMClient(spec)).input_usage_scope
            assert usage_scope == "request"
            checkpoint_mode = get_model_capabilities(LLMClient(spec)).context_checkpoint_mode
            assert checkpoint_mode == "replace_complete_groups"
    assert {item["id"] for item in public_model_catalog()["providers"]} == {"deepseek", "kimi"}
    assert build_provider_spec(provider_id="openrouter", api_key="fixture").responses is None


def test_capability_query_preserves_old_model_contract() -> None:
    legacy = SimpleNamespace(context_window=100, generate=lambda _: None, stream=lambda _: iter(()))
    assert get_model_capabilities(legacy) == LanguageModelCapabilities()
    assert get_model_capabilities(legacy).assistant_message_phase == "unavailable"
    assert get_model_capabilities(legacy).input_usage_scope == "opaque"
    assert get_model_capabilities(legacy).context_checkpoint_mode == "unavailable"
    legacy.capabilities = {"assistant_message_phase": "native"}
    assert get_model_capabilities(legacy) == LanguageModelCapabilities()
    legacy.capabilities = LanguageModelCapabilities(assistant_message_phase="native")
    assert get_model_capabilities(legacy).assistant_message_phase == "native"
    assert get_model_capabilities(legacy).context_checkpoint_mode == "unavailable"


@pytest.mark.parametrize("nonstream", [False, True])
def test_header_wait_is_cancellable(monkeypatch: pytest.MonkeyPatch, nonstream: bool) -> None:
    started, closed = threading.Event(), threading.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
        raise AssertionError("unreachable")

    class MockClient(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    class Cancelled(Exception):
        pass

    def cancel() -> None:
        if started.is_set():
            raise Cancelled()

    request = ModelRequest(messages=[], control=ModelCallControl(cancel_check=cancel))
    with pytest.raises(Cancelled):
        model = LLMClient(build_provider_spec(provider_id="deepseek", api_key="fixture"))
        if nonstream:
            model.generate(request)
        else:
            list(model.stream(request))
    assert closed.wait(1)


@pytest.mark.parametrize(
    "provider,model",
    [
        ("deepseek", "deepseek/deepseek-flash"),
        ("kimi", "kimi/kimi-k3"),
    ],
)
@pytest.mark.parametrize("entry", ["product", "memory_eval"])
def test_generate_responses_final_json(
    http_mock: Any, provider: str, model: str, entry: str
) -> None:
    requests = http_mock(
        [
            terminal(
                [
                    message("progress", "I will extract memory.", "commentary"),
                    message("final", '{"entries": []}', "final_answer"),
                ]
            )
        ]
    )
    spec = build_provider_spec(provider_id=provider, model_id=model, api_key="fixture")
    if entry == "memory_eval":
        from memory_eval.__main__ import _provider_spec

        from runtime_config import EnvSource

        spec = _provider_spec(
            model, EnvSource({"DEEPSEEK_API_KEY": "fixture", "KIMI_API_KEY": "fixture"})
        )
    client = LLMClient(spec)
    response = client.generate(ModelRequest(messages=[{"role": "user", "content": "extract"}]))
    assert json.loads(response.text) == {"entries": []}
    assert len(requests) == 1
    assert requests[0].url.path.endswith("/responses")
    assert json.loads(requests[0].content)["stream"] is False
    assert response.diagnostics and response.diagnostics.transport == "responses"
    assert response.diagnostics.provider_request_id == "req-1"


@pytest.mark.parametrize(
    "items",
    [
        [message("a", "thinking", "commentary")],
        [message("a", "one", "final_answer"), message("b", "two", "final_answer")],
        [message("a", "one"), message("b", "two")],
    ],
)
def test_generate_rejects_ambiguous_results(http_mock: Any, items: list[dict[str, Any]]) -> None:
    requests = http_mock([terminal(items)])
    client = LLMClient(build_provider_spec(provider_id="deepseek", api_key="fixture"))
    with pytest.raises(LLMIncompleteResponseError):
        client.complete([{"role": "user", "content": "hi"}])
    assert len(requests) == 1


def test_generate_accepts_unphased_result(http_mock: Any) -> None:
    http_mock([terminal([message("a", "plain JSON")])])
    client = LLMClient(
        build_provider_spec(provider_id="kimi", model_id="kimi/kimi-k3", api_key="fixture")
    )
    assert client.complete([{"role": "user", "content": "hi"}]) == "plain JSON"


def test_legacy_generate_and_stream_stay_chat(
    patch_completion: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    def complete(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if kwargs.get("stream"):
            return iter(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(content="legacy", tool_calls=None),
                                finish_reason="stop",
                            )
                        ],
                        usage=None,
                    )
                ]
            )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="direct"))], usage=None
        )

    patch_completion(complete)
    spec = build_provider_spec(provider_id="deepseek", api_key="fixture")
    client = LLMClient(replace(spec, responses=None))
    assert (
        client.generate(ModelRequest(messages=[{"role": "user", "content": "hi"}])).text == "direct"
    )
    assert client.complete([{"role": "user", "content": "hi"}]) == "direct"
    legacy = LLMClient(replace(spec, responses=None))
    text = [
        event
        for event in legacy.stream(ModelRequest(messages=[]))
        if isinstance(event, LLMTextDelta)
    ]
    assert text == [LLMTextDelta("legacy", phase=None)]
    assert len(calls) == 3


@pytest.mark.parametrize("after_output", [False, True])
def test_network_retry_boundary(monkeypatch: pytest.MonkeyPatch, after_output: bool) -> None:
    calls: list[int] = []

    class Stream:
        request_id = "req"
        request_witness = None

        def __iter__(self) -> Any:
            calls.append(1)
            if len(calls) == 1:
                if after_output:
                    yield from text_events()[:2]
                raise ConnectionError("fixture interruption")
            yield from text_events()

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "llm_providers.responses.stream.open_responses_stream", lambda *args: Stream()
    )
    client = LLMClient(
        build_provider_spec(provider_id="deepseek", api_key="fixture"),
        network_retry_backoff_seconds=0,
    )
    if after_output:
        with pytest.raises(LLMStreamInterruptedAfterOutputError):
            list(client.stream(ModelRequest(messages=[])))
        assert len(calls) == 1
    else:
        events = list(client.stream(ModelRequest(messages=[])))
        assert (
            len(calls) == 2 and sum(isinstance(event, LLMRetryScheduled) for event in events) == 1
        )
        done = events[-1]
        assert isinstance(done, LLMTurnDone) and done.diagnostics is not None
        assert done.diagnostics.cache_key_send_state == "unknown"
        assert isinstance(events[-1], LLMTurnDone)


def test_failed_event_maps_rate_limit_and_preserves_usage(http_mock: Any) -> None:
    http_mock(
        [
            terminal(
                [],
                "failed",
                error={"code": "rate_limit_exceeded", "message": "fixture"},
                usage={"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
            )
        ]
    )
    with pytest.raises(LLMRateLimitError) as error:
        list(
            LLMClient(build_provider_spec(provider_id="deepseek", api_key="fixture")).stream(
                ModelRequest(messages=[])
            )
        )
    assert error.value.usage.prompt_tokens == 10  # type: ignore[attr-defined]


def test_incomplete_item_keeps_terminal_usage(http_mock: Any) -> None:
    item = message("m1", "half", "commentary")
    http_mock(
        [
            added(item, 0),
            delta("m1", 0, "half"),
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {**item, "status": "incomplete"},
            },
            terminal(
                [item],
                "incomplete",
                incomplete_details={"reason": "max_output_tokens"},
                usage={"input_tokens": 10, "output_tokens": 4, "total_tokens": 14},
            ),
        ]
    )
    with pytest.raises(LLMIncompleteResponseError) as error:
        list(
            LLMClient(build_provider_spec(provider_id="deepseek", api_key="fixture")).stream(
                ModelRequest(messages=[])
            )
        )
    assert (
        error.value.stop_reason == "max_output_tokens"
        and error.value.usage
        and error.value.usage.total_tokens == 14
    )


def test_generator_close_releases_source(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = []

    class Stream:
        request_id = None
        request_witness = None

        def __iter__(self) -> Any:
            yield from text_events()

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(
        "llm_providers.responses.stream.open_responses_stream", lambda *args: Stream()
    )
    events = LLMClient(build_provider_spec(provider_id="deepseek", api_key="fixture")).stream(
        ModelRequest(messages=[])
    )
    next(events)
    events.close()  # type: ignore[attr-defined]
    assert closed == [True]


def test_reasoning_round_trip_remains_opaque() -> None:
    spec = build_provider_spec(provider_id="kimi", api_key="fixture", model_id="kimi/kimi-k3")
    reasoning = {
        "id": "rs1",
        "type": "reasoning",
        "status": "completed",
        "summary": [],
        "encrypted_content": "opaque-fixture",
    }
    item = message("m1", "answer")
    state = ResponsesState(spec)
    state.feed(terminal([reasoning, item]))
    done = state.finish(LLMResponseDiagnostics())
    assert done.assistant_turn and done.reasoning_state
    request = prepare_request(spec, [done.assistant_turn.to_openai_message()], None, {})
    assert request["input"][0] == reasoning
    assert "opaque-fixture" not in repr(done)


def test_completed_response_cannot_accept_an_incomplete_item() -> None:
    state = ResponsesState(ProviderSpec("fixture", "fixture"))
    item = message("m1", "partial")
    state.feed(added(item, 0))
    item["status"] = "incomplete"
    state.feed({"type": "response.output_item.done", "output_index": 0, "item": item})
    with pytest.raises(LLMProviderError, match="did not complete"):
        state.feed(terminal([item]))


def test_conflicting_reasoning_sources_are_rejected() -> None:
    with pytest.raises(LLMBadRequestError, match="conflicting reasoning"):
        prepare_request(
            build_provider_spec(provider_id="deepseek", api_key="fixture"),
            [],
            None,
            {"reasoning": {"effort": "low"}, "extra_body": {"reasoning": {"effort": "high"}}},
        )


@pytest.mark.parametrize(
    "entry",
    [
        {"role": "tool", "tool_call_id": "call1", "content": "result", "phase": "commentary"},
        {"role": "user", "content": "hello", "tool_call_id": "call1"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call1",
                    "type": "function",
                    "function": {
                        "name": "lookup",
                        "arguments": "{}",
                        "unknown": True,
                    },
                }
            ],
        },
    ],
)
def test_unrepresentable_message_fields_fail_closed(entry: dict[str, Any]) -> None:
    with pytest.raises(LLMBadRequestError):
        prepare_request(
            build_provider_spec(provider_id="deepseek", api_key="fixture"), [entry], None, {}
        )


def test_event_wait_cancellation_closes_http_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    started, closed = threading.Event(), threading.Event()

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            started.set()
            await asyncio.Event().wait()
            yield b""

        async def aclose(self) -> None:
            closed.set()

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Body(), headers={"content-type": "text/event-stream"})

    class MockClient(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    class Cancelled(Exception):
        pass

    def cancel() -> None:
        if started.is_set():
            raise Cancelled()

    with pytest.raises(Cancelled):
        list(
            LLMClient(build_provider_spec(provider_id="deepseek", api_key="fixture")).stream(
                ModelRequest(messages=[], control=ModelCallControl(cancel_check=cancel))
            )
        )
    assert closed.wait(1)
