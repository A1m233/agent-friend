"""Coordinate a short update reservation across the gateway and Bridge threads."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

INTERACTION_GRACE_SECONDS = 600


class IMUpdateGuard:
    """Never hold this lock over storage, network I/O or an await."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.owner: str | None = None
        self.invalidated = False
        self.in_flight = 0
        self.last_interaction: float | None = None

    def arrival(self, *, human: bool) -> None:
        with self.lock:
            if self.owner is not None:
                self.invalidated = True
            if human:
                self.last_interaction = time.monotonic()

    @contextmanager
    def activity(self) -> Iterator[None]:
        """A control or send may outlive its originating request."""
        with self.lock:
            if self.owner is not None:
                self.invalidated = True
            self.in_flight += 1
        try:
            yield
        finally:
            with self.lock:
                self.in_flight -= 1

    def recent(self) -> bool:
        return (
            self.last_interaction is not None
            and time.monotonic() - self.last_interaction < INTERACTION_GRACE_SECONDS
        )
