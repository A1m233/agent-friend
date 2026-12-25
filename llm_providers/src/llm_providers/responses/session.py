"""In-process continuation ownership, separate from durable conversation history."""

from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import TYPE_CHECKING

from ..errors import ModelSamplingInterrupted
from ..transport_health import TransportAttempt, TransportHealth
from .continuation import Checkpoint

if TYPE_CHECKING:
    from .socket_io import SocketChannel


@dataclass(slots=True, repr=False)
class Continuation:
    channel: SocketChannel
    identity: bytes
    checkpoint: Checkpoint


class ResponsesSession:
    """One conversation owns at most one committed connection, never a global pool."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._active: ResponsesRun | None = None
        self._ready: Continuation | None = None
        self._closed = False
        self.local_health = TransportHealth()

    def begin_run(self) -> ResponsesRun:
        with self._lock:
            if self._closed:
                raise ModelSamplingInterrupted("responses session closed")
            if self._active is not None:
                self._active.finish()
            self._active = ResponsesRun(self)
            return self._active

    def reset(self) -> None:
        """A rewrite invalidates the socket even if the next request has no response ID."""
        with self._lock:
            if self._active is not None:
                self._active.discard()
            if self._ready is not None:
                self._ready.channel.close()
                self._ready = None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self.reset()
            if self._active is not None:
                self._active.finish()


class ResponsesRun:
    """A turn may reuse a socket. Its HTTP fallback and pending output are private."""

    def __init__(self, session: ResponsesSession) -> None:
        self.session = session
        self.http_reason: str | None = None
        self.next_http: str | None = None
        self._confirmation: tuple[bytes, TransportAttempt] | None = None
        self._pending: Continuation | None = None
        self._generation = 0

    def _check(self, generation: int) -> None:
        if self.session._active is not self or self._generation != generation:
            raise ModelSamplingInterrupted("obsolete responses attempt")

    def check_current(self, generation: int) -> None:
        """Also poll ownership while waiting for a handshake or an idle stream."""
        with self.session._lock:
            self._check(generation)

    def checkout(self) -> tuple[int, Continuation | None]:
        with self.session._lock:
            self._check(self._generation)
            self.discard()
            ready, self.session._ready = self.session._ready, None
            return self._generation, ready

    def stage(self, generation: int, candidate: Continuation) -> None:
        with self.session._lock:
            self._check(generation)
            self._pending = candidate

    def commit(self) -> None:
        """Called only after the owner has successfully published the assistant output."""
        with self.session._lock:
            if self.session._active is self and self._pending is not None:
                self.session._ready, self._pending = self._pending, None

    def discard(self) -> None:
        with self.session._lock:
            self._generation += 1
            if self._pending is not None:
                self._pending.channel.close()
                self._pending = None

    def bypass(self) -> None:
        """Invalidate a previous custom connection when switching to a different protocol."""
        with self.session._lock:
            self._check(self._generation)
            self.session.reset()

    def fallback(
        self, generation: int, identity: bytes, reason: str, attempt: TransportAttempt
    ) -> None:
        with self.session._lock:
            self._check(generation)
            self.http_reason = reason
            self._confirmation = identity, attempt

    def confirm_http(self, generation: int, identity: bytes) -> None:
        with self.session._lock:
            self._check(generation)
            if self._confirmation is not None:
                target, attempt = self._confirmation
                self._confirmation = None
                if target == identity:
                    attempt.http_success()
                else:
                    attempt.cancel()

    def finish(self, *, retain: bool = True) -> None:
        with self.session._lock:
            self.discard()
            if self._confirmation is not None:
                self._confirmation[1].cancel()
                self._confirmation = None
            if self.session._active is self:
                self.session._active = None
                if not retain:
                    self.session.reset()
