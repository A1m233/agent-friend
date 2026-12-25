"""Exercise the frozen Responses client against a loopback-only WebSocket peer."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any
from unittest.mock import patch

from websockets.asyncio.server import ServerConnection, serve


def _roundtrip(base: str) -> None:
    from llm_providers.responses.session import ResponsesSession
    from llm_providers.spec import ProviderSpec, ResponsesRoute
    from llm_providers.transport_health import TransportHealth

    from llm_providers import LLMClient, LLMTurnDone, ModelCallControl, ModelRequest

    route = ResponsesRoute(
        "fixture", base, transport="auto", transport_key="doctor", health=TransportHealth()
    )
    spec = ProviderSpec(
        model="openai/fixture",
        provider_id="custom/doctor",
        api_base=base,
        api_key="fixture",
        responses=route,
        defaults={"timeout": 10},
        context_window=8192,
    )
    client = LLMClient(spec, network_retries=0, engine_overload_retries=0)
    session = ResponsesSession()
    messages: list[dict[str, Any]] = []
    try:
        for text, mode in (("first", "ws_full"), ("next", "ws_incremental")):
            run = session.begin_run()
            try:
                messages.append({"role": "user", "content": text})
                control = ModelCallControl(responses_run=run, allow_retries=False)
                events = list(client.stream(ModelRequest(messages=list(messages), control=control)))
                done = events[-1]
                if (
                    not isinstance(done, LLMTurnDone)
                    or done.diagnostics is None
                    or done.diagnostics.transport_mode != mode
                    or done.assistant_turn is None
                    or done.assistant_turn.content != "ok"
                ):
                    raise RuntimeError("unexpected frozen Responses transport or output")
                messages.extend(done.assistant_turn.to_openai_messages())
                run.commit()
            finally:
                run.finish()
    finally:
        session.close()


async def _exercise() -> dict[str, object]:
    connections: list[list[dict[str, Any]]] = []

    async def respond(socket: ServerConnection) -> None:
        frames: list[dict[str, Any]] = []
        connections.append(frames)
        async for raw in socket:
            frames.append(json.loads(raw))
            item = {
                "type": "message",
                "id": f"msg-{len(frames)}",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "ok", "annotations": []}],
            }
            response = {
                "id": f"resp-{len(frames)}",
                "object": "response",
                "status": "completed",
                "model": "fixture",
                "output": [item],
            }
            await socket.send(json.dumps({"type": "response.completed", "response": response}))

    async with serve(respond, "127.0.0.1", 0, close_timeout=2) as server:
        port = server.sockets[0].getsockname()[1]
        await asyncio.to_thread(_roundtrip, f"http://127.0.0.1:{port}/v1")

    if len(connections) != 1 or len(connections[0]) != 2:
        raise RuntimeError("frozen Responses connection was not reused")
    first, second = connections[0]
    for frame, text in ((first, "first"), (second, "next")):
        expected = {"type": "input_text", "text": text}
        if frame.get("type") != "response.create" or frame.get("input") != [
            {"type": "message", "role": "user", "content": [expected]}
        ]:
            raise RuntimeError("unexpected frozen Responses input")
    if "previous_response_id" in first or second.get("previous_response_id") != "resp-1":
        raise RuntimeError("frozen Responses continuation lost its baseline")
    return {"connections": 1, "frames": 2, "incremental": True}


def run_responses_websocket_smoke() -> dict[str, object]:
    # Also confine an unexpected HTTP fallback to the in-process fixture.
    with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
        return asyncio.run(_exercise())
