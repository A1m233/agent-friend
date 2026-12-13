"""Sparse positions within the original turn slice of a committed journal."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from heapq import merge
from typing import Literal

from .events import Event, EventType

ReceiptKind = Literal["user_input_received", "assistant_message"]


@dataclass
class RawEventPositions:
    generation: object
    start: int = -1
    kinds: dict[EventType, tuple[int, list[int]]] = field(default_factory=dict)
    ids: dict[ReceiptKind, tuple[int, dict[str, int | list[int]]]] = field(default_factory=dict)

    def _scope(self, start: int) -> None:
        if self.start != start:
            self.start = start
            self.kinds.clear()
            self.ids.clear()

    def selected(
        self,
        events: list[Event],
        start: int,
        end: int,
        kinds: frozenset[EventType],
    ) -> list[tuple[int, Event]]:
        start, end, _ = slice(start, end).indices(len(events))
        if start >= end or not kinds:
            return []
        self._scope(start)
        updates: dict[int, dict[EventType, list[int]]] = {}
        for kind in kinds:
            position, values = self.kinds.get(kind, (start, []))
            if position < end:
                updates.setdefault(position, {})[kind] = values
        for position, buckets in updates.items():
            for pos in range(position, end):
                if (bucket := buckets.get(events[pos].type)) is not None:
                    bucket.append(pos)
            for kind, values in buckets.items():
                self.kinds[kind] = (end, values)
        ranges = []
        for kind in kinds:
            values = self.kinds[kind][1]
            ranges.append(values[: bisect_left(values, end)])
        return [(pos, events[pos]) for pos in merge(*ranges)]

    def last(
        self,
        events: list[Event],
        kind: ReceiptKind,
        uid: str,
        start: int,
        end: int,
    ) -> tuple[int, Event] | None:
        start, end, _ = slice(start, end).indices(len(events))
        if start >= end:
            return None
        self._scope(start)
        position, by_id = self.ids.get(kind, (start, {}))
        if position < end:
            for pos in range(position, end):
                row = events[pos]
                if row.type != kind or (
                    kind == "assistant_message" and row.meta.get("deferred_delivery") is not True
                ):
                    continue
                previous = by_id.get(row.uuid)
                if isinstance(previous, list):
                    previous.append(pos)
                elif previous is not None:
                    by_id[row.uuid] = [previous, pos]
                else:
                    by_id[row.uuid] = pos
            self.ids[kind] = (end, by_id)
        found = by_id.get(uid)
        if isinstance(found, list):
            index = bisect_left(found, end)
            found = found[index - 1] if index else None
        return (found, events[found]) if found is not None and found < end else None
