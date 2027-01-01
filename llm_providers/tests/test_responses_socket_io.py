"""No external service: real loopback handshakes and synchronous stream ownership."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pytest
from llm_providers.call_observation import CallObservation, current_call
from llm_providers.cancellable_stream import CancellableAsyncStream, StreamIdleTimeoutExceeded
from llm_providers.request_witness import CacheKeyDelivery, witness_from_body
from llm_providers.responses.socket_io import (
    SocketChannel,
    SocketDisconnected,
    SocketHandshakeError,
    _endpoint,
)
from llm_providers.spec import ProviderSpec, ResponsesRoute
from llm_providers.timeouts import ModelTimeoutPolicy
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response
from websockets.sync.server import ServerConnection, serve

_PAYLOAD = b'{"type":"response.create","input":["private-content"]}'
_WITNESS = witness_from_body(
    _PAYLOAD, provider_id="fixture", transport="responses", transform_identity="test"
)
_COMPLETED = '{"type":"response.completed","response":{"id":"resp-first"}}'


def _spec(url: str) -> ProviderSpec:
    return ProviderSpec(
        model="openai/test", api_key="private-key", responses=ResponsesRoute("test", url)
    )


@contextmanager
def _server(
    handle: Callable[[ServerConnection], None],
    handshake: Callable[[ServerConnection, Request], Response | None] | None = None,
) -> Iterator[tuple[ProviderSpec, SocketChannel]]:
    with serve(handle, "127.0.0.1", 0, process_request=handshake) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        channel = SocketChannel()
        try:
            yield _spec(f"http://127.0.0.1:{server.socket.getsockname()[1]}/prefix/v1/"), channel
        finally:
            channel.close()
    thread.join(2)
    assert not thread.is_alive()


def _open(
    spec: ProviderSpec,
    channel: SocketChannel,
    payload: bytes = _PAYLOAD,
    policy: ModelTimeoutPolicy | None = None,
    check: Callable[[], None] | None = None,
) -> CancellableAsyncStream:
    return channel.open(
        spec, payload, _WITNESS, check, 5, policy or ModelTimeoutPolicy().capped(5, "test")
    )


def test_socket_reuse_text_redaction_and_accounting(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("WS_PROXY", "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    requests: list[Request] = []
    frames: list[str | bytes] = []
    cancelled = threading.Event()
    next_frame = '{"previous_response_id":"resp-first","input":["新增"]}'.encode()

    def handle(socket: ServerConnection) -> None:
        assert socket.request is not None
        requests.append(socket.request)
        for frame in socket:
            frames.append(frame)
            socket.send(_COMPLETED)
        cancelled.set()

    caplog.set_level(logging.DEBUG)
    # Only the client is subject to the provider's logging policy.
    caplog.set_level(logging.WARNING, logger="websockets.server")
    observation = CallObservation("conversation")
    token = current_call.set(observation)
    try:
        with _server(handle) as (spec, channel):
            assert not channel.connected()
            first = _open(spec, channel)
            assert first.request_witness is _WITNESS
            assert next(first) == json.loads(_COMPLETED)
            first.close()
            assert channel.connected()
            second = _open(spec, channel, next_frame)
            assert list(second) == [json.loads(_COMPLETED)]
            second.close()
            assert first._thread is second._thread
        assert not first._thread.is_alive()
        assert cancelled.wait(2)
        assert len(requests) == 1
        assert requests[0].path == "/prefix/v1/responses"
        assert requests[0].headers["Authorization"] == "Bearer private-key"
        assert frames == [_PAYLOAD.decode(), next_frame.decode()]
        assert observation.http_attempts == 0
        assert observation.websocket_handshakes == 1
        assert observation.websocket_frames == 2
        assert observation.websocket_frame_bytes == len(_PAYLOAD) + len(next_frame)
        assert "private-key" not in caplog.text
        assert "private-content" not in caplog.text
    finally:
        current_call.reset(token)


@pytest.mark.parametrize(
    "base, expected, proxy",
    [
        ("https://api.example/v1", "wss://api.example/v1/responses", True),
        ("http://localhost:1234", "ws://localhost:1234/responses", None),
        ("http://[::1]/v1/", "ws://[::1]/v1/responses", None),
    ],
)
def test_endpoint(base: str, expected: str, proxy: bool | None) -> None:
    assert _endpoint(_spec(base)) == (expected, proxy)


@pytest.mark.parametrize("status", [307, 426, 429])
def test_handshake_never_redirects_or_retries(status: int) -> None:
    requests: list[str] = []

    def reject(socket: ServerConnection, request: Request) -> Response:
        requests.append(request.path)
        response = socket.respond(status, "private-content")
        response.headers["Location"] = "/different"
        response.headers["Retry-After"] = "42"
        return response

    with _server(lambda _: None, reject) as (spec, channel):
        with pytest.raises(SocketHandshakeError) as failure:
            _open(spec, channel)
        assert failure.value.status_code == status
        assert failure.value.retry_after == 42
        assert not failure.value.timed_out
        assert "private-content" not in str(failure.value)
        assert requests == ["/prefix/v1/responses"]
        assert not channel.connected()


def test_socket_cancellation_invalidates_connection() -> None:
    cancel = threading.Event()
    ended = threading.Event()

    def check() -> None:
        if cancel.is_set():
            raise InterruptedError()

    def handle(socket: ServerConnection) -> None:
        socket.recv()
        socket.send('{"type":"response.created"}')
        try:
            socket.recv(timeout=3)
        except ConnectionClosed:
            ended.set()

    with _server(handle) as (spec, channel):
        stream = _open(spec, channel, check=check)
        assert next(stream)["type"] == "response.created"
        with pytest.raises(RuntimeError, match="Concurrent"):
            _open(spec, channel)
        cancel.set()
        with pytest.raises(InterruptedError):
            next(stream)
        assert ended.wait(2)
        assert not channel.connected()
        with pytest.raises(SocketHandshakeError) as failure:
            _open(spec, channel, b'{"previous_response_id":"stale"}')
        assert failure.value.stale


def test_abandoning_buffered_completion_does_not_release_socket_for_reuse() -> None:
    def handle(socket: ServerConnection) -> None:
        socket.recv()
        socket.send('{"type":"response.created"}')
        socket.send(_COMPLETED)
        list(socket)

    with _server(handle) as (spec, channel):
        stream = _open(spec, channel)
        assert stream._done.wait(3)
        assert next(stream)["type"] == "response.created"
        with pytest.raises(RuntimeError, match="Concurrent"):
            _open(spec, channel)
        stream.close()
        assert not channel.connected()
        assert not stream._thread.is_alive()


def test_cancel_handshake_before_send(monkeypatch: pytest.MonkeyPatch) -> None:
    waiting = threading.Event()
    released = threading.Event()

    async def stall(*args: object, **kwargs: object) -> None:
        waiting.set()
        try:
            await asyncio.sleep(10)
        finally:
            released.set()

    def check() -> None:
        if waiting.is_set():
            raise InterruptedError()

    monkeypatch.setattr(ClientConnection, "handshake", stall)
    with _server(lambda _: None) as (spec, channel):
        with pytest.raises(InterruptedError):
            _open(spec, channel, check=check)
        assert released.wait(1)
        assert not channel.connected()


@pytest.mark.parametrize("metadata", [False, True])
def test_heartbeat_does_not_extend_first_frame_or_idle_wait(metadata: bool) -> None:
    def handle(socket: ServerConnection) -> None:
        socket.recv()
        if metadata:
            socket.send('{"type":"response.created"}')
        try:
            for _ in range(200):
                socket.ping()
                socket.send('{"type":"heartbeat"}')
                time.sleep(0.01)
        except ConnectionClosed:
            return

    policy = ModelTimeoutPolicy(
        response_seconds=5 if metadata else 0.15,
        idle_seconds=0.15 if metadata else 5,
    )
    with _server(handle) as (spec, channel):
        stream = _open(spec, channel, policy=policy)
        if metadata:
            assert next(stream)["type"] == "response.created"
        with pytest.raises(StreamIdleTimeoutExceeded) as failure:
            next(stream)
        assert failure.value.stage == ("stream_idle" if metadata else "awaiting_response")
        assert not channel.connected()


def test_handshake_and_write_timeout_are_distinct(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stall(*args: object, **kwargs: object) -> None:
        await asyncio.sleep(10)

    def drain(socket: ServerConnection) -> None:
        list(socket)

    policy = ModelTimeoutPolicy(connect_seconds=0.5, write_seconds=0.05)
    observation = CallObservation("conversation", cache_key_delivery=CacheKeyDelivery())
    token = current_call.set(observation)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(ClientConnection, "handshake", stall)
            with _server(lambda _: None) as (spec, channel):
                with pytest.raises(SocketHandshakeError) as handshake:
                    _open(spec, channel, policy=policy)
                assert handshake.value.timed_out
        assert observation.cache_key_delivery is not None
        assert observation.cache_key_delivery.state == "not_sent"
        observation.cache_key_delivery = CacheKeyDelivery()
        monkeypatch.setattr(ClientConnection, "send", stall)
        with _server(drain) as (spec, channel):
            with pytest.raises(SocketDisconnected) as write:
                _open(spec, channel, policy=policy)
            assert write.value.timed_out
        assert observation.cache_key_delivery.state == "unknown"
    finally:
        current_call.reset(token)


@pytest.mark.parametrize("message", [b"binary", "private-content", "null", "{}"])
def test_unparseable_event_poisons_socket(message: bytes | str) -> None:
    def handle(socket: ServerConnection) -> None:
        socket.recv()
        socket.send(message)

    with _server(handle) as (spec, channel):
        stream = _open(spec, channel)
        with pytest.raises(SocketDisconnected) as failure:
            list(stream)
        stream.close()
        assert failure.value.protocol_error
        assert "private-content" not in str(failure.value)
        assert not channel.connected()


def test_terminal_error_frame_and_close_code_are_distinct() -> None:
    error = {"type": "error", "status": 400, "error": {"code": "previous_response_not_found"}}

    def rejected(socket: ServerConnection) -> None:
        socket.recv()
        socket.send(json.dumps(error))

    def interrupted(socket: ServerConnection) -> None:
        socket.recv()
        socket.close(code=1009, reason="private-content")

    with _server(rejected) as (spec, channel):
        assert list(_open(spec, channel)) == [error]
        assert not channel.connected()
    with _server(interrupted) as (spec, channel):
        with pytest.raises(SocketDisconnected) as failure:
            list(_open(spec, channel))
        assert failure.value.close_code == 1009
        assert "private-content" not in str(failure.value)
