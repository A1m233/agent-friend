"""Exercise the real model client against one loopback HTTP and WebSocket endpoint."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer as LocalServer
from llm_providers.errors import (
    LLMNetworkError,
    LLMTransientProviderError,
    ModelSamplingInterrupted,
)
from llm_providers.responses.session import ResponsesRun, ResponsesSession
from llm_providers.spec import ProviderSpec, ResponsesRoute
from llm_providers.stream_events import LLMTransportDiagnostic
from llm_providers.transport_health import TransportHealth

from llm_providers import (
    LLMClient,
    LLMStreamInterruptedAfterOutputError,
    LLMTurnDone,
    ModelCallControl,
    ModelRequest,
)

Item = dict[str, Any]
TOOLS = [{"type": "function", "function": {"name": "snapshot", "parameters": {"type": "object"}}}]


def _message(text: str) -> Item:
    return {
        "type": "message",
        "role": "assistant",
        "phase": "final_answer",
        "content": [{"type": "output_text", "text": text}],
    }


def _image(index: int) -> Item:
    data = base64.b64encode(bytes([index]) * 1024).decode()
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}


def _snapshot(call_id: str) -> Item:
    return {"type": "function_call", "name": "snapshot", "call_id": call_id, "arguments": "{}"}


@dataclass
class _Received:
    connection: int | None
    body: Item
    nbytes: int
    history: list[Item]

    @property
    def images(self) -> int:
        return json.dumps(self.body["input"]).count("data:image/")


class _Gateway:
    """Each open socket has its own transcript, independent of AF's projection code."""

    def __init__(self) -> None:
        self.base = ""
        self.health = TransportHealth()
        self.handshakes = 0
        self.socket: web.WebSocketResponse | None = None
        self.received: list[_Received] = []
        self.output: list[Item] = [_message("ok")]
        self.fault: Literal["reject", "drop", "expired", "cooldown", "hold"] | None = None
        self.holding = asyncio.Event()
        self.drop_http = False
        self.interrupted_events: list[Item] = []
        self.prelude: list[Item] = []

    def client(self, transport: Literal["auto", "http"] = "auto") -> LLMClient:
        route = ResponsesRoute(
            "model",
            self.base,
            transport=transport,
            transport_key="test",
            health=self.health,
        )
        return LLMClient(
            ProviderSpec(
                model="openai/model",
                api_key="local",
                provider_id="custom/fixture",
                product_model_id="custom/fixture/model",
                responses=route,
                reasoning_replay_scope="conversation",
                defaults={"timeout": 5},
            ),
            network_retry_backoff_seconds=0,
            engine_overload_retry_backoff_seconds=0,
        )

    def completed(self) -> Item:
        seq = len(self.received)
        items = [
            item
            if item["type"] == "reasoning"
            else dict(item, id=f"item-{seq}-{i}", status="completed")
            for i, item in enumerate(self.output)
        ]
        return {
            "type": "response.completed",
            "response": {
                "object": "response",
                "id": f"resp-{seq}",
                "model": "model",
                "created_at": 1,
                "status": "completed",
                "output": items,
            },
        }

    async def http(self, request: web.Request) -> web.Response:
        raw = await request.read()
        body = json.loads(raw)
        self.received.append(_Received(None, body, len(raw), body["input"]))
        if self.drop_http:
            assert request.transport is not None
            request.transport.abort()
            return web.Response()
        return web.Response(
            text=f"data: {json.dumps(self.completed())}\n\ndata: [DONE]\n\n",
            content_type="text/event-stream",
        )

    async def websocket(self, request: web.Request) -> web.StreamResponse:
        self.handshakes += 1
        conn = self.handshakes
        if self.fault == "reject":
            return web.Response(status=426)
        if self.fault == "cooldown":
            return web.Response(status=503, headers={"Retry-After": "3600"})
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.socket = ws
        history: list[Item] = []
        last_id = None
        async for msg in ws:
            body = json.loads(msg.data)
            # A proxy can append to the old transcript even for a frame without an ID.
            history = history + body["input"]
            self.received.append(_Received(conn, body, len(msg.data.encode()), history))
            if self.fault == "hold":
                self.fault = None
                self.holding.set()
                continue
            if self.interrupted_events:
                for event in self.interrupted_events:
                    await ws.send_json(event)
                self.interrupted_events = []
                await ws.close(code=1011)
                break
            if self.fault == "drop":
                self.fault = None
                transport = request.transport
                assert transport is not None
                transport.abort()
                break
            if self.fault == "expired" or body.get("previous_response_id") != last_id:
                self.fault = None
                await ws.send_json(
                    {
                        "type": "error",
                        "status": 409,
                        "error": {"code": "previous_response_not_found", "message": "expired"},
                    }
                )
                continue
            for extra in self.prelude:
                await ws.send_json(extra)
            event = self.completed()
            history = history + self.output
            last_id = event["response"]["id"]
            await ws.send_json(event)
        return ws


