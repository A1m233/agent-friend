"""Ordered changes relative to a single verified parent transcript."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from ..messages import Message

T = TypeVar("T")
# Parent offset, number removed, number of fresh rows consumed.
Edit = tuple[int, int, int]


@dataclass(frozen=True)
class Changes:
    relation: Literal["append", "rewrite", "splice"]
    edits: tuple[Edit, ...]

    def fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"relation": self.relation}
        if self.relation == "splice":
            fields["edits"] = [list(edit) for edit in self.edits]
        return fields

    def ordinals(self) -> Iterator[int]:
        shift = 0
        for start, removed, added in self.edits:
            yield from range(start + shift, start + shift + added)
            shift += added - removed

    def apply(self, previous: tuple[T, ...], new: tuple[T, ...]) -> tuple[T, ...]:
        if self.relation == "append":
            return previous + new
        if self.relation == "rewrite":
            return new
        result: list[T] = []
        source = target = 0
        for start, removed, added in self.edits:
            result.extend(previous[source:start])
            result.extend(new[target : target + added])
            source = start + removed
            target += added
        result.extend(previous[source:])
        return tuple(result)

    @classmethod
    def read(cls, payload: dict[str, Any], size: int) -> Changes | None:
        """Validate before iterating any disk-supplied count or resolving item IDs."""
        refs = payload.get("item_event_uuids")
        count = payload.get("item_count")
        if not isinstance(refs, list) or type(count) is not int:
            return None
        if any(not isinstance(ref, str) or not ref for ref in refs):
            return None
        if payload["schema_version"] >= 3 and len(set(refs)) != len(refs):
            return None
        relation = payload.get("relation")
        if relation in ("append", "rewrite"):
            if "edits" in payload:
                return None
            if relation == "append" and count == size + len(refs):
                return cls("append", ((size, 0, len(refs)),))
            if relation == "rewrite" and count == len(refs):
                return cls("rewrite", ((0, size, len(refs)),))
            return None
        raw = payload.get("edits")
        if (
            payload["schema_version"] < 3
            or relation != "splice"
            or not isinstance(raw, list)
            or not raw
            or not size
        ):
            return None
        previous_end = -1
        consumed = deleted = 0
        edits: list[Edit] = []
        for edit in raw:
            if (
                not isinstance(edit, list)
                or len(edit) != 3
                or any(type(n) is not int or n < 0 for n in edit)
            ):
                return None
            start, removed, added = edit
            if start <= previous_end or start + removed > size or not (removed or added):
                return None
            previous_end = start + removed
            consumed += added
            deleted += removed
            edits.append((start, removed, added))
        if consumed != len(refs) or count != size - deleted + consumed or deleted == size:
            return None
        return cls("splice", tuple(edits))


def changes_between(
    previous: tuple[Message, ...],
    current: Sequence[Message],
    matches: Callable[[int, int], bool],
) -> Changes:
    """UUIDs locate possible anchors. Only verified, ordered occurrences survive."""
    size, count = len(previous), len(current)
    first = 0
    while first < min(size, count) and matches(first, first):
        first += 1
    if first == size:
        return Changes("append", ((size, 0, count - size),))

    end, stop = size, count
    while end > first and stop > first and matches(end - 1, stop - 1):
        end -= 1
        stop -= 1

    positions: dict[str, deque[int]] = defaultdict(deque)
    for i in range(first, end):
        positions[previous[i].uuid].append(i)
    edits: list[Edit] = []
    old = new = first
    for j in range(first, stop):
        candidates = positions.get(current[j].uuid)
        if not candidates:
            continue
        while candidates and candidates[0] < old:
            candidates.popleft()
        if not candidates or not matches(candidates[0], j):
            continue
        i = candidates.popleft()
        if i != old or j != new:
            edits.append((old, i - old, j - new))
        old, new = i + 1, j + 1
    if old != end or new != stop:
        edits.append((old, end - old, stop - new))
    if edits == [(0, size, count)]:
        return Changes("rewrite", tuple(edits))
    return Changes("splice", tuple(edits))
