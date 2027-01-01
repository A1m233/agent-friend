"""A single Responses socket, owned by one event loop across requests."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import threading
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal
from urllib.parse import urlsplit

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.protocol import State

from ..call_observation import current_call
from ..cancellable_stream import CancellableAsyncStream, StreamWorker
from ..error_normalization import _header_text, _parse_retry_after_seconds
from ..request_witness import ProviderRequestWitness
from ..spec import ProviderSpec
from ..timeouts import ModelTimeoutPolicy

# The library's debug logger can include Authorization and entire frames.
_WIRE_LOG = logging.Logger("responses.websocket", level=logging.CRITICAL + 1)
_WIRE_LOG.propagate = False
_TERMINAL = {
    "response.completed",
    "response.failed",
    "response.incomplete",
    "response.cancelled",
    "error",
}


class SocketHandshakeError(Exception):
    """No application message was sent. Don't expose URL, headers or response body."""

    def __init__(
        self,
        status_code: int | None = None,
        retry_after: float | None = None,
        *,
        stale: bool = False,
        timed_out: bool = False,
    ) -> None:
        super().__init__("Responses WebSocket unavailable before send")
        self.status_code = status_code
        self.retry_after = retry_after
        self.stale = stale
        self.timed_out = timed_out


class SocketDisconnected(ConnectionError):
    """The request may already have reached the provider."""

    def __init__(
        self,
        close_code: int | None = None,
        *,
        timed_out: bool = False,
        protocol_error: bool = False,
    ) -> None:
        super().__init__("Responses WebSocket interrupted")
        self.close_code = close_code
        self.timed_out = timed_out
        self.protocol_error = protocol_error


class _SingleEndpoint(connect):
    # websockets otherwise follows redirects with the same additional_headers.
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