@pytest.fixture
async def gateway(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Gateway]:
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(name, "127.0.0.1")
    target = _Gateway()
    app = web.Application()
    app.router.add_get("/local/v1/responses", target.websocket)
    app.router.add_post("/local/v1/responses", target.http)
    async with LocalServer(app, host="127.0.0.1") as server:
        target.base = str(server.make_url("/local/v1"))
        yield target


@pytest.fixture
async def session(gateway: _Gateway) -> AsyncIterator[ResponsesSession]:
    owner = ResponsesSession()
    try:
        yield owner
    finally:
        await asyncio.to_thread(owner.close)


async def _ask(
    client: LLMClient,
    run: ResponsesRun,
    history: list[Item],
    *,
    commit: bool = True,
    cache_key: str | None = None,
) -> LLMTurnDone:
    request = ModelRequest(
        messages=history,
        tools=TOOLS,
        cache_key=cache_key,
        control=ModelCallControl(responses_run=run, retry_limit=1),
    )
    events = await asyncio.to_thread(lambda: list(client.stream(request)))
    (done,) = (event for event in events if isinstance(event, LLMTurnDone))
    assert done.assistant_turn is not None
    if commit:
        history.extend(done.assistant_turn.to_openai_messages())
        run.commit()
    return done


async def test_cache_key_survives_reconnect_restart_and_http_fallback(
    gateway: _Gateway, session: ResponsesSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="llm_providers")
    history: list[Item] = []
    internal_key = "private-session-214"

    async def turn(
        owner: ResponsesSession, transport: Literal["auto", "http"] = "auto"
    ) -> str | None:
        history.append({"role": "user", "content": "continue"})
        run = owner.begin_run()
        result = await _ask(gateway.client(transport), run, history, cache_key=internal_key)
        run.finish()
        assert result.diagnostics is not None
        assert result.diagnostics.cache_key_present is True
        assert result.diagnostics.cache_key_send_state == "sent_with_key"
        return result.diagnostics.transport_mode

    assert await turn(session) == "ws_full"
    assert await turn(session) == "ws_incremental"
    assert gateway.socket is not None
    await gateway.socket.close()
    assert await turn(session) == "ws_full"
    await asyncio.to_thread(session.close)

    restored = ResponsesSession()
    try:
        assert await turn(restored) == "ws_full"
        assert await turn(restored, "http") == "http"
        gateway.fault = "drop"
        assert await turn(restored) == "http_fallback"
    finally:
        await asyncio.to_thread(restored.close)

    keys = {r.body["prompt_cache_key"] for r in gateway.received}
    assert len(keys) == 1
    (key,) = keys
    assert key and internal_key not in key
    assert internal_key not in caplog.text and key not in caplog.text
    assert [r.connection for r in gateway.received] == [1, 1, 2, 3, None, 4, None]
    assert gateway.received[-1].history == gateway.received[-2].history

    fork = ResponsesSession()
    try:
        run = fork.begin_run()
        await _ask(gateway.client("http"), run, history, cache_key="fork-214")
        run.finish()
        assert gateway.received[-1].body["prompt_cache_key"] != key
    finally:
        await asyncio.to_thread(fork.close)


async def test_socket_send_does_not_claim_a_later_http_attempt_was_sent(
    gateway: _Gateway, session: ResponsesSession
) -> None:
    gateway.fault = "drop"
    gateway.drop_http = True
    diagnostics: list[LLMTransportDiagnostic] = []
    run = session.begin_run()
    request = ModelRequest(
        messages=[{"role": "user", "content": "continue"}],
        cache_key="private-session",
        control=ModelCallControl(
            responses_run=run, retry_limit=1, diagnostic_callback=diagnostics.append
        ),
    )
    with pytest.raises(LLMNetworkError) as caught:
        await asyncio.to_thread(lambda: list(gateway.client().stream(request)))
    run.finish()
    assert [item.connection for item in gateway.received] == [1, None]
    assert len({item.body["prompt_cache_key"] for item in gateway.received}) == 1
    failed = [item for item in diagnostics if item.phase == "request_failed"]
    assert [(item.attempt, item.transport_mode, item.cache_key_send_state) for item in failed] == [
        (1, "ws_full", "sent_with_key"),
        (2, "http_fallback", "unknown"),
    ]
    final = getattr(caught.value, "diagnostics", None)
    assert final is not None and final.cache_key_send_state == "unknown"


