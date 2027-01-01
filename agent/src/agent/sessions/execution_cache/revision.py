"""Bounded checks on a pinned journal. These never certify the entire file."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import BinaryIO

from ..store_types import SourceVersion

_EDGE = 4096


@dataclass(frozen=True)
class Revision:
    version: SourceVersion
    anchor: str
    bytes_read: int

    @property
    def token(self) -> str:
        # Cannot be used where an exact SHA-256 of every source byte is required.
        return "edges-v1:" + self.anchor


def revision(source: BinaryIO, version: SourceVersion, end: int) -> Revision:
    """Check the journal header and the last bytes of a claimed durable boundary."""
    if not 0 < end <= version[2]:
        raise ValueError("invalid journal boundary")
    source.seek(0)
    head = source.read(min(_EDGE, end))
    offset = max(_EDGE, end - _EDGE)
    tail = b""
    if offset < end:
        source.seek(offset)
        tail = source.read(end - offset)
    count = len(head) + len(tail)
    if count != min(end, _EDGE * 2):
        raise ValueError("truncated journal boundary")
    digest = sha256(b"af:journal-edges:v1\0" + end.to_bytes(8, "big") + head + tail)
    return Revision(version, digest.hexdigest(), count)
