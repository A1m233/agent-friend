"""Disposable evidence that a specific startup journal generation has no open work."""

from __future__ import annotations

import json
import logging
import os
from collections import OrderedDict
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from itertools import batched
from pathlib import Path
from threading import Lock
from typing import BinaryIO

from ..file_fingerprint import file_fingerprint
from . import edit_journal
from .errors import SessionCorruptError
from .events import ALLOWED_EVENT_TYPES, Event
from .query import CancelCheck, check_cancel
from .read_views.configuration import write_cache
from .session import Session
from .tool_transactions import tool_transaction_key

logger = logging.getLogger(__name__)


def _fingerprint(handle: BinaryIO) -> list[int] | None:
    try:
        return file_fingerprint(handle)
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _identity(handle: BinaryIO, cancel_check: CancelCheck) -> Session:
    # Check for shutdown even if a malformed source has no newline.
    head = bytearray()
    while True:
        check_cancel(cancel_check)
        chunk = handle.readline(64 * 1024)
        head.extend(chunk)
        if not chunk or chunk.endswith(b"\n"):
            break
    return Session.from_events([Event.from_jsonl(head.decode())])


@dataclass(frozen=True)
class RecoverySource:
    session_id: str
    created_at: datetime
    journal: Path | None = None
    marker: Path | None = None
    fingerprint: list[int] | None = None

    def _record(self, *, extendable: bool = False) -> dict[str, object]:
        # v1 includes closures by provider alias. A later request can claim
        # the alias as its direct ID, so only extend direct-pair proofs (v2).
        return {
            "schema": 2 if extendable else 1,
            "session_id": self.session_id,
            "created_at": self.created_at.isoformat(),
            "fingerprint": self.fingerprint,
        }

    def still_current(self) -> bool:
        if self.journal is None or self.fingerprint is None:
            return False
        try:
            with self.journal.open("rb") as handle:
                return (
                    _fingerprint(handle) == self.fingerprint
                    and not edit_journal.pending_path(self.journal).exists()
                )
        except OSError:
            return False

    def matches_marker(self, *, require_extendable: bool = False) -> bool:
        if self.marker is None or self.fingerprint is None:
            return False
        try:
            with self.marker.open("rb") as handle:
                data = handle.read(8193)
            if len(data) > 8192:
                return False
            record = json.loads(data)
            return record == self._record(extendable=True) or (
                not require_extendable and record == self._record()
            )
        except (OSError, ValueError, RecursionError):
            return False

    def already_checked(self) -> bool:
        return self.matches_marker() and self.still_current()

    def remember(self, session: Session) -> None:
        version = session.loaded_source_version
        if (
            self.marker is None
            or self.fingerprint is None
            or version is None
            or session.session_id != self.session_id
            or session.created_at != self.created_at
            or list(version[:4]) != self.fingerprint[:4]
            or self.matches_marker()
            or not self.still_current()
        ):
            return
        try:
            write_cache(self.marker, self._record())
        except OSError:
            logger.debug("could not cache startup recovery check", exc_info=True)


@dataclass
class _Coverage:
    """A sufficient, not necessary, proof of zero startup work.

    Track only open obligations over a contiguous prefix. Never infer that
    a terminal closed any tool. Older aliases, edits or gaps can require the
    reconciler's complete active-event view. Uncertainty costs a read only.
    """

    fingerprint: list[int]
    created_at: datetime | None = None
    runs: set[str] = field(default_factory=set)
    tools: set[tuple[str, str]] = field(default_factory=set)
    valid: bool = True

    def include(self, event: Event) -> None:
        if not self.valid:
            return
        if self.created_at is None:
            if event.type != "session_meta":
                self.valid = False
                return
            self.created_at = event.ts
            return
        if event.type == "turn_rewrite":
            # Even a previously paired result could now be inactive.
            self.valid = False
        elif event.type in ("run_started", "run_terminal"):
            run = event.payload.get("run_id")
            if isinstance(run, str) and run:
                if event.type == "run_started":
                    self.runs.add(run)
                else:
                    self.runs.discard(run)
        elif event.type in ("tool_call_request", "tool_call_result"):
            key = tool_transaction_key(event)
            if key is None or not key[0]:
                return
            if event.type == "tool_call_request":
                self.tools.add(key)
                self.runs.add(key[0])
            else:
                # A provider alias cannot prove an event-ID request was closed.
                # If it does not match, leave the obligation for the full check.
                self.tools.discard(key)
        if len(self.runs) + len(self.tools) > 4096:
            self.valid = False

    def appended(self, handle: BinaryIO, events: list[Event], encoded: list[bytes]) -> None:
        token = _fingerprint(handle)
        if (
            token is None
            or token[:2] != self.fingerprint[:2]
            or token[2] != self.fingerprint[2] + sum(map(len, encoded))
            or len(events) != len(encoded)
        ):
            self.valid = False
            return
        self.fingerprint = token
        # Event is frozen, but its payload and meta are borrowed dictionaries.
        # Only inspect the actual bytes of transaction rows. Never decode a
        # model window, attachment or ordinary message to advance this proof.
        for event, data in zip(events, encoded, strict=True):
            if event.type == "turn_rewrite" or event.type not in ALLOWED_EVENT_TYPES:
                self.valid = False
                return
            if event.type in {
                "run_started",
                "run_terminal",
                "tool_call_request",
                "tool_call_result",
            }:
                try:
                    self.include(Event.from_jsonl(data.decode()))
                except (ValueError, TypeError, RecursionError, SessionCorruptError):
                    self.valid = False
                    return


