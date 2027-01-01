"""Bounded speculative execution reads. No Conversation, hooks or tool recovery."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Event, RLock, Timer
from time import monotonic

from .business_index import admission
from .query import CancelCheck
from .residency import retained_bytes
from .session import Session
from .store import SessionWriterLease


class PreparationCancelled(Exception):
    pass


@dataclass
class _Entry:
    cancelled: Event = field(default_factory=Event)
    state: str = "preparing"
    session: Session | None = None
    lease: SessionWriterLease | None = None
    touched: float = field(default_factory=monotonic)
    expiry: Timer | None = None
    owners: dict[str | None, float] = field(default_factory=dict)
    estimated_bytes: int | None = None


@dataclass
class AppendWriter:
    session: Session | None
    lease: SessionWriterLease | None
    reacquired: bool = False


class ExecutionPreparation:
    """One speculative worker; retain at most one prepared cold session for 60s."""

    def __init__(
        self,
        loader: Callable[[str, CancelCheck], Session],
        acquire: Callable[[str], SessionWriterLease],
        current: Callable[[Session], bool],
        *,
        resident: Callable[[str], bool] = lambda _: False,
    ) -> None:
        self._loader, self._acquire, self._current = loader, acquire, current
        self._resident = resident
        self._lock = RLock()
        self._entries: dict[str, _Entry] = {}
        self._foreground: dict[str, int] = {}
        self._direct_reads: dict[str, int] = {}
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-prepare")
        self._closed = False
        self._running = False
        self._pending: tuple[str, _Entry] | None = None

    def _discard(self, sid: str) -> None:
        entry = self._entries.pop(sid, None)
        if entry is not None:
            entry.cancelled.set()
            if entry.expiry is not None:
                entry.expiry.cancel()
                # Timer.args points back to the entry. Don't leave the entire
                # loaded session waiting for cycle collection after handoff.
                entry.expiry = None
            entry.session = None
            if entry.lease is not None:
                lease, entry.lease = entry.lease, None
                lease.release()

    def cancel(self, sid: str) -> None:
        with self._lock:
            self._discard(sid)

    def release_owner(self, sid: str, owner_id: str | None) -> str:
        """Only release this view's request. A delayed close can name an older view."""
        with self._lock:
            entry = self._entries.get(sid)
            if entry is not None and owner_id in entry.owners:
                del entry.owners[owner_id]
                if entry.owners:
                    entry.touched = max(entry.owners.values())
                else:
                    self._discard(sid)
            return self.status(sid)

    def reading_execution(self, sid: str) -> bool:
        """Observe ongoing reads without invoking lease or file checks under this lock."""
        with self._lock:
            entry = self._entries.get(sid)
            return (
                sid in self._foreground
                or sid in self._direct_reads
                or (entry is not None and entry.state == "preparing")
            )

    @contextmanager
    def direct_read(self, sid: str) -> Iterator[None]:
        """Defer startup work without claiming input admission or a writer lease."""
        with self._lock:
            self._discard(sid)
            self._direct_reads[sid] = self._direct_reads.get(sid, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                self._direct_reads[sid] -= 1
                if not self._direct_reads[sid]:
                    del self._direct_reads[sid]

    @contextmanager
    def foreground(self, sid: str) -> Iterator[None]:
        """Suppress speculative reloads across receipts, binding and any input-driven retries."""
        with self._lock:
            entry = self._entries.get(sid)
            if entry is not None and entry.state != "ready" and sid not in self._foreground:
                # Never wait for a speculative reader. A completed read retains
                # its lease for writer_for_append and acquire_for_execution.
                self._discard(sid)
            self._foreground[sid] = self._foreground.get(sid, 0) + 1
        try:
            with admission.submitting(sid):
                yield
        finally:
            with self._lock:
                self._foreground[sid] -= 1
                if not self._foreground[sid]:
                    del self._foreground[sid]

    def acquire_for_mutation(self, sid: str) -> SessionWriterLease:
        """Hand the foreground writer a lease without loading an execution session."""
        with self._lock:
            self._discard(sid)
            return self._acquire(sid)

    def _current_entry(self, sid: str) -> _Entry | None:
        entry = self._entries.get(sid)
        if entry is None:
            return None
        if (entry.state != "preparing" and monotonic() - entry.touched >= 60) or (
            entry.session is not None and not self._current(entry.session)
        ):
            self._discard(sid)
            return None
        return entry

    def status(self, sid: str) -> str:
        with self._lock:
            # Check residency inside the same lock as foreground exit and
            # request admission. A late poll must not race publication.
            if self._resident(sid):
                return "ready"
            entry = self._current_entry(sid)
            if entry is not None:
                return entry.state
            return "preparing" if sid in self._foreground else "idle"

    def request(self, sid: str, *, owner_id: str | None = None) -> str:
        with self._lock:
            if self._closed:
                return "failed"
            state = self.status(sid)
            if state in {"preparing", "ready"}:
                entry = self._entries.get(sid)
                if entry is not None:
                    # A window lost without a DELETE cannot ride another
                    # window's renewals indefinitely. Polls never renew.
                    now = monotonic()
                    for owner, touched in tuple(entry.owners.items()):
                        if now - touched >= 60:
                            del entry.owners[owner]
                    entry.owners[owner_id] = entry.touched = now
                return state
            for previous in tuple(self._entries):
                self._discard(previous)
            entry = _Entry(owners={owner_id: monotonic()})
            self._entries[sid] = entry
            self._pending = (sid, entry)
            if not self._running:
                self._running = True
                self._executor.submit(self._drain)
            return "preparing"

    def trim(self, budget: int) -> int:
        """Account for the single speculative slot without holding up a real send."""
        with self._lock:
            if not self._entries:
                return 0
            sid, entry = next(iter(self._entries.items()))
            session = entry.session
            if session is None:
                return 0
            estimate = entry.estimated_bytes
            touched = entry.touched
            version = session.loaded_source_version
        if estimate is None:
            estimate = retained_bytes(session)
        with self._lock:
            if (
                self._entries.get(sid) is not entry
                or entry.session is not session
                or entry.touched != touched
                or session.loaded_source_version != version
            ):
                return 0
            entry.estimated_bytes = estimate
            if estimate > budget and sid not in self._foreground:
                self._discard(sid)
                return 0
            return estimate

    def _drain(self) -> None:
        while True:
            with self._lock:
                pending, self._pending = self._pending, None
                if pending is None:
                    self._running = False
                    return
            self._load(*pending)

    def _load(self, sid: str, entry: _Entry) -> None:
        next_yield = monotonic() + 0.005

        def check() -> None:
            nonlocal next_yield
            if entry.cancelled.is_set():
                raise PreparationCancelled()
            # Speculative parsing must leave CPU/GIL time for foreground reads.
            # This is only the background path; a real send has no such throttle.
            if monotonic() >= next_yield:
                if entry.cancelled.wait(0.005):
                    raise PreparationCancelled()
                next_yield = monotonic() + 0.005

        lease = None
        try:
            with self._lock:
                check()
                # Publish the lease before a foreground claimant can cancel this entry.
                lease = self._acquire(sid)
                entry.lease = lease
            with admission.preparing(sid):
                session = self._loader(sid, check)
            check()
            with self._lock:
                check()
                self._ready(sid, entry, session, lease)
                lease = None
        except Exception:
            with self._lock:
                entry.state = "failed"
        finally:
            if lease is not None:
                with self._lock:
                    if entry.lease is lease:
                        lease.release()
                        entry.lease = None

    def peek(self, sid: str) -> Session | None:
        with self._lock:
            entry = self._current_entry(sid)
            return entry.session if entry is not None and entry.state == "ready" else None

    def _ready(
        self, sid: str, entry: _Entry, session: Session, lease: SessionWriterLease | None
    ) -> None:
        entry.session, entry.lease, entry.state = session, lease, "ready"
        entry.estimated_bytes = None
        if entry.expiry is None:
            # Start the initial lifetime after loading. A later speculative
            # handoff for an unrelated receipt must not extend this lifetime.
            entry.touched = monotonic()
            entry.owners = dict.fromkeys(entry.owners, entry.touched)
            entry.expiry = Timer(60, self._expire, args=(sid, entry))
            entry.expiry.daemon = True
            entry.expiry.start()

    @contextmanager
    def writer_for_append(self, sid: str) -> Iterator[AppendWriter]:
        """Claim the writer, returning a successfully advanced snapshot to its previous slot."""
        reservation = None
        with self._lock:
            session = self.peek(sid)
            if session is not None:
                reservation = self._entries[sid]
                lease = reservation.lease
                writer = AppendWriter(
                    session, lease if lease is not None else self._acquire(sid), lease is None
                )
                # Cancellation and expiry can remove this slot while the foreground
                # writes. Only the borrower owns the lease during the append.
                reservation.session = reservation.lease = None
                reservation.state = "preparing"
            else:
                # Make finishing the speculative load and taking the foreground lease
                # compete under the same lock. An unfinished loader is cancelled.
                writer = AppendWriter(None, self.acquire_for_mutation(sid))
        completed = False
        try:
            yield writer
            completed = True
        finally:
            with self._lock:
                if (
                    reservation is None
                    and completed
                    and writer.session is not None
                    and writer.session.loaded_source_version is not None
                    and writer.lease is not None
                    and not self._closed
                    and not self._entries
                ):
                    # A cold model change already paid for verification. Use the
                    # same bounded slot, but release the writer between actions.
                    entry = _Entry()
                    self._entries[sid] = entry
                    self._ready(sid, entry, writer.session, None)
                elif reservation is not None and self._entries.get(sid) is reservation:
                    if (
                        completed
                        and writer.session is not None
                        and writer.session.loaded_source_version is not None
                        and writer.lease is not None
                    ):
                        # A later peek rechecks this exact committed version.
                        if writer.reacquired:
                            self._ready(sid, reservation, writer.session, None)
                        else:
                            self._ready(sid, reservation, writer.session, writer.lease)
                            writer.lease = None
                    else:
                        self._discard(sid)
                if writer.lease is not None:
                    writer.lease.release()

    def _expire(self, sid: str, entry: _Entry) -> None:
        with self._lock:
            if self._entries.get(sid) is entry:
                remaining = 60 - (monotonic() - entry.touched)
                if remaining <= 0:
                    self._discard(sid)
                else:
                    entry.expiry = Timer(remaining, self._expire, args=(sid, entry))
                    entry.expiry.daemon = True
                    entry.expiry.start()

    def acquire_for_execution(self, session: Session) -> tuple[SessionWriterLease, bool]:
        """Claim the writer and report whether this exact snapshot was loaded under it."""
        sid = session.session_id
        with self._lock:
            entry = self._current_entry(sid)
            if (
                entry is not None
                and entry.state == "ready"
                and entry.session is session
                and entry.lease is not None
            ):
                lease, entry.lease = entry.lease, None
                self._discard(sid)
                return lease, True
            # A preload may have started after the foreground read. Cancel it and
            # acquire the OS lock before another local worker can claim it.
            self._discard(sid)
            return self._acquire(sid), False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending = None
            for sid in tuple(self._entries):
                self._discard(sid)
        self._executor.shutdown(wait=True, cancel_futures=True)
