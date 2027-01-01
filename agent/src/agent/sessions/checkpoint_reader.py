"""Replay an independent v3 model window against the current business projection.

The store owns prefix verification and writer admission. A byte position here is
only a lookup hint. The physical parent and the whole suffix still have to agree
with the ordinary rollout verifier, including prepared and interrupted turns.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from . import edit_journal
from .business_index.cancellation import sticky_cancellation
from .context_publication import committed_context_events
from .errors import SessionCorruptError, SessionPersistError
from .events import Event
from .query import CancelCheck, check_cancel
from .read_views.lines import reverse_lines
from .rollout import RolloutRestoreResult, restore_rollout
from .rollout_encoding import RolloutDecoder
from .rollout_integrity import ROLLOUT_SCHEMA_VERSION, session_identity
from .session import Session
from .store_types import SourceVersion

if TYPE_CHECKING:
    from .business_index import SegmentLocation


@dataclass(frozen=True)
class CheckpointRead:
    restored: RolloutRestoreResult
    offset: int
    commit_end: int
    read_bytes: int
    tail_bytes: int
    tail_rows: int
    last_commit: tuple[int, str]


def _locate(
    source: BinaryIO, end: int, metrics: dict[str, int], cancel_check: CancelCheck
) -> int | None:
    """Find the newest *committed* root. A discarded candidate owns no window."""
    segment_id = None
    for offset, line, _ in reverse_lines(source, end, metrics, cancel_check):
        if b'"independent_window"' not in line:
            continue
        row = Event.from_jsonl(line.decode("utf-8"))
        if row.meta.get("independent_window") is not True:
            continue
        if row.type == "rollout_commit":
            if segment_id is not None:
                # No matching segment for a more recent published window.
                return None
            segment_id = row.payload["segment_id"]
            if not isinstance(segment_id, str) or not segment_id:
                return None
        elif row.type == "rollout_segment" and row.uuid == segment_id:
            return offset
    return None


def _parent_record(
    source: BinaryIO,
    offset: int,
    direct_offset: int | None,
    metrics: dict[str, int],
    cancel_check: CancelCheck,
) -> tuple[int, Event] | None:
    if direct_offset is not None:
        check_cancel(cancel_check)
        if type(direct_offset) is not int or not 0 < direct_offset < offset:
            raise ValueError("checkpoint predecessor outside verified prefix")
        source.seek(direct_offset - 1)
        if source.read(1) != b"\n":
            raise ValueError("checkpoint predecessor not at a record boundary")
        line = source.readline(offset - direct_offset)
        metrics["readBytes"] += 1 + len(line)
        if not line.endswith(b"\n"):
            raise ValueError("incomplete checkpoint predecessor")
        return direct_offset, Event.from_jsonl(line.decode("utf-8"))
    for pos, line, _ in reverse_lines(source, offset, metrics, cancel_check):
        if b'"rollout_commit"' not in line:
            continue
        row = Event.from_jsonl(line.decode("utf-8"))
        if row.type == "rollout_commit":
            return pos, row
    return None


def _parent(
    source: BinaryIO,
    offset: int,
    session: Session,
    location: SegmentLocation | None,
    metrics: dict[str, int],
    cancel_check: CancelCheck,
    proven_parent: tuple[int, str] | None,
    verified_range: bool,
) -> tuple[str, str, int] | None:
    """Resolve the predecessor independently of the candidate's parent ID."""
    hint = (location.parent_offset, location.parent_id) if location else None
    if hint is not None and proven_parent is not None and hint != proven_parent:
        raise ValueError("checkpoint predecessor evidence disagrees")
    if verified_range and hint == (None, None):
        # A legacy session can have a large business-only prefix. The verifier
        # still requires null parents on both the segment and its commit.
        return None
    # Only a separate writer/replay proof for this range can authorize skipping
    # the intervening business rows. The index by itself is just a lookup hint.
    direct = proven_parent[0] if verified_range and proven_parent is not None else None
    record = _parent_record(source, offset, direct, metrics, cancel_check)
    if record is None:
        if proven_parent is not None or hint not in (None, (None, None)):
            raise ValueError("missing checkpoint predecessor")
        return None
    pos, row = record
    data = row.payload
    version = data["schema_version"]
    rollout_id = data["rollout_id"]
    if (
        row.type != "rollout_commit"
        or type(version) is not int
        or version not in (1, 2, ROLLOUT_SCHEMA_VERSION)
        or not isinstance(rollout_id, str)
        or not rollout_id
        or not isinstance(row.uuid, str)
        or not row.uuid
        or data["commit_id"] != row.uuid
        or (version >= 2 and data["session_identity"] != session_identity(session))
        or (hint is not None and hint != (pos, row.uuid))
        or (proven_parent is not None and proven_parent != (pos, row.uuid))
    ):
        raise ValueError("checkpoint predecessor mismatch")
    return row.uuid, rollout_id, version


