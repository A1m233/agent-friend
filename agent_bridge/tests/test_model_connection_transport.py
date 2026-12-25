"""Exercise the model test button's three generation requests on loopback only."""

import asyncio
import json
from typing import Any
from uuid import UUID

import pytest
from agent_bridge.model_connections.inspection import probe
from aiohttp import web
from aiohttp.test_utils import TestServer as LocalServer
from llm_providers.connections import ConnectionDefinition, CustomModel


@pytest.mark.parametrize("case", ["ws_incremental", "http_fallback", "http", "expired"])
async def test_probe_reports_actual_tool_continuation_and_never_resends(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(var, "127.0.0.1")
    requests: list[dict[str, Any]] = []
    handshakes = 0
    closed = asyncio.Event()

    def reply(body: dict[str, Any]) -> dict[str, Any]:
        requests.append(body)
        index = len(requests)
        output: dict[str, Any]
        if index == 2:
            output = {
                "type": "function_call",
                "call_id": "call-1",
                "name": "connection_check",
                "arguments": "{}",
            }
        else:
            marker = "OK" if index == 1 else "connection-ok-121"
            output = {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": marker}],
            }
        return {
            "object": "response",
            "id": f"response-{index}",
            "model": "test-model",
            "created_at": 1,
            "status": "completed",
            "output": [{**output, "id": f"item-{index}", "status": "completed"}],
        }

    async def http(request: web.Request) -> web.Response:
        body = await request.json()
        response = reply(body)
        if not body["stream"]:
            return web.json_response(response)
        event = {"type": "response.completed", "response": response}
        return web.Response(
            text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n", content_type="text/event-stream"
        )

    async def websocket(request: web.Request) -> web.StreamResponse:
        nonlocal handshakes
        handshakes += 1
        if case == "http_fallback":
            return web.Response(status=426)
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for frame in socket:
            response = reply(json.loads(frame.data))
            if case == "expired" and len(requests) == 3:
                await socket.send_json(
                    {
                        "type": "error",
                        "status": 409,
                        "error": {"code": "previous_response_not_found", "message": "expired"},
                    }
                )
            else:
                await socket.send_json({"type": "response.completed", "response": response})
        closed.set()
        return socket

    app = web.Application()
    app.router.add_post("/v1/responses", http)
    app.router.add_get("/v1/responses", websocket)
    async with LocalServer(app, host="127.0.0.1") as server:
        connection = ConnectionDefinition(
            str(UUID(int=1)),
            "Local",
            str(server.make_url("/v1")),
            "responses",
            (CustomModel(str(UUID(int=2)), "test-model", 8192),),
            responses_transport="http" if case == "http" else "auto",
        )
        result = await asyncio.to_thread(probe, connection, "local")
        assert result["generation"]["status"] == "passed"
        assert result["tools"]["status"] == ("failed" if case == "expired" else "passed")
        assert result["transport"] == ("unverified" if case == "expired" else case)
        assert len(requests) == 3 and requests[0]["stream"] is False
        assert handshakes == (0 if case == "http" else 1)
        if case in ("ws_incremental", "expired"):
            await asyncio.wait_for(closed.wait(), timeout=3)
            assert requests[2]["previous_response_id"] == "response-2"
            assert requests[2]["input"] == [
                {"type": "function_call_output", "call_id": "call-1", "output": "connection-ok-121"}
            ]
        else:
            assert "previous_response_id" not in requests[2]
            assert [item["type"] for item in requests[2]["input"]] == [
                "message",
                "function_call",
                "function_call_output",
            ]
