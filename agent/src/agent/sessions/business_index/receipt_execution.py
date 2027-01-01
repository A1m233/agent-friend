"""An optional foreground execution consumer of an ongoing physical receipt read.

Receipt admission never waits for this consumer. In particular, reaching the
end of admission does not end the execution stream: only a verified foreground
claim can supply its remaining receipts and authorize publication at EOF.
"""

from __future__ import annotations

import os
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from sys import getsizeof
from threading import BoundedSemaphore, Condition, Lock, Thread
from threading import Event as Signal
from time import monotonic

from .. import edit_journal
from ..cold_history import needs_row_digest
from ..context_publication import committed_context_events
from ..events import Event
from ..execution_cache.receipts import ReceiptSuffixes
from ..execution_cache.revision import revision
from ..execution_loading import load_execution_session
from ..query import CancelCheck, check_cancel
from ..session import Session
from ..store_types import SessionReadState, SourceVersion, version_of

_MAX_ROWS = 4096
_MAX_BYTES = 64 * 1024 * 1024
_IDLE_SECONDS = 60.0
_Prime = Callable[[Iterator[Event], SessionReadState, CancelCheck], Iterator[Event]]
_Row = tuple[Event, int, int, str | None]


class _Discarded(Exception):
    pass


def _cost(row: _Row) -> int:
    # Commit ID and witness arrays may be much larger than their on-disk
    # deltas. Count expanded reference arrays, not shared strings or objects.
    # The limit is a queue budget, not a bound on the interpreter's RSS.
    size = row[2]
    if row[0].type == "rollout_commit":
        payload = row[0].payload
        ids = payload.get("active_event_uuids")
        if isinstance(ids, list):
            size += getsizeof(ids)
        witness = payload.get("final_wire_witness")
        if isinstance(witness, dict):
            size += sum(getsizeof(v) for v in witness.values() if isinstance(v, list))
    return size


