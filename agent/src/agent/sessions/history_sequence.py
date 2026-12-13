"""List ownership for committed, append-only resident prefixes."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable
from threading import RLock
from typing import Any, TypeVar

T = TypeVar("T")


def _invalidates(operation: Callable[..., Any]) -> Any:
    def mutate(self: HistorySequence[Any], *args: Any, **kwargs: Any) -> Any:
        with self.lock:
            # Even an operation which raises can have partially changed the list.
            self.generation = object()
            self.owned = False
            return operation(self, *args, **kwargs)

    return mutate


class HistorySequence(list[T]):
    """Only the owning writer's append may extend an already inspected prefix."""

    def __init__(self, values: Iterable[T] = ()) -> None:
        super().__init__(values)
        self.generation = object()
        self.lock = RLock()
        self.owned = True

    def extend_committed(self, values: Iterable[T], *, rewrite: bool = False) -> None:
        with self.lock:
            if rewrite:
                self.generation = object()
            super().extend(values)

    __setitem__ = _invalidates(list.__setitem__)
    __delitem__ = _invalidates(list.__delitem__)
    __iadd__ = _invalidates(list.__iadd__)
    __imul__ = _invalidates(list.__imul__)
    append = _invalidates(list.append)
    extend = _invalidates(list.extend)
    insert = _invalidates(list.insert)
    pop = _invalidates(list.pop)
    remove = _invalidates(list.remove)
    clear = _invalidates(list.clear)
    reverse = _invalidates(list.reverse)
    sort = _invalidates(list.sort)

    def __copy__(self) -> HistorySequence[T]:
        result = HistorySequence(self)
        result.owned = self.owned
        return result

    def __deepcopy__(self, memo: dict[int, Any]) -> HistorySequence[T]:
        items: HistorySequence[T] = HistorySequence()
        memo[id(self)] = items
        items.extend_committed(copy.deepcopy(item, memo) for item in self)
        items.owned = self.owned
        return items
