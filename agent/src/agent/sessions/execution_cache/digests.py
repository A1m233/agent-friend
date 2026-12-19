"""In-process hashes of fully read prefixes, advanced only by durable appends."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from threading import RLock
from typing import Protocol

from ..store_types import SourceVersion


class SourceHasher(Protocol):
    def update(self, data: bytes) -> None: ...

    def copy(self) -> SourceHasher: ...

    def hexdigest(self) -> str: ...


@dataclass(frozen=True)
class SnapshotPrefix:
    """Byte-exact base preserved only through a proven chain of durable appends."""

    version: SourceVersion
    source_sha256: str
    snapshot_bytes: int
    segment_id: str
    schema_version: int

    def covers_growth(self, current: SourceVersion) -> bool:
        # Amortize a new base against bytes actually added. Bound the amount
        # the source reader will ever have to buffer on a cold restore.
        delta = current[2] - self.version[2]
        return current[:2] == self.version[:2] and 0 < delta <= min(
            self.snapshot_bytes // 2, 8 * 1024 * 1024
        )


@dataclass
class _VerifiedSource:
    version: SourceVersion
    hasher: SourceHasher
    prefix: SnapshotPrefix | None = None


class SourceDigestTracker:
    """No hash state is persisted; a new process must read every original byte."""

    def __init__(self, *, max_entries: int = 512) -> None:
        self._entries: OrderedDict[str, _VerifiedSource] = OrderedDict()
        self._lock = RLock()
        self._max_entries = max_entries

    def accept(
        self,
        session_id: str,
        version: SourceVersion,
        hasher: SourceHasher,
        *,
        prefix: SnapshotPrefix | None = None,
    ) -> None:
        with self._lock:
            previous = self._entries.get(session_id)
            # A lease recheck reads identical bytes and must not lose the base.
            if (
                prefix is None
                and previous is not None
                and previous.version == version
                and previous.hasher.hexdigest() == hasher.hexdigest()
            ):
                prefix = previous.prefix
            self._entries[session_id] = _VerifiedSource(version, hasher.copy(), prefix)
            self._entries.move_to_end(session_id)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def advance(
        self,
        session_id: str,
        before: SourceVersion,
        after: SourceVersion,
        chunks: Iterable[bytes],
        *,
        clean_boundary: bool,
    ) -> None:
        with self._lock:
            previous = self._entries.pop(session_id, None)
            if previous is None or previous.version != before or not clean_boundary:
                return
            if before[:2] != after[:2] or before[2] > after[2]:
                return
            hasher = previous.hasher.copy()
            appended_bytes = 0
            for chunk in chunks:
                hasher.update(chunk)
                appended_bytes += len(chunk)
            if before[2] + appended_bytes != after[2]:
                return
            self._entries[session_id] = _VerifiedSource(after, hasher, previous.prefix)

    def note_snapshot(self, session_id: str, prefix: SnapshotPrefix) -> None:
        with self._lock:
            entry = self._entries.get(session_id)
            if (
                entry is not None
                and entry.version == prefix.version
                and entry.hasher.hexdigest() == prefix.source_sha256
            ):
                entry.prefix = prefix

    def snapshot_prefix(self, session_id: str, version: SourceVersion) -> SnapshotPrefix | None:
        with self._lock:
            entry = self._entries.get(session_id)
            return entry.prefix if entry is not None and entry.version == version else None

    def forget_snapshot(self, session_id: str) -> None:
        # A missing/corrupt disposable snapshot says nothing about a durable
        # hash which another reader or writer may still need.
        with self._lock:
            entry = self._entries.get(session_id)
            if entry is not None:
                entry.prefix = None

    def digest(self, session_id: str, version: SourceVersion) -> str | None:
        with self._lock:
            entry = self._entries.get(session_id)
            return (
                entry.hasher.hexdigest() if entry is not None and entry.version == version else None
            )

    def discard(self, session_id: str) -> None:
        with self._lock:
            self._entries.pop(session_id, None)
