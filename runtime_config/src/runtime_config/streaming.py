"""Shared connection limits for the local HTTP services. Standard library only."""

from __future__ import annotations

import asyncio
import logging
from asyncio import sleep
from collections.abc import Awaitable, Callable, Coroutine, MutableMapping
from time import monotonic
from typing import Any

logger = logging.getLogger(__name__)

# A bound on one stalled write or unconsumed backlog, never a turn deadline.
STREAM_STALL_SECONDS = 30.0

type _Message = MutableMapping[str, Any]
type _Send = Callable[[_Message], Awaitable[None]]


async def send_stream(
    stream_response: Callable[[_Send], Coroutine[Any, Any, None]],
    receive: Callable[[], Awaitable[_Message]],
    send: _Send,
    *,
    route: str,
    consumer_stall_seconds: Callable[[], float | None] | None = None,
) -> None:
    """Watch disconnects even while waiting for content, including on ASGI 2.4."""
    stage = ""
    first_body = True
    progress_at = monotonic()

    async def write(message: _Message) -> None:
        nonlocal stage, first_body, progress_at
        if message["type"] == "http.response.start":
            stage = "headers"
        elif not message.get("more_body"):
            stage = "end"
        else:
            stage = "first_frame" if first_body else "body"
            first_body = False
        progress_at = monotonic()
        await send(message)
        progress_at = monotonic()
        stage = ""

    async def disconnect() -> None:
        while (await receive())["type"] != "http.disconnect":
            pass

    async def watch_progress() -> None:
        # One timer per response. A new chunk gets the full write allowance,
        # even if data accumulated while its predecessor was on the wire.
        remaining = STREAM_STALL_SECONDS
        while True:
            await sleep(remaining)
            elapsed = monotonic() - progress_at
            if not stage:
                backlog = consumer_stall_seconds() if consumer_stall_seconds else None
                if backlog is None:
                    remaining = STREAM_STALL_SECONDS
                    continue
                elapsed = min(elapsed, backlog)
            remaining = STREAM_STALL_SECONDS - elapsed
            if remaining <= 0:
                logger.warning(
                    "stream_closed route=%s reason=no_progress stage=%s seconds=%.3f",
                    route,
                    stage or "consumption",
                    elapsed,
                )
                # Leave the response incomplete so a client cannot mistake
                # the interrupted stream for a successfully finished request.
                raise TimeoutError("stream stalled")

    writer = asyncio.create_task(stream_response(write))
    reader = asyncio.create_task(disconnect())
    watchdog = asyncio.create_task(watch_progress())
    tasks = (writer, reader, watchdog)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
