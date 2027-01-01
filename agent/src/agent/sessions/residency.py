"""Idle-only retention policy, independent of desktop transport and run scheduling."""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass
from threading import Lock, RLock
from time import monotonic


def retained_bytes(value: object) -> int:
    """Approximate owned Python data; functions, stores and locks are opaque."""
    from .cold_history import _Fields

    seen: set[int] = set()
    pending = [value]
    total = 0
    while pending:
        item = pending.pop()
        identity = id(item)
        if identity in seen:
            continue
        seen.add(identity)
        total += sys.getsizeof(item)
        if isinstance(item, dict):
            pending.extend(item.keys())
            # Count only resident fields. A cold event's public values() would
            # fault in the full record and defeat the purpose of this sweep.
            pending.extend(dict.values(item))
            if isinstance(item, _Fields):
                pending.extend((item.row, item.section, item.cold))
        elif isinstance(item, (tuple, list, set, frozenset)):
            pending.extend(item)
        elif is_dataclass(item) and not isinstance(item, type):
            attributes = getattr(item, "__dict__", None)
            if isinstance(attributes, dict):
                pending.append(attributes)
            else:
                pending.extend(getattr(item, field.name) for field in fields(item))
    return total


@dataclass
class _Idle:
    identity: int
    since: float
    revision: object
    size: int | None = None


class SessionResidency:
    def __init__(
        self,
        *,
        max_bytes: int = 256 * 1024**2,
        max_entries: int = 8,
        idle_seconds: float = 600,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._lock = RLock()
        self._sweep_lock = Lock()
        self._users: dict[str, dict[object, float | None]] = {}
        # Accounting must not keep a deleted or replaced runtime alive.
        self._idle: dict[str, _Idle] = {}
        self._max_bytes, self._max_entries = max_bytes, max_entries
        self._idle_seconds, self._clock = idle_seconds, clock

    @property
    def budget(self) -> int:
        return self._max_bytes

    @contextmanager
    def using(self, session_id: str, *, draft: bool = False) -> Iterator[None]:
        token = object()
        with self._lock:
            # Draft editors renew on real input, never on the transport's heartbeat.
            self._users.setdefault(session_id, {})[token] = self._clock() + 90 if draft else None
            self._idle.pop(session_id, None)
        try:
            yield
        finally:
            with self._lock:
                users = self._users.get(session_id)
                if users is not None:
                    users.pop(token, None)
                    if not users:
                        self._users.pop(session_id, None)

    def _candidates(
        self, residents: Mapping[str, object], revision: Callable[[object], object], now: float
    ) -> dict[str, _Idle]:
        with self._lock:
            for sid, users in tuple(self._users.items()):
                for token, deadline in tuple(users.items()):
                    if deadline is not None and deadline <= now:
                        del users[token]
                if not users:
                    del self._users[sid]
            pending: dict[str, _Idle] = {}
            for sid, state in residents.items():
                if sid in self._users:
                    continue
                previous = self._idle.get(sid)
                current = revision(state)
                if (
                    previous is None
                    or previous.identity != id(state)
                    or previous.revision != current
                ):
                    previous = _Idle(id(state), now, current)
                pending[sid] = previous
            self._idle = pending
            return pending.copy()

    def sweep(
        self,
        residents: Mapping[str, object],
        *,
        protected: Callable[[str], bool],
        size: Callable[[object], int],
        release: Callable[[str, object], bool],
        revision: Callable[[object], object] = lambda state: None,
        extra_bytes: int = 0,
        retire: Callable[[object], bool] = lambda _: False,
    ) -> tuple[str, ...]:
        """release must recheck backend activity under its mutation reservation."""
        released: list[str] = []
        with self._sweep_lock:
            now = self._clock()
            candidates = self._candidates(residents, revision, now)
            # Never block a real editor or voice user while walking a large
            # object graph. using() invalidates the candidate even on a short
            # connect/disconnect before this sweep reaches the release step.
            for sid, candidate in candidates.items():
                if protected(sid):
                    with self._lock:
                        self._idle.pop(sid, None)
                elif candidate.size is None:
                    candidate.size = size(residents[sid])
            with self._lock:
                remaining = self._idle.copy()
            total = extra_bytes + sum(item.size or 0 for item in remaining.values())
            count = len(remaining)
            for sid, idle in sorted(
                remaining.items(), key=lambda item: (not retire(residents[item[0]]), item[1].since)
            ):
                state = residents[sid]
                if (
                    total <= self._max_bytes
                    and count <= self._max_entries
                    and now - idle.since < self._idle_seconds
                    and not retire(state)
                ):
                    continue
                with self._lock:
                    if (
                        self._idle.pop(sid, None) is idle
                        and revision(state) == idle.revision
                        and release(sid, state)
                    ):
                        released.append(sid)
                total -= idle.size or 0
                count -= 1
        return tuple(released)
