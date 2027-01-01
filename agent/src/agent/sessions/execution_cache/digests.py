"""Track exact journal hashes separately from resumable local versions."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from threading import RLock
from typing import Protocol

from ..store_types import SourceVersion

MAX_SUFFIX_BYTES = 128 * 1024 * 1024
MAX_SUFFIX_ROWS = 65_536
_MIN_REPLAY_SAVINGS = 8 * 1024 * 1024


class SourceHasher(Protocol):
    def update(self, data: bytes) -> None: ...

    def copy(self) -> SourceHasher: ...

    def hexdigest(self) -> str: ...


@dataclass(frozen=True)
class SnapshotPrefix:
    version: SourceVersion
    source_sha256: str | None
    snapshot_bytes: int
    segment_id: str
    schema_version: int
    suffix_rows: int = 0
    anchor: str | None = None

    def covers_growth(self, current: SourceVersion) -> bool:
        # A compact snapshot now represents a much larger journal. Limit replay
        # work independently of the compression ratio on long histories.
        delta = current[2] - self.version[2]
        reserve = min((self.snapshot_bytes + 1) // 2, _MIN_REPLAY_SAVINGS)
        limit = max(self.snapshot_bytes - reserve, self.version[2] // 8)
        return (
            current[:2] == self.version[:2]
            and 0 < delta <= min(limit, MAX_SUFFIX_BYTES)
            and self.suffix_rows <= MAX_SUFFIX_ROWS
        )


@dataclass
class _VerifiedSource:
    version: SourceVersion
    hasher: SourceHasher | None
    prefix: SnapshotPrefix | None = None
    suffix: SourceHasher = field(default_factory=sha256)


class SourceDigestTracker:
    """A version hit can advance the suffix but cannot authorize a byte-exact edit."""

    def __init__(self, *, max_entries: int = 512) -> None:
        self._entries: OrderedDict[str, _VerifiedSource] = OrderedDict()
        self._lock = RLock()
        self._max_entries = max_entries

    def accept(
        self,
        session_id: str,
        version: SourceVersion,
        hasher: SourceHasher | None,
        *,
        prefix: SnapshotPrefix | None = None,
        suffix: SourceHasher | None = None,
    ) -> None:
        if hasher is None and (prefix is None or not prefix.anchor):
            raise ValueError("missing snapshot source proof")
        with self._lock:
            previous = self._entries.get(session_id)
            if (
                prefix is None
                and previous is not None
                and previous.version == version
                and previous.hasher is not None
                and hasher is not None
                and previous.hasher.hexdigest() == hasher.hexdigest()
            ):
                prefix = previous.prefix
                suffix = previous.suffix
            self._entries[session_id] = _VerifiedSource(
                version,
                hasher.copy() if hasher else None,
                prefix,
                suffix.copy() if suffix else sha256(),
            )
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
            appended_bytes = rows = 0
            for chunk in chunks:
                if previous.hasher is not None:
                    previous.hasher.update(chunk)
                if previous.prefix is not None:
                    previous.suffix.update(chunk)
                appended_bytes += len(chunk)
                rows += 1
            if before[2] + appended_bytes != after[2]:
                return
            prefix = previous.prefix
            if prefix is not None:
                previous.prefix = replace(prefix, suffix_rows=prefix.suffix_rows + rows)
            previous.version = after
            self._entries[session_id] = previous

    def note_snapshot(self, session_id: str, prefix: SnapshotPrefix) -> None:
        with self._lock:
            entry = self._entries.get(session_id)
            if (
                entry is not None
                and entry.version == prefix.version
                and (
                    (entry.hasher is not None and entry.hasher.hexdigest() == prefix.source_sha256)
                    or (entry.hasher is None and prefix.anchor is not None)
                )
            ):
                entry.prefix = prefix
                entry.suffix = sha256()

    def snapshot_prefix(self, session_id: str, version: SourceVersion) -> SnapshotPrefix | None:
        with self._lock:
            entry = self._entries.get(session_id)
            return entry.prefix if entry is not None and entry.version == version else None

    def suffix_digest(self, session_id: str, version: SourceVersion) -> str | None:
        with self._lock:
            entry = self._entries.get(session_id)
            if entry is None or entry.version != version or entry.prefix is None:
                return None
            return entry.suffix.hexdigest()

    def forget_snapshot(self, session_id: str) -> None:
        with self._lock:
            entry = self._entries.get(session_id)
            if entry is not None:
                entry.prefix = None

    def digest(self, session_id: str, version: SourceVersion) -> str | None:
        with self._lock:
            entry = self._entries.get(session_id)
            if entry is None or entry.version != version or entry.hasher is None:
                return None
            return entry.hasher.hexdigest()

    def discard(self, session_id: str) -> None:
        with self._lock:
            self._entries.pop(session_id, None)
