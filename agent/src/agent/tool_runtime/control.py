"""Cooperative cancellation shared by the tool executor and long-running tools."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

TOOL_INVOCATION_CONTROL_ARG = "__agent_friend_tool_invocation_control"
RECOVERY_WAIT_SECONDS = 480.0


class ToolInvocationCancelled(Exception):
    """Internal cooperative stop, never a failed evidence source fallback."""


class ToolInvocationControl:
    """Bind the owning run's stop check to one tool, including its approval waits."""

    _current: ContextVar[ToolInvocationControl | None] = ContextVar("tool_control", default=None)

    def __init__(self, check_run: Callable[[], None] | None = None) -> None:
        self._check_run = check_run
        self._lock = threading.Lock()
        self._cancelled = threading.Event()
        self._reason = "cancelled"
        self._callbacks: dict[str, Callable[[str], None]] = {}
        self._recovery_wait_seconds = 0.0

    @contextmanager
    def bind(self) -> Iterator[None]:
        token = self._current.set(self)
        try:
            yield
        finally:
            self._current.reset(token)

    @classmethod
    def current(cls) -> ToolInvocationControl | None:
        return cls._current.get()

    def reserve_recovery_wait(self) -> None:
        """Host-only, one bounded allowance; never reset on repeated recovery."""
        with self._lock:
            self._recovery_wait_seconds = RECOVERY_WAIT_SECONDS

    @property
    def recovery_wait_seconds(self) -> float:
        with self._lock:
            return self._recovery_wait_seconds

    def check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise ToolInvocationCancelled(self._reason)
        if self._check_run is not None:
            try:
                self._check_run()
            except Exception as exc:
                # Keep tool cleanup on its existing cooperative-cancellation path.
                raise ToolInvocationCancelled("run_cancelled") from exc

    def add_cancel_callback(self, callback: Callable[[str], None]) -> str:
        token = uuid4().hex
        with self._lock:
            if not self._cancelled.is_set():
                self._callbacks[token] = callback
                return token
            reason = self._reason
        callback(reason)
        return token

    def remove_cancel_callback(self, token: str) -> None:
        with self._lock:
            self._callbacks.pop(token, None)

    def cancel(self, reason: str) -> None:
        with self._lock:
            if self._cancelled.is_set():
                return
            self._reason = reason
            self._cancelled.set()
            callbacks = tuple(self._callbacks.values())
            self._callbacks.clear()
        for callback in callbacks:
            try:
                callback(reason)
            except Exception:
                continue
