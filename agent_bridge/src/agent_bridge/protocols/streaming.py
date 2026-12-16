"""Own a single response consumer from before the headers to the last write."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import aclosing, closing

from agent.runtime import RunHandle
from fastapi.responses import StreamingResponse
from runtime_config.streaming import send_stream
from starlette.types import Receive, Scope, Send

_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


class BridgeStream(StreamingResponse):
    def __init__(
        self,
        body: AsyncGenerator[bytes, None],
        *,
        on_close: Callable[[], None],
        media_type: str = "text/event-stream",
        consumer_stall_seconds: Callable[[], float | None] | None = None,
    ) -> None:
        super().__init__(body, media_type=media_type, headers=_HEADERS)
        self._body = body
        self._on_close = on_close
        self._consumer_stall_seconds = consumer_stall_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with aclosing(self._body):
                await send_stream(
                    self.stream_response,
                    receive,
                    send,
                    route=getattr(scope.get("route"), "path", "bridge"),
                    consumer_stall_seconds=self._consumer_stall_seconds,
                )
        finally:
            # Closing an unstarted generator never runs its finally block.
            self._on_close()
        if self.background is not None:
            await self.background()


def run_stream_response(
    handle: RunHandle | None,
    chunks: Generator[bytes, None, None],
    *,
    media_type: str = "text/event-stream",
) -> StreamingResponse:
    if handle is None:
        # In compatibility hosts the generator runs Conversation itself.
        return StreamingResponse(chunks, media_type=media_type, headers=_HEADERS)

    async def frames() -> AsyncGenerator[bytes, None]:
        with closing(chunks):
            for chunk in chunks:
                # Polling encoders yield an internal empty marker while waiting
                # for output. Never send it or tie up a thread waiting on a run.
                if not chunk:
                    await handle.wait_readable()
                    continue
                yield chunk
                # A loopback send may never suspend, even for a full buffer.
                await asyncio.sleep(0)

    return BridgeStream(
        frames(),
        media_type=media_type,
        on_close=handle.abandon_consumer,
        consumer_stall_seconds=handle.consumer_stall_seconds,
    )