async def test_three_user_turns_reuse_committed_output_across_clients(
    gateway: _Gateway, session: ResponsesSession
) -> None:
    history: list[Item] = []
    baseline: list[Item] = []
    for index, text in enumerate(("第一张图", "请继续", "再看第一张图")):
        gateway.output = [
            {
                "type": "reasoning",
                "id": f"rs-{index}",
                "summary": [],
                "encrypted_content": "opaque",
            },
            _message(f"answer-{index}"),
        ]
        content: list[Item] = [{"type": "input_text", "text": text}]
        if index == 0:
            content.append({"type": "input_image", "image_url": _image(3)["image_url"]["url"]})
        history.append(
            {
                "role": "user",
                "content": [{"type": "text", "text": text}, _image(3)] if index == 0 else text,
            }
        )
        run = session.begin_run()
        # AF binds a new client to each execution of the same conversation.
        result = await _ask(gateway.client(), run, history)
        run.finish()
        received = gateway.received[-1]
        assert received.body["type"] == "response.create"
        assert "stream" not in received.body
        assert "timeout" not in received.body
        assert received.body["store"] is False
        user = {"type": "message", "role": "user", "content": content}
        assert received.body["input"] == [user]
        baseline.append(user)
        assert received.history == baseline
        baseline.extend(gateway.output)
        assert result.diagnostics is not None
        assert result.diagnostics.transport_mode == ("ws_incremental" if index else "ws_full")
        assert result.diagnostics.sent_bytes == received.nbytes
        assert result.diagnostics.cache_key_present is False
        assert result.diagnostics.cache_key_send_state == "sent_without_key"
    assert gateway.handshakes == 1
    assert [r.body.get("previous_response_id") for r in gateway.received] == [
        None,
        "resp-1",
        "resp-2",
    ]


@pytest.mark.parametrize(
    ("extra", "can_resume"),
    [
        ({"type": "response.metadata", "metadata": {"trace": "test"}}, True),
        ({"type": "codex.response.metadata", "metadata": {"conversation_id": "test"}}, True),
        ({"type": "codex.rate_limits", "rate_limits": {}}, True),
        ({"type": "responsesapi.websocket_timing", "timing_metrics": {"elapsed_ms": 17}}, True),
        ({"type": "responsesapi.websocket_timing", "timing_metrics": {}, "output": []}, False),
        ({"type": "responsesapi.websocket_timing", "timing_metrics": "unknown"}, False),
        ({"type": "responsesapi.websocket_timing"}, False),
        ({"type": "response.metadata", "item": {"type": "unknown"}}, False),
        ({"type": "response.new.delta", "delta": "unmapped"}, False),
    ],
)
async def test_metadata_and_unknown_output_have_different_continuation_effects(
    gateway: _Gateway, session: ResponsesSession, extra: Item, can_resume: bool
) -> None:
    gateway.prelude = [extra]
    history: list[Item] = []
    for i in range(3):
        history.append({"role": "user", "content": [_image(1)] if i == 0 else "read next row"})
        run = session.begin_run()
        await _ask(gateway.client(), run, history)
        run.finish()
    assert [r.images for r in gateway.received] == ([1, 0, 0] if can_resume else [1, 1, 1])
    assert gateway.handshakes == (1 if can_resume else 3)
    assert len(gateway.received[-1].history) == 5


async def test_completed_but_uncommitted_response_cannot_be_referenced(
    gateway: _Gateway, session: ResponsesSession
) -> None:
    history: list[Item] = [{"role": "user", "content": "start"}]
    run = session.begin_run()
    await _ask(gateway.client(), run, history, commit=False)
    await asyncio.to_thread(run.finish)
    # Even if the next projection happens to match, the last commit failed.
    history.extend(
        [
            {"role": "assistant", "content": "ok", "phase": "final_answer"},
            {"role": "user", "content": "continue"},
        ]
    )
    run = session.begin_run()
    await _ask(gateway.client(), run, history)
    run.finish()
    first, next_turn = gateway.received
    assert first.connection != next_turn.connection
    assert "previous_response_id" not in next_turn.body
    assert len(next_turn.body["input"]) == 3


