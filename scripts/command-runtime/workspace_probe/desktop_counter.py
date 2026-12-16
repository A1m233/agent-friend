"""Host-owned counters for the fixed desktop commands in a bound qualification workspace."""

from __future__ import annotations

import threading
from contextlib import AbstractContextManager, ExitStack
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from agent.session_workspaces import native
    from agent.session_workspaces.types import RootBinding

MATCH = "AF191_OK"
PHASES = ("host_first", "exec_first", "host_retry", "exec_retry", "python_healthy")


def counter_names(nonce: str) -> dict[str, str]:
    value = UUID(nonce)
    if value.version != 4 or value.hex != nonce:
        raise ValueError("invalid fixture")
    return {phase: f"af191-{phase}-{nonce}.txt" for phase in PHASES}


class DesktopCounters(AbstractContextManager):
    def __init__(self, nonce: str, scope: Path, binding: RootBinding):
        self.names = counter_names(nonce)
        self.scope = scope
        self.binding = binding
        self._pins = ExitStack()
        self._prepared: set[str] = set()
        self._lock = threading.Lock()
        self._closed = False

    def __exit__(self, *args: object) -> None:
        with self._lock:
            self._closed = True
            self._pins.close()

    def _check_scope(self, pinned: native.PinnedObject) -> None:
        if self._closed or pinned.path != self.scope or pinned.binding != self.binding:
            raise ValueError("counter scope changed")
        pinned._open_handle()

    def prepare(self, pinned: native.PinnedObject, phase: str) -> None:
        from agent.session_workspaces import native

        with self._lock:
            self._check_scope(pinned)
            if phase not in self.names or phase in self._prepared:
                raise ValueError("unexpected counter preparation")
            name = self.names[phase]
            with (self.scope / name).open("xb"):
                # Retain a shared-read/write handle across dispatch. Windows refuses replacement.
                self._pins.enter_context(native.pin_relative(pinned, name, directory=False))
            self._prepared.add(phase)

    def counts(self, pinned: native.PinnedObject) -> dict[str, int]:
        with self._lock:
            self._check_scope(pinned)
            counts = {}
            for phase, name in self.names.items():
                path = self.scope / name
                if phase not in self._prepared:
                    try:
                        path.lstat()
                    except FileNotFoundError:
                        counts[phase] = 0
                        continue
                    raise ValueError("unexpected existing counter")
                expected = MATCH.encode("ascii") + (b"\n" if phase == "python_healthy" else b"\r\n")
                with path.open("rb") as stream:
                    content = stream.read(len(expected) + 1)
                if content not in (b"", expected):
                    raise ValueError("invalid counter or repeated execution")
                counts[phase] = int(content == expected)
            return counts
