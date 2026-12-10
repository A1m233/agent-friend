"""Bounded, offline Chat Completions peer for the installed workspace qualification."""

from __future__ import annotations

import json
import os
import secrets
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .desktop_counter import MATCH, counter_names

LIMIT = 64
TOOLS = {"host": "host_process_start", "exec": "exec_command", "python": "exec_command"}
TITLE = "AF191 loopback"


def _content(message: dict[str, Any]) -> str | None:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list) and len(content) == 1:
        part = content[0]
        if isinstance(part, dict) and part.get("type") == "text":
            return part.get("text")
    return None


def _offered(tools: Any, name: str) -> bool:
    if not isinstance(tools, list):
        return False
    matches = [
        tool["function"]
        for tool in tools
        if isinstance(tool, dict)
        and tool.get("type") == "function"
        and isinstance(tool.get("function"), dict)
        and tool["function"].get("name") == name
    ]
    if len(matches) != 1:
        return False
    try:
        schema = matches[0]["parameters"]
        props = schema["properties"]
        argv = props["argv"]
        if (
            schema["type"] != "object"
            or argv["type"] != "array"
            or argv["items"]["type"] != "string"
            or not isinstance(props["mode"]["enum"], list)
            or "buffered" not in props["mode"]["enum"]
            or props["timeout_seconds"]["type"] != "number"
        ):
            return False
        if name == TOOLS["host"]:
            return "access" not in props
        access = props["access"]["properties"]
        return (
            isinstance(access["filesystem"]["enum"], list)
            and "read_write" in access["filesystem"]["enum"]
            and isinstance(access["network"]["enum"], list)
            and "disabled" in access["network"]["enum"]
        )
    except (KeyError, TypeError):
        return False