@dataclass
class _Window:
    offset: int
    limit: int
    first_id: str | None = None
    commit_end: int = 0
    tail_rows: int = 0
    last_commit: tuple[int, str] | None = None

    def decode(
        self,
        source: BinaryIO,
        size: int,
        metrics: dict[str, int],
        cancel_check: CancelCheck,
    ) -> Iterator[Event]:
        from .store import JsonlSessionStore

        source.seek(self.offset - 1)
        metrics["readBytes"] += 1
        if source.read(1) != b"\n":
            raise ValueError("checkpoint not at a record boundary")
        decoder = RolloutDecoder()
        segment_id = None
        position = self.offset
        # Keep the descriptor pinned while a receipt may be appended. The
        # shared chunk reader retries transient Windows locks at this offset
        # and permits cancellation even in the middle of a large tool row.
        chunks = JsonlSessionStore._read_snapshot_bytes(source, size - position, cancel_check)
        for line in JsonlSessionStore._snapshot_lines(chunks):
            check_cancel(cancel_check)
            if not line.endswith(b"\n"):
                raise ValueError("incomplete checkpoint suffix")
            position += len(line)
            metrics["readBytes"] += len(line)
            if self.commit_end:
                self.tail_rows += 1
            if not line.strip():
                continue
            event = Event.from_jsonl(line.decode("utf-8"))
            if event.type == "session_meta":
                raise ValueError("multiple session identities")
            if segment_id is None:
                if (
                    event.type != "rollout_segment"
                    or event.meta.get("independent_window") is not True
                    or event.payload.get("schema_version") != ROLLOUT_SCHEMA_VERSION
                    or event.payload.get("starts_after_corruption")
                    or not event.uuid
                ):
                    raise ValueError("not an independent segment")
                segment_id = event.uuid
            elif event.type == "rollout_commit":
                self.last_commit = position - len(line), event.uuid
                if not self.commit_end:
                    if (
                        event.payload.get("segment_id") != segment_id
                        or event.meta.get("independent_window") is not True
                        or position > self.limit
                    ):
                        raise ValueError("unverified checkpoint commit")
                    self.first_id = event.uuid
                    self.commit_end = position
            yield decoder.decode(event)
        if position != size:
            raise ValueError("journal suffix size changed")


def _current(path: Path, source: BinaryIO, version: SourceVersion) -> bool:
    from .store import JsonlSessionStore

    return (
        JsonlSessionStore._version(os.fstat(source.fileno())) == version
        and not edit_journal.pending_path(path).exists()
        and JsonlSessionStore._version(path.stat()) == version
    )


def load_checkpoint(
    *,
    session: Session,
    path: Path,
    version: SourceVersion,
    cancel_check: CancelCheck = None,
    offset: int | None = None,
    location: SegmentLocation | None = None,
    max_offset: int | None = None,
    proven_parent: tuple[int, str] | None = None,
) -> CheckpointRead | None:
    """Try a trusted prefix ending at max_offset, then verify all subsequent records.

    The supplied session already contains the business events of this version.
    Neither adoption nor tool state may be applied a second time during replay.
    """
    limit = version[2] if max_offset is None else max_offset
    if (
        not 0 < limit <= version[2]
        or session.loaded_source_version != version
        or session.load_diagnostics.unhandled_tail_corruption
    ):
        return None
    cancel_check = sticky_cancellation(cancel_check)
    check_cancel(cancel_check)
    metrics = {"readBytes": 0}
    try:
        with path.open("rb") as source:
            if not _current(path, source, version):
                return None
            head = source.readline(limit)
            metrics["readBytes"] += len(head)
            if Event.from_jsonl(head.decode("utf-8")) != session.events[0]:
                return None
            verified_start = offset
            if location is not None and location.offset >= limit:
                if proven_parent is not None:
                    return None
                location = None
            if location is not None:
                if offset is not None and location.offset != offset:
                    return None
                offset = location.offset
            if offset is None:
                offset = _locate(source, limit, metrics, cancel_check)
            if offset is None or not len(head) <= offset < limit:
                return None
            verified_range = (
                max_offset is not None and offset == verified_start and location is not None
            )
            parent = _parent(
                source,
                offset,
                session,
                location,
                metrics,
                cancel_check,
                proven_parent,
                verified_range,
            )
            window = _Window(offset, limit)
            events = committed_context_events(
                window.decode(source, version[2], metrics, cancel_check),
                parent_id=parent[0] if parent else None,
            )
            restored = restore_rollout(
                session, events=events, cancel_check=cancel_check, checkpoint_parent=parent
            )
            check_cancel(cancel_check)
            if (
                restored.commit is None
                or not window.commit_end
                or window.last_commit is None
                or window.last_commit[1] != restored.commit.commit_id
                or (
                    verified_range
                    and (parent is None or proven_parent is not None)
                    and window.commit_end != max_offset
                )
                or restored.disposition
                in {"corrupt_committed_history", "incompatible_rollout_schema"}
                or (
                    location is not None
                    and (
                        window.first_id != location.commit_id
                        or restored.commit.commit_id != location.latest_commit_id
                    )
                )
                or not _current(path, source, version)
            ):
                return None
            return CheckpointRead(
                restored,
                offset,
                window.commit_end,
                metrics["readBytes"],
                version[2] - window.commit_end,
                window.tail_rows,
                window.last_commit,
            )
    except (
        OSError,
        SessionCorruptError,
        SessionPersistError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        OverflowError,
    ):
        check_cancel(cancel_check)
        return None