async def test_tool_images_survive_incremental_input_without_resending_history(
    gateway: _Gateway, session: ResponsesSession
) -> None:
    async def play(transport: Literal["auto", "http"]) -> list[_Received]:
        start = len(gateway.received)
        client = gateway.client(transport)
        run = session.begin_run()
        history: list[Item] = [{"role": "user", "content": "read screenshots"}]
        for index, result in enumerate(([_image(i) for i in range(22)], [_image(0)], "ok", "end")):
            gateway.output = [_snapshot(f"call-{index}")]
            await _ask(client, run, history)
            history.append({"role": "tool", "tool_call_id": f"call-{index}", "content": result})
            if index == 1:
                history.append({"role": "user", "content": "also compare it with the first image"})
        gateway.output = [_message("done")]
        await _ask(client, run, history)
        run.finish()
        return gateway.received[start:]

    baseline = await play("http")
    continued = await play("auto")
    assert [r.images for r in baseline] == [0, 22, 23, 23, 23]
    assert [r.images for r in continued] == [0, 22, 1, 0, 0]
    assert [r.connection for r in continued] == [1] * 5
    assert [r.history for r in continued] == [r.history for r in baseline]
    assert all(r.body["tools"] == baseline[0].body["tools"] for r in continued)
    assert continued[-1].nbytes < baseline[-1].nbytes / 10


async def test_replacing_first_message_abandons_old_proxy_history(
    gateway: _Gateway, session: ResponsesSession
) -> None:
    client = gateway.client()
    run = session.begin_run()
    await _ask(client, run, [{"role": "user", "content": [_image(1)]}])
    run.finish()
    run = session.begin_run()
    edited: list[Item] = [{"role": "user", "content": "replacement"}]
    await _ask(client, run, edited)
    edited.append({"role": "user", "content": "follow up"})
    await _ask(client, run, edited)
    run.finish()
    assert [r.connection for r in gateway.received] == [1, 2, 2]
    _, replacement, final = gateway.received
    assert "previous_response_id" not in replacement.body
    assert replacement.history == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "replacement"}],
        }
    ]
    assert final.body["previous_response_id"] == "resp-2"


@pytest.mark.parametrize("cause", ["error", "response.failed", "idle_close"])
async def test_expired_response_or_idle_disconnect_rebuilds_once_then_continues(
    gateway: _Gateway, session: ResponsesSession, cause: str
) -> None:
    client = gateway.client()
    run = session.begin_run()
    history: list[Item] = [{"role": "user", "content": [_image(1)]}]
    await _ask(client, run, history)
    idle_close = cause == "idle_close"
    if idle_close:
        assert gateway.socket is not None
        await gateway.socket.close()
    elif cause == "response.failed":
        gateway.interrupted_events = [
            {"type": cause, "response": {"error": {"code": "previous_response_not_found"}}}
        ]
    else:
        gateway.fault = "expired"
    history.append({"role": "user", "content": "describe it"})
    recovery = await _ask(client, run, history)
    history.append({"role": "user", "content": "continue"})
    await _ask(client, run, history)
    run.finish()
    assert recovery.diagnostics is not None
    assert recovery.diagnostics.transport_mode == "ws_full"
    initial, *rejected, rebuilt, following = gateway.received
    assert [r.connection for r in rejected] == ([] if idle_close else [1])
    if rejected:
        assert rejected[0].images == 0
        assert rebuilt.history == rejected[0].history
    assert [initial.connection, rebuilt.connection, following.connection] == [1, 2, 2]
    assert [initial.images, rebuilt.images, following.images] == [1, 1, 0]
    assert rebuilt.history[:2] == [*initial.history, _message("ok")]
    assert len(rebuilt.history) == 3
    assert "previous_response_id" not in rebuilt.body
    assert following.body["previous_response_id"] == ("resp-2" if idle_close else "resp-3")


async def test_replaced_run_cancels_an_idle_request_without_replaying(
    gateway: _Gateway, session: ResponsesSession
) -> None:
    gateway.fault = "hold"
    old = session.begin_run()
    task = asyncio.create_task(_ask(gateway.client(), old, [{"role": "user", "content": "old"}]))
    await asyncio.wait_for(gateway.holding.wait(), 5)
    new = session.begin_run()
    with pytest.raises(ModelSamplingInterrupted):
        await asyncio.wait_for(task, 3)
    await _ask(gateway.client(), new, [{"role": "user", "content": "new"}])
    new.finish()
    first, second = gateway.received
    assert first.connection == 1 and second.connection == 2
    assert "previous_response_id" not in second.body
    assert "old" not in json.dumps(second.history)


