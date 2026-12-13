"""Bounded in-flight append capture for an initial business projection build."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import RLock

from ..errors import SessionHistoryChanged
from ..events import ROLLOUT_EVENT_TYPES, Event
from ..query import SessionQuerySnapshot
from ..store_types import SessionReadState, SourceVersion


@dataclass
class BuildTail:
    batches: list[tuple[SourceVersion, SourceVersion, list[Event | bytes]]] = field(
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
            if not tail.valid or state.source_version != tail.receipt_version:
                raise SessionHistoryChanged()
            batches = tuple(tail.batches)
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
            for record in records:
                yield (
                    Event.from_jsonl(record.decode("utf-8"))
                    if isinstance(record, bytes)
                    else record
                )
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
                    else record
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
            # internal rows. Other readers only need their ordinal and identity.
            retained: list[Event | bytes] = [
                Event(type=event.type, uuid=event.uuid, ts=event.ts, payload={})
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
