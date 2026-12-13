"""Ephemeral proof of receipt-only growth since a persisted execution snapshot."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock
from time import monotonic

from ..events import Event
from ..store_types import SourceVersion

_MAX_SESSIONS = 64
_MAX_RECEIPTS = 32
_MAX_BYTES = 1024 * 1024
_MAX_AGE = 60


@dataclass(frozen=True)
class ReceiptSuffix:
    before: SourceVersion
    after: SourceVersion
    hashes: tuple[bytes, ...]
    started: float

    @property
    def size(self) -> int:
        return self.after[2] - self.before[2]

    def decode(self, data: bytes) -> list[Event]:
        # Never retain the caller's mutable Event, or trust a suffix read from a
        # different source. Hashes include the exact newline written by fsync.
        lines = data.splitlines(keepends=True)
        if len(data) != self.size or len(lines) != len(self.hashes):
            raise ValueError("receipt boundary changed")
        result = []
        for line, expected in zip(lines, self.hashes, strict=True):
            if sha256(line).digest() != expected:
                raise ValueError("receipt changed")
            event = Event.from_jsonl(line.decode("utf-8"))
            if event.type != "user_input_received":
                raise ValueError("not a receipt")
            result.append(event)
        return result


class ReceiptSuffixes:
    """Hints only. A hit still verifies the entire original journal and suffix."""

    def __init__(self) -> None:
        self._entries: OrderedDict[str, ReceiptSuffix] = OrderedDict()
        self._lock = Lock()

    def record(
        self, sid: str, before: SourceVersion, after: SourceVersion, receipt: bytes | None
    ) -> None:
        with self._lock:
            previous = self._entries.pop(sid, None)
            if (
                not receipt
                or before[:2] != after[:2]
                or after[2] - before[2] != len(receipt)
                or len(receipt) > _MAX_BYTES
            ):
                return
            now = monotonic()
            if previous is None or previous.after != before or now - previous.started > _MAX_AGE:
                previous = ReceiptSuffix(before, before, (), now)
            if len(previous.hashes) >= _MAX_RECEIPTS or previous.size + len(receipt) > _MAX_BYTES:
                return
            self._entries[sid] = ReceiptSuffix(
                previous.before,
                after,
                (*previous.hashes, sha256(receipt).digest()),
                previous.started,
            )
            if len(self._entries) > _MAX_SESSIONS:
                self._entries.popitem(last=False)

    def get(self, sid: str, version: SourceVersion) -> ReceiptSuffix | None:
        with self._lock:
            found = self._entries.get(sid)
            if found and found.after == version and monotonic() - found.started <= _MAX_AGE:
                return found
            return None

    def discard(self, sid: str) -> None:
        with self._lock:
            self._entries.pop(sid, None)