async def test_handshake_retry_after_does_not_trigger_immediate_http(
    gateway: _Gateway, session: ResponsesSession
) -> None:
    gateway.fault = "cooldown"
    run = session.begin_run()
    with pytest.raises(LLMTransientProviderError) as caught:
        await _ask(gateway.client(), run, [{"role": "user", "content": "hello"}])
    run.finish()
    assert caught.value.retry_after_seconds == 3600
    diagnostics = getattr(caught.value, "diagnostics", None)
    assert diagnostics is not None and diagnostics.cache_key_send_state == "not_sent"
    assert gateway.handshakes == 1
    assert not gateway.received


@pytest.mark.parametrize("completed", [False, True])
async def test_interrupted_local_tool_proposal_is_not_committed_on_http_retry(
    gateway: _Gateway, session: ResponsesSession, completed: bool
) -> None:
    run = session.begin_run()
    history: list[Item] = [{"role": "user", "content": "start"}]
    gateway.output = [_snapshot("saved")]
    await _ask(gateway.client(), run, history)
    history.append({"role": "tool", "tool_call_id": "saved", "content": [_image(1)]})
    gateway.output = [_message("ok")]
    call = dict(_snapshot("stale"), id="fc-stale")
    gateway.interrupted_events = [
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": dict(call, arguments="", status="in_progress"),
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 0,
            "item_id": call["id"],
            "delta": "{",
        },
    ]
    if completed:
        gateway.interrupted_events.append(
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": dict(call, status="completed"),
            }
        )
    result = await _ask(gateway.client(), run, history)
    run.finish()
    initial, interrupted, retry = gateway.received
    assert interrupted.connection == 1 and retry.connection is None
    assert interrupted.history == retry.history
    assert retry.history[:2] == [*initial.history, _snapshot("saved")]
    assert retry.images == 1 and len(retry.history) == 3
    assert result.diagnostics is not None
    assert result.diagnostics.transport_mode == "http_fallback"
    assert result.assistant_turn is not None
    assert result.assistant_turn.content == "ok"
    assert result.assistant_turn.tool_calls == ()


@pytest.mark.parametrize("remote_action", [False, True])
async def test_visible_text_or_remote_action_blocks_default_replay(
    gateway: _Gateway, session: ResponsesSession, remote_action: bool
) -> None:
    gateway.interrupted_events = [
        {
            "type": "response.output_item.added" if remote_action else "response.output_item.done",
            "output_index": 0,
            "item": (
                {"type": "web_search_call", "id": "search", "status": "in_progress"}
                if remote_action
                else dict(_message("visible"), id="msg", status="completed")
            ),
        }
    ]
    run = session.begin_run()
    history: list[Item] = [{"role": "user", "content": "start"}]
    with pytest.raises(LLMStreamInterruptedAfterOutputError):
        await _ask(gateway.client(), run, history)
    run.finish()
    assert [r.connection for r in gateway.received] == [1]
    assert len(history) == 1


@pytest.mark.parametrize("failure", ["reject", "drop"])
async def test_first_failure_recovers_with_http_and_remembers_across_restart(
    gateway: _Gateway, tmp_path: Path, failure: Literal["reject", "drop"]
) -> None:
    path = tmp_path / "health.json"
    gateway.fault = failure
    for restart in (False, True):
        gateway.health = TransportHealth(path)
        session = ResponsesSession()
        try:
            run = session.begin_run()
            history: list[Item] = [{"role": "user", "content": "start"}]
            if not restart:
                gateway.output = [_snapshot("saved")]
            first = await _ask(gateway.client(), run, history)
            assert first.diagnostics is not None
            assert first.diagnostics.transport_mode == "http_fallback"
            if not restart:
                gateway.output = [_message("ok")]
                history.append({"role": "tool", "tool_call_id": "saved", "content": [_image(0)]})
                await _ask(gateway.client(), run, history)
                run.finish()
                run = session.begin_run()
                history.append({"role": "user", "content": "again"})
                await _ask(gateway.client(), run, history)
            run.finish()
        finally:
            await asyncio.to_thread(session.close)
    assert gateway.handshakes == 1
    http = [r for r in gateway.received if r.connection is None]
    assert len(gateway.received) == (5 if failure == "drop" else 4)
    assert [len(r.history) for r in http] == [1, 3, 5, 1]
    assert [r.images for r in http] == [0, 1, 1, 0]
    assert all("previous_response_id" not in r.body for r in http)