class SharedRead:
    def __init__(self, sid: str, path: Path, version: SourceVersion) -> None:
        self.sid, self.path, self.version = sid, path, version
        self._condition = Condition()
        self._done = Signal()
        self._rows: deque[_Row] = deque()
        self._bytes = self._offered = self._offered_bytes = self._end = 0
        self._peak_rows = self._peak_bytes = self._overflow_offset = 0
        self._deadline = monotonic() + _IDLE_SECONDS
        self._status = "reading"
        self._sealed: SessionReadState | None = None
        self._anchor = ""
        self._result: tuple[Session, SessionReadState] | None = None

    @property
    def stats(self) -> dict[str, str | int]:
        with self._condition:
            return {
                "status": self._status,
                "offered": self._offered,
                "offered_bytes": self._offered_bytes,
                "peak_rows": self._peak_rows,
                "peak_bytes": self._peak_bytes,
                "overflow_offset": self._overflow_offset,
            }

    def discard(self, reason: str = "discarded") -> None:
        with self._condition:
            if self._status in ("reading", "sealed", "claimed"):
                self._status = reason
                self._rows.clear()
                self._result = None
                self._condition.notify_all()

    def offer(self, event: Event, state: SessionReadState) -> None:
        """Borrow an immutable physical row, never the producer's mutable cursor."""
        with self._condition:
            if self._status != "reading":
                return
            row = (event, state.record_offset, state.record_size, state.record_sha256)
            cost = _cost(row)
            if (
                state.source_version != self.version
                or row[1] < self._end
                or row[2] <= 0
                or row[1] + row[2] > self.version[2]
                or (not self._offered and (event.type != "session_meta" or event.uuid != self.sid))
            ):
                self.discard("source_changed")
                return
            if len(self._rows) >= _MAX_ROWS or self._bytes + cost > _MAX_BYTES:
                self._overflow_offset = row[1]
                self.discard("overflow")
                return
            self._end = row[1] + row[2]
            self._rows.append(row)
            self._bytes += cost
            self._offered += 1
            self._offered_bytes += row[2]
            self._peak_rows = max(self._peak_rows, len(self._rows))
            self._peak_bytes = max(self._peak_bytes, self._bytes)
            self._deadline = monotonic() + _IDLE_SECONDS
            self._condition.notify()

    def seal(self, state: SessionReadState, anchor: str) -> None:
        with self._condition:
            if self._status != "reading":
                return
            if (
                not self._offered
                or state.source_version != self.version
                or self._offered != state.physical_event_count
                or state.diagnostics.parse_error_count
                or state.diagnostics.unhandled_tail_corruption
            ):
                self.discard("incomplete")
                return
            self._anchor = anchor
            self._sealed = replace(state)
            self._status = "sealed"
            self._deadline = monotonic() + _IDLE_SECONDS
            self._condition.notify()

    def _check(self) -> None:
        if self._status == "claimed":
            return
        if self._status not in ("reading", "sealed"):
            raise _Discarded
        if monotonic() >= self._deadline:
            self.discard("expired")
            raise _Discarded

    def _physical(self, state: SessionReadState) -> Iterator[Event]:
        state.source_version = self.version
        while True:
            with self._condition:
                self._check()
                if self._rows:
                    row = self._rows.popleft()
                    self._bytes -= _cost(row)
                elif self._status == "claimed":
                    final = self._sealed
                    assert final is not None
                    state.source_version = final.source_version
                    state.diagnostics = final.diagnostics
                    state.physical_event_count = final.physical_event_count
                    state.checkpoint_start = final.checkpoint_start
                    state.checkpoint_end = final.checkpoint_end
                    state.checkpoint_row = final.checkpoint_row
                    state.checkpoint_parent = final.checkpoint_parent
                    state.last_commit = final.last_commit
                    return
                else:
                    self._condition.wait(max(0.0, self._deadline - monotonic()))
                    continue
            event, state.record_offset, state.record_size, state.record_sha256 = row
            yield event

    def _committed(self, state: SessionReadState) -> Iterator[Event]:
        count = 0
        for event in committed_context_events(self._physical(state)):
            count += 1
            yield event
        state.event_count = count

    def run(self, prime: _Prime, capacity: BoundedSemaphore) -> None:
        state = SessionReadState()

        def read(current: SessionReadState) -> Iterator[Event]:
            nonlocal state
            state = current
            return prime(self._committed(current), current, self._check)

        try:
            session = load_execution_session(read, cancel_check=self._check, source_path=self.path)
            with self._condition:
                if (
                    self._status == "claimed"
                    and state.event_count
                    and session.session_id == self.sid
                ):
                    self._result = session, state
                else:
                    self.discard("incomplete")
        except Exception:
            # The authoritative foreground reader will surface journal errors.
            self.discard("failed")
        finally:
            capacity.release()
            self._done.set()

    def _verify(self, version: SourceVersion, receipts: ReceiptSuffixes) -> tuple[str, list[_Row]]:
        if edit_journal.pending_path(self.path).exists() or version_of(self.path.stat()) != version:
            raise _Discarded
        rows: list[_Row] = []
        with self.path.open("rb") as source:
            if version_of(os.fstat(source.fileno())) != version:
                raise _Discarded
            end = self.version[2]
            prefix = revision(source, version, end)
            if prefix.anchor != self._anchor:
                raise _Discarded
            if version == self.version:
                return prefix.token, rows
            suffix = receipts.get(self.sid, version)
            if suffix is None or suffix.before != self.version:
                raise _Discarded
            source.seek(end)
            data = source.read(suffix.size)
            for event, line in zip(
                suffix.decode(data), data.splitlines(keepends=True), strict=True
            ):
                digest = (
                    sha256(line).hexdigest() if needs_row_digest(event.type, len(line)) else None
                )
                rows.append((event, end, len(line), digest))
                end += len(line)
            if end != version[2]:
                raise _Discarded
            return revision(source, version, end).token, rows

    def take(
        self, version: SourceVersion, receipts: ReceiptSuffixes, cancel_check: CancelCheck
    ) -> tuple[Session, SessionReadState] | None:
        if self._status != "sealed":
            return None
        try:
            token, rows = self._verify(version, receipts)
        except Exception:
            self.discard("source_changed")
            return None
        check_cancel(cancel_check)
        with self._condition:
            if self._status != "sealed" or self._sealed is None or monotonic() >= self._deadline:
                return None
            self._sealed.source_version = version
            self._sealed.physical_event_count += len(rows)
            if self._sealed.checkpoint_end:
                self._sealed.checkpoint_row += len(rows)
            self._rows.extend(rows)
            self._bytes += sum(map(_cost, rows))
            self._status = "claimed"
            self._condition.notify()
        while not self._done.wait(0.02):
            check_cancel(cancel_check)
            if self._status != "claimed":
                return None
        check_cancel(cancel_check)
        try:
            if token != self._verify(version, receipts)[0]:
                raise _Discarded
        except Exception:
            self.discard("source_changed")
            return None
        with self._condition:
            if not self._result or self._result[1].source_version != version:
                return None
            session, state = self._result
            self._result = None
            session.execution_snapshot_digest = token
            self._status = "taken"
            return session, state


class ReceiptExecution:
    """At most one live optional worker per store, even during rapid switching."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._capacity = BoundedSemaphore(1)
        self._slot: SharedRead | None = None
        self._taking: SharedRead | None = None

    @property
    def stats(self) -> dict[str, str | int]:
        with self._lock:
            return self._slot.stats if self._slot else {"status": "idle"}

    def begin(self, sid: str, path: Path, version: SourceVersion, prime: _Prime) -> SharedRead:
        with self._lock:
            if self._slot:
                self._slot.discard("replaced")
            self._slot = slot = SharedRead(sid, path, version)
            if not self._capacity.acquire(blocking=False):
                slot.discard("busy")
                return slot
            try:
                Thread(
                    target=slot.run,
                    args=(prime, self._capacity),
                    daemon=True,
                    name="session-receipt-execution",
                ).start()
            except RuntimeError:
                self._capacity.release()
                slot.discard("unavailable")
            return slot

    def take(
        self,
        sid: str,
        path: Path,
        version: SourceVersion,
        receipts: ReceiptSuffixes,
        cancel_check: CancelCheck,
    ) -> tuple[Session, SessionReadState] | None:
        with self._lock:
            slot = self._slot
            if not slot or slot.sid != sid or slot.path != path or self._taking is slot:
                return None
            self._taking = slot
        try:
            check_cancel(cancel_check)
            return slot.take(version, receipts, cancel_check)
        finally:
            slot.discard()
            with self._lock:
                if self._taking is slot:
                    self._taking = None

    def cancel(self, sid: str | None = None) -> None:
        with self._lock:
            if self._slot and (sid is None or sid == self._slot.sid):
                self._slot.discard()