def _endpoint(spec: ProviderSpec) -> tuple[str, Literal[True] | None]:
    assert spec.responses is not None
    url = urlsplit(spec.api_base or spec.responses.api_base)
    host = url.hostname
    if (
        not host
        or url.scheme not in ("http", "https")
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise SocketHandshakeError()
    scheme = "wss" if url.scheme == "https" else "ws"
    target = url._replace(scheme=scheme, path=url.path.rstrip("/") + "/responses")
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host.rstrip(".").lower() == "localhost"
    # Never send loopback credentials to an environment proxy. Remote URLs
    # use websockets' system proxy selection including NO_PROXY.
    return target.geturl(), None if local else True


class SocketChannel:
    """One physical connection. Only the caller can start a new channel with full input."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._ready = threading.Event()
        self._worker: StreamWorker | None = None
        self._stop: asyncio.Event
        self._socket: ClientConnection | None = None
        self._active: _SocketStream | None = None
        self._closed = False

    def _run(self) -> None:
        try:
            asyncio.run(self._serve())
        finally:
            # Never leave open() blocked if creating the loop failed.
            self._ready.set()

    async def _serve(self) -> None:
        self._stop = asyncio.Event()
        self._worker = StreamWorker(asyncio.get_running_loop(), threading.current_thread())
        self._ready.set()
        await self._stop.wait()
        await self._retire()

    async def _retire(self) -> None:
        socket, self._socket = self._socket, None
        if socket is not None:
            await socket.close()

    def connected(self) -> bool:
        socket = self._socket
        return not self._closed and socket is not None and socket.state is State.OPEN

    def open(
        self,
        spec: ProviderSpec,
        payload: bytes,
        witness: ProviderRequestWitness,
        cancel_check: Callable[[], None] | None,
        timeout_seconds: float,
        policy: ModelTimeoutPolicy,
        cache_key_in_frame: bool | None = None,
    ) -> CancellableAsyncStream:
        if cancel_check is not None:
            cancel_check()
        with self._guard:
            if self._closed:
                raise SocketHandshakeError(stale=True)
            if self._active is not None:
                raise RuntimeError("Concurrent requests on a Responses WebSocket")
            if self._worker is None:
                threading.Thread(
                    target=self._run, name="llm-responses-websocket", daemon=True
                ).start()
                self._ready.wait()
                if self._worker is None:
                    self._closed = True
                    raise SocketHandshakeError()
            elif not self.connected():
                # In particular, never redial here with previous_response_id.
                raise SocketHandshakeError(stale=True)
            stream = _SocketStream(
                _SocketSource(self, spec, payload, witness, policy, cache_key_in_frame),
                cancel_check or (lambda: None),
                timeout_seconds=timeout_seconds,
                timeout_policy=policy,
                worker=self._worker,
                opens_on_send=True,
            )
            self._active = stream
        try:
            stream.wait_until_open()
        except BaseException:
            stream.close()
            raise
        return stream

    def close(self) -> None:
        with self._guard:
            if self._closed:
                return
            self._closed = True
            active, self._active = self._active, None
        if active is not None:
            active.close()
        self._stop_worker()

    def _stop_worker(self) -> None:
        worker = self._worker
        if worker is not None and not worker.loop.is_closed():
            worker.loop.call_soon_threadsafe(self._stop.set)
            if threading.current_thread() is not worker.thread:
                worker.thread.join(timeout=1.0)


class _SocketStream(CancellableAsyncStream):
    # The producer can finish while the caller is still reading queued events.
    # Only a completion *read by the caller* releases the socket for reuse.
    _source: _SocketSource
    _consumed = False

    def __next__(self) -> Any:
        event = super().__next__()
        if event["type"] == "response.completed":
            self._consumed = True
            self.close()
        return event

    def close(self) -> None:
        super().close()
        channel = self._source.channel
        with channel._guard:
            if channel._active is not self:
                return
            channel._active = None
            if self._consumed:
                return
            channel._closed = True
        channel._stop_worker()


class _SocketSource:
    request_id: str | None = None

    def __init__(
        self,
        channel: SocketChannel,
        spec: ProviderSpec,
        payload: bytes,
        witness: ProviderRequestWitness,
        policy: ModelTimeoutPolicy,
        cache_key_in_frame: bool | None,
    ) -> None:
        self.channel = channel
        self.spec = spec
        self.payload = payload
        self.request_witness = witness
        self.policy = policy
        self.observation = current_call.get()
        self.delivery = self.observation.cache_key_delivery if self.observation else None
        self.cache_key_in_frame = cache_key_in_frame
        self.completed = False

    async def _connect(self) -> ClientConnection:
        try:
            url, proxy = _endpoint(self.spec)
            if "\r" in self.spec.api_key or "\n" in self.spec.api_key:
                raise SocketHandshakeError()
            if self.observation is not None:
                self.observation.websocket_handshake()
            return await _SingleEndpoint(
                url,
                additional_headers={"Authorization": f"Bearer {self.spec.api_key}"},
                open_timeout=self.policy.connect_seconds,
                close_timeout=0.5,
                proxy=proxy,
                logger=_WIRE_LOG,
                max_size=64 * 1024 * 1024,
            )
        except InvalidStatus as exc:
            retry_after = _parse_retry_after_seconds(
                _header_text(exc.response.headers, "retry-after")
            )
            raise SocketHandshakeError(exc.response.status_code, retry_after) from None
        except TimeoutError:
            raise SocketHandshakeError(timed_out=True) from None
        except Exception:
            raise SocketHandshakeError() from None

    async def open(self) -> AsyncIterator[dict[str, Any]]:
        if self.channel._socket is None:
            self.channel._socket = await self._connect()
        socket = self.channel._socket
        if socket.state is not State.OPEN:
            raise SocketHandshakeError(stale=True)
        if self.delivery is not None:
            self.delivery.state = "unknown"
        try:
            async with asyncio.timeout(self.policy.write_seconds):
                await socket.send(self.payload, text=True)
        except TimeoutError:
            raise SocketDisconnected(timed_out=True) from None
        except (ConnectionClosed, OSError):
            raise SocketDisconnected(socket.close_code) from None
        if self.delivery is not None:
            # The full logical witness describes history, not the incremental frame.
            self.delivery.confirmed(self.cache_key_in_frame)
        if self.observation is not None:
            self.observation.websocket_sent(len(self.payload))
        self.payload = b""
        return self._events(socket)

    async def _events(self, socket: ClientConnection) -> AsyncIterator[dict[str, Any]]:
        while True:
            try:
                frame = await socket.recv()
            except (ConnectionClosed, OSError):
                raise SocketDisconnected(socket.close_code) from None
            if not isinstance(frame, str):
                raise SocketDisconnected(protocol_error=True)
            try:
                event = json.loads(frame)
            except (ValueError, RecursionError):
                raise SocketDisconnected(protocol_error=True) from None
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise SocketDisconnected(protocol_error=True)
            kind = event["type"]
            if kind in {"ping", "heartbeat", "keepalive"}:
                continue
            self.completed = kind == "response.completed"
            yield event
            if kind in _TERMINAL:
                return

    async def close(self) -> None:
        if not self.completed:
            await self.channel._retire()
