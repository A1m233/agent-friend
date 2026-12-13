"""Disposable evidence that a specific startup journal generation has no open work."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO

from ..file_fingerprint import file_fingerprint
from . import edit_journal
from .errors import SessionCorruptError
from .events import Event
from .query import CancelCheck, check_cancel
from .read_views.configuration import write_cache
from .session import Session

logger = logging.getLogger(__name__)


def _fingerprint(handle: BinaryIO) -> list[int] | None:
    try:
        return file_fingerprint(handle)
    except OSError:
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

    def _record(self) -> dict[str, object]:
        # Invalidate old proofs if the set of recoverable transaction facts changes.
        return {
            "schema": 1,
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

    def already_checked(self) -> bool:
        if self.marker is None or self.fingerprint is None:
            return False
        try:
            with self.marker.open("rb") as handle:
                data = handle.read(8193)
            return len(data) <= 8192 and json.loads(data) == self._record() and self.still_current()
        except (OSError, ValueError, RecursionError):
            return False

    def remember(self, session: Session) -> None:
        version = session.loaded_source_version
        if (
            self.marker is None
            or self.fingerprint is None
            or version is None
            or session.session_id != self.session_id
            or session.created_at != self.created_at
            or list(version[:4]) != self.fingerprint[:4]
            or not self.still_current()
        ):
            return
        try:
            write_cache(self.marker, self._record())
        except OSError:
            logger.debug("could not cache startup recovery check", exc_info=True)


class RecoveryChecks:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, session_id: str) -> Path:
        return self.root / ".tool-recovery" / (sha256(session_id.encode()).hexdigest() + ".json")

    def delete(self, session_id: str) -> None:
        self.path(session_id).unlink(missing_ok=True)

    def sources(
        self, resolve: Callable[[str], Path | None], cancel_check: CancelCheck
    ) -> Iterator[RecoverySource]:
        with os.scandir(self.root) as entries:
            for entry in entries:
                check_cancel(cancel_check)
                path = Path(entry.path)
                if os.path.normcase(path.suffix) != ".jsonl":
                    continue
                try:
                    if not entry.is_file():
                        continue
                    with path.open("rb") as handle:
                        token = _fingerprint(handle)
                        head = _identity(handle, cancel_check)
                        if not isinstance(head.session_id, str) or not head.session_id:
                            raise SessionCorruptError("会话首行缺有效标识")
                        if token is not None and token != _fingerprint(handle):
                            token = None
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, TypeError, RecursionError, SessionCorruptError):
                    logger.warning("cannot read session identity for recovery: %s", path)
                    continue
                if resolve(head.session_id) == path:
                    yield RecoverySource(
                        head.session_id, head.created_at, path, self.path(head.session_id), token
                    )