class RecoveryChecks:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = Lock()
        self._pending: OrderedDict[str, _Coverage] = OrderedDict()

    def path(self, session_id: str) -> Path:
        return self.root / ".tool-recovery" / (sha256(session_id.encode()).hexdigest() + ".json")

    def delete(self, session_id: str) -> None:
        with self._lock:
            self._pending.pop(session_id, None)
        self.path(session_id).unlink(missing_ok=True)

    @staticmethod
    def observe(handle: BinaryIO) -> _Coverage | None:
        token = _fingerprint(handle)
        return _Coverage(token) if token else None

    def before_append(self, session_id: str, handle: BinaryIO) -> _Coverage | None:
        """Consume an in-flight proof or resume at a verified closed generation."""
        token = _fingerprint(handle)
        if token is None:
            return None
        with self._lock:
            previous = self._pending.pop(session_id, None)
        if previous is not None and previous.fingerprint == token:
            return previous
        try:
            marker = self.path(session_id)
            if not marker.is_file():
                return None
            # This is an optional fast path under the append lock. A malformed
            # or unusually large first row must not turn it into a full read.
            handle.seek(0)
            line = handle.readline(64 * 1024)
            if not line.endswith(b"\n"):
                return None
            head = Session.from_events([Event.from_jsonl(line.decode())])
            if head.session_id != session_id:
                return None
            source = RecoverySource(session_id, head.created_at, marker=marker, fingerprint=token)
            if source.matches_marker(require_extendable=True):
                return _Coverage(token, head.created_at)
        except (OSError, ValueError, TypeError, RecursionError, SessionCorruptError):
            return None
        return None

    def complete(
        self,
        session_id: str,
        path: Path,
        coverage: _Coverage | None,
        *,
        written: bool = False,
        publish: bool = True,
    ) -> None:
        if coverage is None or not coverage.valid or coverage.created_at is None:
            return
        try:
            with path.open("rb") as handle:
                current = _fingerprint(handle)
            # Closing our own Windows write handle advances the USN. All other
            # fields, including NT change time, must match the locked writer.
            # Reads never relax the sequence check.
            expected = coverage.fingerprint
            if (
                current is None
                or current[:5] != expected[:5]
                or (not written and current != expected)
            ):
                return
            coverage.fingerprint = current
            closed = not coverage.runs and not coverage.tools
            with self._lock:
                self._pending[session_id] = coverage
                self._pending.move_to_end(session_id)
                if len(self._pending) > 64:
                    self._pending.popitem(last=False)
            if publish and closed:
                marker = self.path(session_id)
                source = RecoverySource(session_id, coverage.created_at, path, marker, current)
                if (
                    written or not source.matches_marker(require_extendable=True)
                ) and source.still_current():
                    write_cache(marker, source._record(extendable=True))
        except OSError:
            logger.debug("could not advance startup recovery evidence", exc_info=True)

    def sources(
        self,
        resolve: Callable[[str], Path | None],
        cancel_check: CancelCheck,
        *,
        observe: Callable[[Path, Session, list[int] | None, BinaryIO], None] | None = None,
        cold_inventory: bool = False,
    ) -> Iterator[RecoverySource]:
        def inspect(entry: os.DirEntry[str]) -> RecoverySource | None:
            check_cancel(cancel_check)
            path = Path(entry.path)
            with ExitStack() as stack:
                try:
                    if not entry.is_file():
                        return None
                    handle = stack.enter_context(path.open("rb"))
                    token = _fingerprint(handle)
                    head = _identity(handle, cancel_check)
                    if not isinstance(head.session_id, str) or not head.session_id:
                        raise SessionCorruptError("会话首行缺有效标识")
                    if token is not None and token != _fingerprint(handle):
                        token = None
                except FileNotFoundError:
                    return None
                except (OSError, ValueError, TypeError, RecursionError, SessionCorruptError):
                    logger.warning("cannot read session identity for recovery: %s", path)
                    return None
                # A legacy filename can be visible even when not writable.
                if observe is not None:
                    observe(path, head, token, handle)
            if resolve(head.session_id) != path:
                return None
            return RecoverySource(
                head.session_id, head.created_at, path, self.path(head.session_id), token
            )

        def journals() -> Iterator[os.DirEntry[str]]:
            with os.scandir(self.root) as entries:
                for entry in entries:
                    check_cancel(cancel_check)
                    if os.path.normcase(Path(entry.name).suffix) == ".jsonl":
                        yield entry

        # Only first opens on Windows showed substantial blocking. Keep
        # ordinary recovery streaming and limit cold work to eight requests
        # in flight. Workers own their handles and never publish to SQLite.
        if os.name != "nt" or not cold_inventory:
            yield from filter(None, map(inspect, journals()))
            return
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="directory-read") as pool:
            for group in batched(journals(), 8):
                check_cancel(cancel_check)
                results = pool.map(inspect, group) if len(group) == 8 else map(inspect, group)
                yield from filter(None, results)
