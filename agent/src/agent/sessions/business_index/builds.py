"""Bounded in-flight append capture for an initial business projection build."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from threading import RLock

from ..cold_history import needs_row_digest
from ..errors import SessionHistoryChanged
from ..events import ROLLOUT_EVENT_TYPES, Event
from ..query import SessionQuerySnapshot
from ..store_types import SessionReadState, SourceVersion
from .execution import business_event


@dataclass(frozen=True, slots=True)
class _ModelRow:
    event: Event
    size: int


@dataclass
class BuildTail:
    batches: list[tuple[SourceVersion, SourceVersion, list[_ModelRow | bytes]]] = field(
        default_factory=list
    )
    size: int = 0
    valid: bool = True
    receipt_version: SourceVersion | None = None


class BusinessBuilds:
    def __init__(self) -> None:
        self.lock = RLock()
        self._active: dict[str, BuildTail] = {}

    def receipt_chunks(self, tail: BuildTail, state: SessionReadState) -> Iterator[bytes]:
        """Pass one bounded, contiguous suffix through the original journal parser."""
        with self.lock:
            if not tail.valid:
                raise SessionHistoryChanged()
            batches = tuple(tail.batches)
        # Stat can observe a completed flush before its local notification is
        # published. The locked snapshot then already contains that exact batch.
        # Never skip an external gap, a replacement, or an unclean append.
        if batches and batches[0][1] == state.source_version:
            before, after, records = batches[0]
            if (
                tail.receipt_version not in (before, after)
                or before[:2] != after[:2]
                or not records
                or any(not isinstance(record, bytes) for record in records)
                or after[2] - before[2] != sum(len(r) for r in records if isinstance(r, bytes))
            ):
                raise SessionHistoryChanged()
            batches = batches[1:]
        elif state.source_version != tail.receipt_version:
            raise SessionHistoryChanged()
        for before, after, records in batches:
            if before != state.source_version or before[:2] != after[:2]:
                raise SessionHistoryChanged()
            offset = before[2]
            for record in records:
                if not isinstance(record, bytes):
                    raise SessionHistoryChanged()
                offset += len(record)
                yield record
            if offset != after[2]:
                raise SessionHistoryChanged()
            state.source_version = after

    def stream_catch_up(self, tail: BuildTail, state: SessionReadState) -> Iterator[Event]:
        with self.lock:
            batches = tuple(tail.batches) if tail.valid else ()
        for before, after, records in batches:
            if state.source_version != before:
                continue
            offset = before[2]
            for record in records:
                state.record_offset = offset
                state.record_sha256 = None
                if isinstance(record, bytes):
                    event = Event.from_jsonl(record.decode("utf-8"))
                    state.record_size = len(record)
                    if needs_row_digest(event.type, len(record)):
                        state.record_sha256 = sha256(record).hexdigest()
                else:
                    event, state.record_size = record.event, record.size
                offset += state.record_size
                yield event
            if offset != after[2]:
                raise SessionHistoryChanged()
            state.event_count += len(records)
            state.source_version = after

    def catch_up(self, tail: BuildTail, snapshot: SessionQuerySnapshot) -> SessionQuerySnapshot:
        with self.lock:
            batches = tuple(tail.batches) if tail.valid else ()
        # Decode retained business bytes outside the writer/capture locks.
        for before, after, records in batches:
            if snapshot.source_version == before:
                events = [
                    Event.from_jsonl(record.decode("utf-8"))
                    if isinstance(record, bytes)
                    else record.event
                    for record in records
                ]
                snapshot = snapshot.appended(events, after)
        return snapshot

    @contextmanager
    def capture(
        self, session_id: str, *, receipt_version: SourceVersion | None = None
    ) -> Iterator[BuildTail]:
        tail = BuildTail(receipt_version=receipt_version)
        with self.lock:
            self._active[session_id] = tail
        try:
            yield tail
        finally:
            with self.lock:
                self._active.pop(session_id, None)

    def appended(
        self,
        session_id: str,
        before: SourceVersion,
        after: SourceVersion,
        events: list[Event],
        encoded: list[bytes],
        clean: bool,
    ) -> None:
        with self.lock:
            tail = self._active.get(session_id)
            if tail is None or not tail.valid:
                return
            if not clean:
                tail.valid = False
                tail.batches.clear()
                return
            # Receipt offsets and rollout validation require exact bytes, including
            # internal rows. Business readers only need identity, physical
            # row length and commit links to position the next checkpoint.
            retained: list[_ModelRow | bytes] = [
                _ModelRow(business_event(event), len(data))
                if tail.receipt_version is None and event.type in ROLLOUT_EVENT_TYPES
                else data
                for event, data in zip(events, encoded, strict=True)
            ]
            tail.size += sum(
                len(record) if isinstance(record, bytes) else 128 for record in retained
            )
            if tail.size > 8 * 1024 * 1024 or len(tail.batches) >= 256:
                tail.valid = False
                tail.batches.clear()
                return
            tail.batches.append((before, after, retained))
