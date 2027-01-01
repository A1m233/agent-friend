"""Small persistence value types shared without importing the store implementation."""

from __future__ import annotations

import os
from dataclasses import dataclass

SourceVersion = tuple[int, int, int, int, int]


def version_of(info: os.stat_result) -> SourceVersion:
    # Windows stat and fstat can disagree about ctime. Birthtime describes
    # the same identity on both paths.
    identity_time = getattr(info, "st_birthtime_ns", info.st_ctime_ns)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, identity_time)


@dataclass(frozen=True)
class SessionLoadDiagnostics:
    """Content-free facts about recoverable malformed JSONL records."""

    parse_error_count: int = 0
    malformed_bytes: int = 0
    last_error_line: int | None = None
    unhandled_tail_corruption: bool = False


@dataclass
class SessionReadState:
    """Metadata published as a streaming read reaches its validated end."""

    source_version: SourceVersion | None = None
    diagnostics: SessionLoadDiagnostics = SessionLoadDiagnostics()
    event_count: int = 0
    record_offset: int = 0
    record_size: int = 0
    record_sha256: str | None = None
    checkpoint_end: int = 0
    checkpoint_row: int = 0
    checkpoint_start: int = 0
    checkpoint_parent: tuple[int, str] | None = None
    last_commit: tuple[int, str] | None = None
    physical_event_count: int = 0


__all__ = ["SessionLoadDiagnostics"]
