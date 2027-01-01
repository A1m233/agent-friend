"""Bounded evidence for extending a previously verified journal prefix."""

from __future__ import annotations

import os
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO

from .store_types import SourceVersion, version_of

_EDGE = 4096


@dataclass
class JournalEdges:
    head_size: int = 0
    head_digest: str = ""
    tail_size: int = 0
    tail_digest: str = ""

    def initial_header(self, data: bytes) -> None:
        self.head_size = min(len(data), _EDGE)
        self.head_digest = sha256(data[: self.head_size]).hexdigest()

    def record(self, path: Path | None, version: SourceVersion, last: bytes | None = None) -> None:
        """Reuse bytes the writer already owns, including a single-line new journal."""
        end = version[2]
        if last and len(last) == end:
            self.initial_header(last)
        if last and self.head_digest:
            self.tail_size = min(len(last), _EDGE)
            self.tail_digest = sha256(last[-self.tail_size :]).hexdigest()
            return
        # Optional evidence only. A writer can still hold an exclusive lock
        # on Windows. A missing proof disallows catch-up, never publication.
        self.head_digest = self.tail_digest = ""
        if path is not None:
            try:
                with path.open("rb") as stream:
                    if version_of(os.fstat(stream.fileno())) == version:
                        self.read_from(stream, end)
            except OSError:
                self.head_digest = self.tail_digest = ""

    def read_from(self, stream: BinaryIO, end: int) -> None:
        self.head_size = self.tail_size = min(end, _EDGE)
        stream.seek(0)
        self.head_digest = sha256(stream.read(self.head_size)).hexdigest()
        stream.seek(end - self.tail_size)
        self.tail_digest = sha256(stream.read(self.tail_size)).hexdigest()

    def matches(self, stream: BinaryIO, end: int) -> bool:
        if any(
            type(size) is not int or not 0 < size <= min(end, _EDGE)
            for size in (self.head_size, self.tail_size)
        ):
            return False
        stream.seek(0)
        if sha256(stream.read(self.head_size)).hexdigest() != self.head_digest:
            return False
        stream.seek(end - self.tail_size)
        tail = stream.read(self.tail_size)
        return tail.endswith(b"\n") and sha256(tail).hexdigest() == self.tail_digest
