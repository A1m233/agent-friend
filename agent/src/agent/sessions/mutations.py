"""Process-local serialization for a session's short read/modify/write operations."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import wraps
from threading import Lock, RLock
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakValueDictionary

from .errors import SessionWriterConflictError
from .events import Event
from .session import Session

if TYPE_CHECKING:
    from .store import SessionStore, SessionWriterLease

# The OS writer lease protects against other processes. The execution owner may
# also lend its resident state to several callbacks in this process.
_locks: WeakValueDictionary[str, RLock] = WeakValueDictionary()
_registry_lock = Lock()


@contextmanager
def serialized_session(session_id: str) -> Iterator[None]:
    with _registry_lock:
        lock = _locks.get(session_id)
        if lock is None:
            lock = RLock()
            _locks[session_id] = lock
    with lock:
        yield


def append_to_session(store: SessionStore, session: Session, records: Event | list[Event]) -> None:
    """Append to the resident view in exactly the order committed to the journal."""
    with serialized_session(session.session_id):
        if isinstance(records, Event):
            store.append_event(session.session_id, records)
            session.append(records)
        else:
            from .store import append_session_events

            append_session_events(store, session.session_id, records)
            for event in records:
                session.append(event)


def serialized_mutation[M: Callable[..., Any]](method: M) -> M:
    """Decorate a synchronous manager method whose first argument names its target."""

    @wraps(method)
    def locked(self: object, session_id: str, *args: Any, **kwargs: Any) -> Any:
        with serialized_session(session_id):
            return method(self, session_id, *args, **kwargs)

    return cast(M, locked)


def serialized_binding[M: Callable[..., Any]](method: M) -> M:
    @wraps(method)
    def bind(self: object, session: Session, *args: Any, **kwargs: Any) -> Any:
        with serialized_session(session.session_id):
            return method(self, session, *args, **kwargs)

    return cast(M, bind)


class ExecutionWriter:
    """Keep stale Conversation instances from borrowing a successor's lease."""

    def __init__(self, store: SessionStore, session_id: str, lease: SessionWriterLease) -> None:
        self._inner = store
        self._session_id = session_id
        self._lease = lease

    def __getattr__(self, name: str) -> Any:
        # Forward the underlying reader and optional execution cache capabilities.
        return getattr(self._inner, name)

    def _check_owner(self, session_id: str) -> None:
        if self._session_id != session_id:
            raise SessionWriterConflictError("写入目标与执行会话不一致")
        check = getattr(self._lease, "check_open", None)
        if callable(check):
            check()

    @serialized_mutation
    def append_event(self, session_id: str, event: Event) -> None:
        self._check_owner(session_id)
        self._inner.append_event(session_id, event)

    @serialized_mutation
    def append_events(self, session_id: str, events: list[Event]) -> None:
        from .store import append_session_events

        self._check_owner(session_id)
        append_session_events(self._inner, session_id, events)
