"""Coordinate short asset changes and long-lived publication across processes."""

from __future__ import annotations

import os
import re
import secrets
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

import portalocker


class PublicationRegistry:
    """One lock per attachment root, one transferable OS handle per active asset.

    A mark only looks at the business stores *outside* the file lock. A publisher
    that starts during this interval invalidates its token before taking a hold.
    Looking solely for live handles at sweep time would miss a transfer that has
    already finished and published a new reference to a previously read source.
    """

    def __init__(self, root: Path) -> None:
        self._directory = root / ".publication"
        self._directory.mkdir(exist_ok=True)
        self._token = self._directory / "mark"
        self._mutex = threading.RLock()
        self._held = False

    @contextmanager
    def guard(self) -> Iterator[None]:
        # A checked sweep also enters the ordinary, independently safe sweep path.
        with self._mutex:
            if self._held:
                yield
                return
            with portalocker.Lock(self._directory / "guard", "a+b", timeout=2, check_interval=0.01):
                self._held = True
                try:
                    yield
                finally:
                    self._held = False

    def invalidate(self) -> None:
        self._token.unlink(missing_ok=True)

    def pin(self, ids: set[str], lifetime: ExitStack) -> None:
        """Caller verifies the blobs and registers all pins in the same guard."""
        self.invalidate()
        for asset in ids:
            path = self._directory / f"{asset}.{secrets.token_hex(16)}.hold"
            # Release may run on the writer thread after the caller's HTTP timeout.
            # Only this publication ever creates this name, even after a crash.
            lease = portalocker.Lock(path, "x+b", timeout=0)
            lease.acquire()
            lifetime.callback(_discard, path)
            lifetime.callback(lease.release)

    def active(self) -> set[str]:
        protected = set()
        with os.scandir(self._directory) as entries:
            for entry in entries:
                if not entry.name.endswith(".hold"):
                    continue
                if not re.fullmatch(r"[a-f0-9]{64}\.[a-f0-9]{32}\.hold", entry.name):
                    raise ValueError("unrecognized attachment publication")
                path = Path(entry.path)
                try:
                    # Never wait for a publisher. OS locks die with the process.
                    with portalocker.Lock(path, "r+b", timeout=0):
                        pass
                except portalocker.AlreadyLocked:
                    protected.add(entry.name[:64])
                except FileNotFoundError:
                    # The publishing thread retired it after directory enumeration.
                    continue
                else:
                    _discard(path)
        return protected

    def snapshot(self) -> tuple[bytes, set[str]]:
        with self.guard():
            token = secrets.token_bytes(16)
            self._token.write_bytes(token)
            return token, self.active()

    @contextmanager
    def sweep(self, token: bytes) -> Iterator[None]:
        with self.guard():
            try:
                current = self._token.read_bytes()
            except FileNotFoundError:
                current = None
            if current != token:
                raise InterruptedError("attachment ownership changed during mark")
            self.invalidate()
            yield


def _discard(path: Path) -> None:
    # The probe and the publisher can close concurrently. A busy file is safe
    # to leave behind for the next scan, even if this process exits immediately.
    with suppress(OSError):
        path.unlink(missing_ok=True)
