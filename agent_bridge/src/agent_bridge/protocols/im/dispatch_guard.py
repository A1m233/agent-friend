"""Propagate revocable send checks through the QQ adapter, including fallback requests."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_checks: ContextVar[tuple[Callable[[], bool], ...]] = ContextVar("im_dispatch_checks", default=())
_storage_checks: ContextVar[tuple[Callable[[], bool], ...]] = ContextVar(
    "im_dispatch_storage", default=()
)


@contextmanager
def dispatch_guard(
    check: Callable[[], bool], *, storage_check: Callable[[], bool] | None = None
) -> Iterator[None]:
    token = _checks.set((*_checks.get(), check))
    storage = (
        _storage_checks.set((*_storage_checks.get(), storage_check)) if storage_check else None
    )
    try:
        yield
    finally:
        if storage is not None:
            _storage_checks.reset(storage)
        _checks.reset(token)


async def ready_to_send() -> bool:
    """Read potentially locked business ledgers off-loop, then recheck live ownership."""
    for check in _storage_checks.get():
        if not await asyncio.to_thread(check):
            return False
    return dispatch_allowed()


def dispatch_allowed() -> bool:
    """Each check must be repeatable. Failure to verify is never a send permit."""
    try:
        return all(check() for check in _checks.get())
    except Exception:
        logging.getLogger(__name__).warning("Cannot verify IM dispatch target", exc_info=True)
        return False
