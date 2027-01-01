"""Disposable replay index: old transcript payloads never accumulate in the heap."""

from __future__ import annotations

import json
import sqlite3
from collections import OrderedDict
from dataclasses import dataclass
from tempfile import TemporaryFile
from typing import Any, BinaryIO, cast

from ..messages import Message

_MAX_OFFSETS = 16_384
_RECENT_BYTES = 8 * 1024**2
_SCOPED_ITEMS = 2_048
_MEMORY_ONLY = (-1, 0)


@dataclass(frozen=True, slots=True)
class SpilledItem:
    # Pin the location, not its mutable v1 key. A later v1 item can reuse it.
    offset: int
    length: int


ReplayItem = tuple[dict[str, Any], bytes | None, Message] | SpilledItem


class RolloutItems:
    """Bound both the item payload cache and the exact replay index.

    v1 can refer to a past item's bytes across commits. v2/v3 only accept
    items from the current proof set, but must still reject reused identities.
    """

    def __init__(self) -> None:
        self._file = cast(BinaryIO, TemporaryFile(mode="w+b"))  # noqa: SIM115 - owned by this context manager
        self._append_offset: int | None = 0
        self._offsets: dict[str, tuple[int, int]] = {}
        self._index: sqlite3.Connection | None = None
        self._recent: OrderedDict[str, tuple[dict[str, Any], bytes, Message]] = OrderedDict()
        self._recent_bytes = 0

    def __enter__(self) -> RolloutItems:
        return self

    def __exit__(self, *args: object) -> None:
        try:
            if self._index is not None:
                self._index.close()
        finally:
            self._file.close()

    def _spill(self) -> None:
        # A private temporary database, closed without committing. No model
        # payloads enter it. A failed lookup must never look like an unseen ID.
        try:
            if self._index is None:
                self._index = sqlite3.connect("")
                self._index.execute("PRAGMA cache_size = -32768")
                self._index.execute(
                    "CREATE TABLE items(id TEXT PRIMARY KEY, pos INTEGER, size INTEGER) WITHOUT ROWID"
                )
            self._index.executemany(
                "INSERT OR REPLACE INTO items VALUES (?, ?, ?)",
                ((key, *value) for key, value in self._offsets.items()),
            )
            self._offsets.clear()
        except sqlite3.Error as exc:
            raise OSError("rollout replay index write failed") from exc

    def _position(self, key: str) -> tuple[int, int] | None:
        value = self._offsets.get(key)
        if value is not None or self._index is None:
            return value
        try:
            row = self._index.execute("SELECT pos, size FROM items WHERE id=?", (key,)).fetchone()
            return (row[0], row[1]) if row is not None else None
        except sqlite3.Error as exc:
            raise OSError("rollout replay index read failed") from exc

    def __contains__(self, key: str) -> bool:
        return self._position(key) is not None

    def put(
        self,
        key: str,
        canonical: bytes,
        raw: dict[str, Any],
        message: Message,
        *,
        scoped: bool = False,
    ) -> None:
        if len(self._offsets) >= _MAX_OFFSETS:
            self._spill()
        if scoped:
            if (
                len(self._recent) < _SCOPED_ITEMS
                and self._recent_bytes + len(canonical) <= _RECENT_BYTES
            ):
                self._recent[key] = (raw, canonical, message)
                self._recent_bytes += len(canonical)
                self._offsets[key] = _MEMORY_ONLY
                return
            # Do not evict a scoped item whose bytes never reached the spool.
            self._offsets[key] = self._write(canonical)
            return
        self._offsets[key] = self._write(canonical)
        previous = self._recent.pop(key, None)
        if previous is not None:
            self._recent_bytes -= len(previous[1])
        if len(canonical) <= _RECENT_BYTES:
            self._recent[key] = (raw, canonical, message)
            self._recent_bytes += len(canonical)
        while len(self._recent) > 256 or self._recent_bytes > _RECENT_BYTES:
            _, evicted = self._recent.popitem(last=False)
            self._recent_bytes -= len(evicted[1])

    def _write(self, canonical: bytes) -> tuple[int, int]:
        # Seeking between adjacent writes flushes the buffer. Only a disk read
        # moves the cursor away from the append position.
        offset = self._append_offset
        if offset is None:
            offset = self._file.seek(0, 2)
        self._append_offset = offset + self._file.write(canonical)
        return offset, len(canonical)

    def committed(self) -> None:
        """After the first v2+ commit, no older payload can be consumed again."""
        self._recent.clear()
        self._recent_bytes = 0

    def select(self, key: str) -> ReplayItem:
        cached = self._recent.get(key)
        if cached is not None:
            self._recent.move_to_end(key)
            return cached
        position = self._position(key)
        if position is None or position == _MEMORY_ONLY:
            raise KeyError(key)
        return SpilledItem(*position)

    def read(self, item: SpilledItem) -> bytes:
        self._append_offset = None
        self._file.seek(item.offset)
        raw = self._file.read(item.length)
        if len(raw) != item.length:
            raise OSError("rollout replay index truncated")
        return raw

    def resolve(self, item: ReplayItem) -> tuple[dict[str, Any], bytes | None, Message]:
        if not isinstance(item, SpilledItem):
            return item
        raw = self.read(item)
        value = cast(dict[str, Any], json.loads(raw))
        return value, raw, Message.from_dict(value)

    def get(self, key: str) -> tuple[dict[str, Any], bytes, Message]:
        value, raw, message = self.resolve(self.select(key))
        assert raw is not None
        return value, raw, message
