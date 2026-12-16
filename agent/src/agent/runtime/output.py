"""One bounded primary stream. End of production never needs a free data slot."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import suppress

from .cancellation import CancellationToken


class RunOutput:
    def __init__(self, capacity: int, *, attached: bool) -> None:
        if capacity < 1:
            raise ValueError("event queue capacity must be positive")
        self._capacity = capacity
        self._attached = attached
        self._closed = False
        self._items: deque[object] = deque()
        self._blocked_since: float | None = None
        self._condition = threading.Condition()
        self._reader: asyncio.Future[None] | None = None

    def _wake_locked(self) -> None:
        self._condition.notify_all()
        reader, self._reader = self._reader, None
        if reader is not None:

            def wake() -> None:
                if not reader.done():
                    reader.set_result(None)

            # The owning HTTP event loop may already have exited.
            with suppress(RuntimeError):
                reader.get_loop().call_soon_threadsafe(wake)

    async def wait_readable(self) -> None:
        with self._condition:
            if self._items or self._closed or not self._attached:
                return
            if self._reader is not None:
                raise RuntimeError("a run has only one primary reader")
            reader = asyncio.get_running_loop().create_future()
            self._reader = reader
        try:
            await reader
        finally:
            with self._condition:
                if self._reader is reader:
                    self._reader = None

    def stall_seconds(self) -> float | None:
        with self._condition:
            if self._blocked_since is None:
                return None
            return time.monotonic() - self._blocked_since

    def emit(self, event: object, token: CancellationToken, timeout: float) -> None:
        while True:
            # RunControl can service receipts here. Never do that under a buffer lock.
            token.raise_if_cancelled()
            with self._condition:
                if self._closed or not self._attached:
                    return
                if len(self._items) < self._capacity:
                    if not self._items:
                        self._blocked_since = time.monotonic()
                    self._items.append(event)
                    self._wake_locked()
                    return
                self._condition.wait(timeout)

    def read(self, *, block: bool) -> Iterator[object | None]:
        while True:
            with self._condition:
                if block:
                    self._condition.wait_for(
                        lambda: self._items or self._closed or not self._attached
                    )
                if self._items:
                    event = self._items.popleft()
                    self._blocked_since = time.monotonic() if self._items else None
                    self._condition.notify_all()
                elif self._closed or not self._attached:
                    return
                else:
                    event = None
            yield event

    def wake_writer(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._wake_locked()

    def detach(self) -> bool:
        with self._condition:
            if not self._attached:
                return False
            self._attached = False
            self._items.clear()
            self._blocked_since = None
            self._wake_locked()
            return True