class Scenario:
    """At most one dispatch per exact user phase, even across shell restarts."""

    def __init__(self, nonce: str, cmd: Path, ready: Callable[[str, bool], bool]):
        self.counters = counter_names(nonce)
        self.model = "af191-" + nonce
        self.key = secrets.token_hex(24)
        self.ready = ready
        self.prompts = {
            f"{kind}_{phase}": f"AF191 {nonce} {kind} {phase}"
            for phase in ("first", "retry")
            for kind in ("host", "exec")
        }
        self.prompts["python_healthy"] = f"AF191 {nonce} python healthy"
        self.calls = {}
        for phase in self.prompts:
            kind = phase.split("_")[0]
            name = self.counters[kind]
            args: dict[str, Any] = {
                "argv": [
                    str(cmd),
                    "/D",
                    "/C",
                    f"if exist {name} (echo {MATCH}>>{name}) else (exit /b 3)",
                ],
                "mode": "buffered",
                "timeout_seconds": 20,
            }
            if kind == "python":
                args["argv"] = [
                    "python",
                    "-I",
                    "-B",
                    "-c",
                    "import os\n"
                    "import pypdf\n"
                    f"with os.fdopen(os.open('{name}', os.O_WRONLY | os.O_APPEND), 'ab') as out:\n"
                    f"    out.write(b'{MATCH}\\n')\n"
                    f"print('{MATCH}')",
                ]
            if kind != "host":
                args["access"] = {"filesystem": "read_write", "network": "disabled"}
            self.calls[phase] = {
                "id": f"call_{nonce}_{phase}",
                "type": "function",
                "function": {
                    "name": TOOLS[kind],
                    "arguments": json.dumps(args, separators=(",", ":")),
                },
            }
        self.lock = threading.Lock()
        self.issued: set[str] = set()
        self.settled: set[str] = set()
        self.events: list[dict[str, Any]] = []
        self.requests = 0

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "requests": self.requests,
                "limit": LIMIT,
                "issued": sorted(self.issued),
                "settled": sorted(self.settled),
                "events": list(self.events),
            }

    def respond(self, request: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        with self.lock:
            if self.requests >= LIMIT:
                return "limit", None
            self.requests += 1
            messages = request.get("messages")
            if (
                not isinstance(messages, list)
                or not messages
                or not all(isinstance(m, dict) for m in messages)
            ):
                return "invalid", None
            event, call = self._select(messages, request)
            self.events.append(
                {
                    "event": event,
                    "messageCount": len(messages),
                    "stream": request.get("stream") is True,
                }
            )
            return event, call

    def _select(
        self, messages: list[dict[str, Any]], request: dict[str, Any]
    ) -> tuple[str, dict[str, Any] | None]:
        # The assembler may append ordinary system context after the user's work item.
        end = len(messages)
        while end and messages[end - 1].get("role") == "system":
            tail = messages[end - 1]
            if any(
                k in tail for k in ("tool_calls", "tool_call_id", "function_call")
            ) or not isinstance(_content(tail), str):
                return "suppressed", None
            end -= 1
        user = next((m for m in reversed(messages[:end]) if m.get("role") == "user"), {})
        phase = next((p for p, prompt in self.prompts.items() if _content(user) == prompt), None)
        if not phase or request.get("stream") is not True or request.get("model") != self.model:
            return "auxiliary", None
        last = messages[end - 1]
        call = self.calls[phase]
        kind, action = phase.split("_")
        if (
            last.get("role") == "tool"
            and phase in self.issued
            and last.get("tool_call_id") == call["id"]
        ):
            previous = messages[end - 2]
            try:
                (observed,) = previous["tool_calls"]
                if (
                    previous.get("role") == "assistant"
                    and observed["id"] == call["id"]
                    and observed["function"]["name"] == TOOLS[kind]
                    and json.loads(observed["function"]["arguments"])
                    == json.loads(call["function"]["arguments"])
                ):
                    self.settled.add(phase)
                    return phase + "_result", None
            except (TypeError, KeyError, ValueError):
                pass
        if (
            last is not user
            or phase in self.issued
            or not _offered(request.get("tools"), TOOLS[kind])
            or (action == "retry" and not {"host_first", "exec_first"} <= self.settled)
            or (kind == "python" and not {"host_retry", "exec_retry"} <= self.settled)
            or not self.ready(kind, action != "first")
        ):
            return "suppressed", None
        self.issued.add(phase)
        return phase + "_issued", call


class _LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = False

    def server_bind(self) -> None:
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Never let raw prompts, tokens or HTTP headers escape through a traceback.
        pass


@contextmanager
def serve(scenario: Scenario) -> Iterator[int]:
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args: Any) -> None:
            pass

        def _send(self, code: int, data: Any, media: str = "application/json") -> None:
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", media)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _allowed(self, path: str) -> bool:
            if (
                self.path != path
                or self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}"
            ):
                self._send(404, {})
                return False
            if not secrets.compare_digest(
                self.headers.get("Authorization", ""), "Bearer " + scenario.key
            ):
                self._send(401, {})
                return False
            return True

        def do_GET(self) -> None:
            if self._allowed("/v1/models"):
                self._send(
                    200,
                    {
                        "object": "list",
                        "data": [{"id": scenario.model, "object": "model", "owned_by": "fixture"}],
                    },
                )

        def do_POST(self) -> None:
            if not self._allowed("/v1/chat/completions"):
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 4 * 1024 * 1024 or self.headers.get("Transfer-Encoding"):
                    raise ValueError
                request = json.loads(self.rfile.read(size))
                if not isinstance(request, dict) or request.get("model") != scenario.model:
                    raise ValueError
            except (ValueError, RecursionError):
                self._send(400, {})
                return
            event, call = scenario.respond(request)
            if event in {"limit", "invalid"}:
                self._send(429 if event == "limit" else 400, {})
                return
            common = {
                "id": "chatcmpl-" + secrets.token_hex(9),
                "created": int(time.time()),
                "model": scenario.model,
            }
            message: dict[str, Any] = {"role": "assistant", "content": "OK"}
            if request.get("stream") is not True:
                self._send(
                    200,
                    {
                        **common,
                        "object": "chat.completion",
                        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                    },
                )
                return
            if call:
                message = {"role": "assistant", "tool_calls": [{"index": 0, **call}]}
            chunks = [
                {
                    "object": "chat.completion.chunk",
                    **common,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": stop}],
                }
                for delta, stop in ((message, None), ({}, "tool_calls" if call else "stop"))
            ]
            body = (
                "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks)
                + "data: [DONE]\n\n"
            )
            self._send(200, body.encode(), "text/event-stream; charset=utf-8")

    with _LocalServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()
