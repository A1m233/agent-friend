"""Offline contract checks for full versus incremental Responses inputs."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict
from typing import Any

import httpx
import pytest
from llm_providers.responses.continuation import prepare_frame
from llm_providers.responses.request import prepare_request
from llm_providers.responses.stream import ResponsesState
from llm_providers.responses.transport import ResponsesSource
from llm_providers.spec import ProviderSpec, ResponsesRoute
from llm_providers.stream_events import LLMResponseDiagnostics

SPEC = ProviderSpec(
    model="openai/demo",
    api_key="fixture-key",
    provider_id="custom/fixture",
    product_model_id="custom/fixture/model",
    responses=ResponsesRoute("demo", "http://localhost/v1"),
    reasoning_replay_scope="conversation",
)
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_image",
            "description": "Read the test image.",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]
USER = {"role": "user", "content": "查看图片"}
REASONING = {
    "id": "reasoning-1",
    "type": "reasoning",
    "summary": [],
    "encrypted_content": "fixture-reasoning",
}
MESSAGE = {
    "type": "message",
    "id": "message-1",
    "role": "assistant",
    "status": "completed",
    "phase": "commentary",
    "content": [{"type": "output_text", "text": "先查看。", "annotations": [], "logprobs": []}],
}
CALL = {
    "id": "record-1",
    "type": "function_call",
    "call_id": "call-1",
    "name": "read_image",
    "arguments": '{ "n": 1 }',
    "status": "completed",
}


def _request(messages: list[dict[str, Any]]) -> dict[str, Any]:
    return prepare_request(
        SPEC,
        messages,
        TOOLS,
        {"reasoning_effort": "medium", "prompt_cache_key": "cache", "max_tokens": 123},
    )


def _response(items: list[dict[str, Any]], identity: str = "resp-1") -> dict[str, Any]:
    return {"id": identity, "status": "completed", "output": items}


def _assistant(response: dict[str, Any]) -> list[dict[str, Any]]:
    state = ResponsesState(SPEC)
    state.feed({"type": "response.completed", "response": response})
    turn = state.finish(LLMResponseDiagnostics()).assistant_turn
    assert turn is not None
    return turn.to_openai_messages()


def _tool_result(index: int, value: str) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": f"call-{index}",
        "content": [{"type": "image_url", "image_url": {"url": value}}],
    }


async def test_frame_retains_the_actual_full_http_witness(monkeypatch: pytest.MonkeyPatch) -> None:
    class MockClient(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200, text="data: [DONE]\n\n", headers={"content-type": "text/event-stream"}
                    )
                ),
                **kwargs,
            )

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)
    response = _response([REASONING, MESSAGE, CALL])
    checkpoint = prepare_frame(SPEC, _request([USER]), None).checkpoint(response)
    assert checkpoint
    request = _request([USER, *_assistant(response), _tool_result(1, "data:image/png;base64,AA==")])
    request["timeout"] = httpx.Timeout(30)
    source = ResponsesSource(SPEC, request)
    try:
        await source.open()
        assert source.request_witness
        frame = prepare_frame(SPEC, request, checkpoint)
        assert frame.witness == source.request_witness
        assert frame.incremental
        assert frame.witness.request_bytes > len(frame.payload)
        assert json.loads(frame.payload) == {
            **{k: v for k, v in request.items() if k not in ("stream", "timeout")},
            "type": "response.create",
            "previous_response_id": "resp-1",
            "input": request["input"][-1:],
        }
    finally:
        await source.close()


def test_three_user_turns_and_same_image_in_new_tool_results() -> None:
    history: list[dict[str, Any]] = [USER]
    frame = prepare_frame(SPEC, _request(history), None)
    assert not frame.incremental and "previous_response_id" not in json.loads(frame.payload)
    image = "data:image/jpeg;base64,unique-image-body"
    for index in range(1, 5):
        output: list[dict[str, Any]]
        if index <= 2:
            output = [{**CALL, "call_id": f"call-{index}"}]
            new = _tool_result(index, image)
        else:
            output = [{**MESSAGE, "phase": "final_answer"}]
            new = {"role": "user", "content": f"继续 {index}"}
        response = _response(output, f"resp-{index}")
        checkpoint = frame.checkpoint(response)
        assert checkpoint
        assert image not in json.dumps(asdict(checkpoint))
        assert "先查看" not in json.dumps(asdict(checkpoint), ensure_ascii=False)
        assert "fixture-key" not in repr(frame)
        assert image not in repr(frame)
        assert "resp-" not in repr(checkpoint)
        history.extend([*_assistant(response), new])
        request = _request(history)
        before = deepcopy(request)
        frame = prepare_frame(SPEC, request, checkpoint)
        assert request == before
        wire = json.loads(frame.payload)
        assert frame.incremental and frame.reason is None
        assert wire["previous_response_id"] == f"resp-{index}"
        assert wire["input"] == request["input"][-1:]
        assert frame.payload.count(image.encode()) == int(index <= 2)


def test_many_images_reconstruct_exact_history_and_trim_establishes_new_baseline() -> None:
    history: list[dict[str, Any]] = [USER]
    frame = prepare_frame(SPEC, _request(history), None)
    received = json.loads(frame.payload)["input"]
    for index, image_count in enumerate([22, 1, 0, 0, 0], 1):
        call = {**CALL, "call_id": f"call-{index}"}
        response = _response([call], f"resp-{index}")
        checkpoint = frame.checkpoint(response)
        history.extend(_assistant(response))
        received.append({k: v for k, v in call.items() if k not in {"id", "status"}})
        history.append(
            {
                "role": "tool",
                "tool_call_id": call["call_id"],
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,frame{index}-{n}"},
                    }
                    for n in range(image_count)
                ]
                or "text only",
            }
        )
        if index == 4:
            history[2]["content"] = "old frames removed"
        full = _request(history)
        frame = prepare_frame(SPEC, full, checkpoint)
        wire = json.loads(frame.payload)
        if index == 4:
            assert not frame.incremental and "previous_response_id" not in wire
            assert b"frame1-" not in frame.payload
            received = wire["input"]
        else:
            assert wire["previous_response_id"] == response["id"]
            assert frame.payload.count(b"data:image/") == image_count
            received.extend(wire["input"])
        assert received == full["input"]


@pytest.mark.parametrize(
    ("index", "change"),
    [
        (0, {"role": "developer"}),
        (1, {"encrypted_content": "changed"}),
        (2, {"phase": "final_answer"}),
        (3, {"arguments": '{"n":1}'}),
        (3, {"name": "another_tool"}),
        (3, {"call_id": "another_call"}),
    ],
)
def test_incompatible_history_preserves_full_input(index: int, change: dict[str, Any]) -> None:
    response = _response([REASONING, MESSAGE, CALL])
    checkpoint = prepare_frame(SPEC, _request([USER]), None).checkpoint(response)
    request = _request([USER, *_assistant(response), _tool_result(1, "new")])
    request["input"][index].update(change)
    frame = prepare_frame(SPEC, request, checkpoint)
    assert frame.reason == "history_changed"
    wire = json.loads(frame.payload)
    assert "previous_response_id" not in wire
    assert wire["input"] == request["input"]


@pytest.mark.parametrize(
    "output",
    [
        [MESSAGE, REASONING, CALL],
        [{**MESSAGE, "content": [{"type": "output_text", "text": s} for s in ("先", "查看。")]}],
    ],
)
def test_reordered_reasoning_or_merged_text_is_not_equivalent(output: list[dict[str, Any]]) -> None:
    response = _response(output)
    checkpoint = prepare_frame(SPEC, _request([USER]), None).checkpoint(response)
    request = _request([USER, *_assistant(response), USER])
    assert prepare_frame(SPEC, request, checkpoint).reason == "history_changed"


@pytest.mark.parametrize(
    "change",
    [
        {"tools": []},
        {"model": "other"},
        {"reasoning": {"effort": "high"}},
        {"max_output_tokens": 1},
        {"tool_choice": "none"},
        {"instructions": "changed"},
    ],
)
def test_envelope_changes_require_full_frame(change: dict[str, Any]) -> None:
    response = _response([MESSAGE])
    checkpoint = prepare_frame(SPEC, _request([USER]), None).checkpoint(response)
    request = _request([USER, *_assistant(response), USER])
    frame = prepare_frame(SPEC, {**request, **change}, checkpoint)
    assert frame.reason == "request_changed"
    assert "previous_response_id" not in json.loads(frame.payload)


def test_no_extension_and_untrusted_continuation_fields() -> None:
    response = _response([MESSAGE])
    checkpoint = prepare_frame(SPEC, _request([USER]), None).checkpoint(response)
    for req, reason in [
        (_request([USER]), "history_changed"),
        (_request([USER, *_assistant(response)]), "no_new_items"),
    ]:
        request = {**req, "previous_response_id": "wrong", "type": "other", "background": True}
        frame = prepare_frame(SPEC, request, checkpoint)
        assert not frame.incremental and frame.reason == reason
        assert json.loads(frame.payload) == {
            **{k: v for k, v in req.items() if k != "stream"},
            "type": "response.create",
        }


@pytest.mark.parametrize(
    "patch",
    [
        {"status": "incomplete"},
        {"id": ""},
        {"id": None},
        {"output": []},
        {"output": [MESSAGE, {"type": "unknown"}]},
        {"output": [{**CALL, "status": "in_progress"}]},
        {"output": [{**CALL, "unknown": "value"}]},
        {"output": [{**MESSAGE, "content": [{"type": "refusal", "refusal": "no"}]}]},
    ],
)
def test_no_checkpoint_when_output_cannot_be_verified(patch: dict[str, Any]) -> None:
    frame = prepare_frame(SPEC, _request([USER]), None)
    assert frame.checkpoint({**_response([MESSAGE]), **patch}) is None
