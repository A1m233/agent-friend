"""Discardable, content-free positions of verified model windows in the journal."""

from __future__ import annotations

import json
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock

from .events import Event
from .execution_cache.revision import Revision
from .read_views.configuration import write_cache
from .store_types import SourceVersion

type CommitPosition = tuple[int, str]


@dataclass(frozen=True)
class WindowPosition:
    start: int
    end: int
    anchor: str
    parent: CommitPosition | None


@dataclass
class _Progress:
    version: SourceVersion
    end: int = 0
    rows: int = 0
    pending: tuple[str, int] | None = None
    written: tuple[str, int, CommitPosition | None] | None = None
    last_commit: CommitPosition | None = None


class CheckpointPositions:
    """Only a confirmed writer or a complete verified replay may move the boundary.

    The persisted hint covers the journal through the *first* commit of an
    independent segment. Later rows are always replayed, even after a crash.
    """

    def __init__(self, root: Path) -> None:
        self._root = root / ".business"
        self._lock = Lock()
        self._progress: OrderedDict[str, _Progress] = OrderedDict()

    def path(self, sid: str) -> Path:
        return self._root / (sha256(sid.encode()).hexdigest() + ".window")

    def store(
        self,
        sid: str,
        version: SourceVersion,
        start: int,
        end: int,
        base: Revision,
        parent: CommitPosition | None,
    ) -> None:
        if not 0 < start < end <= version[2] or base.version != version:
            raise ValueError("invalid checkpoint range")
        write_cache(self.path(sid), [1, sid, version, start, end, base.anchor, parent])

    def read(self, sid: str, version: SourceVersion) -> WindowPosition | None:
        try:
            with self.path(sid).open("rb") as stream:
                schema, owner, original, start, end, anchor, parent = json.loads(stream.read(4097))
            if (
                type(schema) is int
                and schema == 1
                and owner == sid
                and isinstance(original, list)
                and len(original) == 5
                and all(type(n) is int for n in original)
                and original[:2] == list(version[:2])
                and type(start) is int
                and type(end) is int
                and 0 < start < end <= original[2] <= version[2]
                and (original[2] != version[2] or original == list(version))
                and isinstance(anchor, str)
                and len(anchor) == 64
            ):
                if parent is None:
                    return WindowPosition(start, end, anchor, None)
                if (
                    isinstance(parent, list)
                    and len(parent) == 2
                    and type(parent[0]) is int
                    and 0 < parent[0] < start
                    and isinstance(parent[1], str)
                    and parent[1]
                ):
                    return WindowPosition(start, end, anchor, (parent[0], parent[1]))
        except (OSError, TypeError, ValueError, RecursionError):
            pass
        return None

    def _track(self, sid: str, progress: _Progress) -> None:
        self._progress[sid] = progress
        self._progress.move_to_end(sid)
        if len(self._progress) > 512:
            self._progress.popitem(last=False)

    def restored(
        self,
        sid: str,
        version: SourceVersion,
        end: int,
        rows: int,
        last_commit: CommitPosition | None = None,
    ) -> None:
        with self._lock:
            self._track(sid, _Progress(version, end, rows, last_commit=last_commit))

    def appended(
        self,
        sid: str,
        before: SourceVersion,
        after: SourceVersion,
        events: list[Event],
        encoded: list[bytes],
    ) -> None:
        with self._lock:
            state = self._progress.get(sid)
            if state is None or state.version != before:
                state = _Progress(before)
            state.version = after
            state.rows += len(events)
            state.written = None
            pos = after[2] - sum(map(len, encoded))
            for event, line in zip(events, encoded, strict=True):
                if event.type == "rollout_segment":
                    state.pending = (
                        (event.uuid, pos) if event.meta.get("independent_window") is True else None
                    )
                if event.type == "rollout_commit":
                    if (
                        state.pending
                        and state.pending[0] == event.payload.get("segment_id")
                        and event.meta.get("independent_window") is True
                    ):
                        prior = state.last_commit
                        if prior and event.payload.get("base_commit_id") != prior[1]:
                            prior = None
                        state.written = (event.uuid, state.pending[1], prior)
                    state.last_commit = (pos, event.uuid)
                    state.pending = None
                pos += len(line)
            self._track(sid, state)

    def confirmed(
        self, sid: str, version: SourceVersion, commit_id: str
    ) -> tuple[int, CommitPosition | None] | None:
        with self._lock:
            state = self._progress.get(sid)
            if (
                state
                and state.version == version
                and state.written
                and state.written[0] == commit_id
            ):
                _, start, parent = state.written
                state.end = version[2]
                state.rows = 0
                state.written = None
                return start, parent
            return None

    def growth(self, sid: str, version: SourceVersion) -> tuple[int, int] | None:
        with self._lock:
            state = self._progress.get(sid)
            if state and state.version == version and state.end:
                return version[2] - state.end, state.rows
            return None

    def delete(self, sid: str) -> None:
        with self._lock:
            self._progress.pop(sid, None)
        self.path(sid).unlink(missing_ok=True)

    def invalidate(self, sid: str) -> None:
        """Fence an unconfirmed append, preserving any legacy files for recovery."""
        with self._lock:
            self._progress.pop(sid, None)
        write_cache(self.path(sid), ["unconfirmed"])
