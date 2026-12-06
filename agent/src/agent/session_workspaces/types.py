"""Facts returned by a read-only workspace inspection."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Literal

FailureKind = Literal["access_denied", "changed", "unsafe_path", "scan_limit", "io_error"]


@dataclass(frozen=True)
class RootBinding:
    """Identity measured by the caller, independent of the directory name."""

    volume: int
    file_id: str

    def __post_init__(self) -> None:
        if (
            type(self.volume) is not int
            or not 0 <= self.volume < 2**64
            or not re.fullmatch("[0-9a-f]{32}", self.file_id)
            or not int(self.file_id, 16)
        ):
            raise ValueError("invalid workspace root identity")


@dataclass(frozen=True)
class HostExclusion:
    """One host-inspected branch excluded from worker access for this request."""

    relative_path: str
    binding: RootBinding
    directory: bool
    entries: int


def relative_location(value: str) -> str:
    """Accept a canonical path relative to the bound root, on every platform."""
    if value == ".":
        return value
    if (
        not value
        or len(value) > 4096
        or PureWindowsPath(value).anchor
        or "\\" in value
        or ":" in value
        or any(
            not part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
            for part in value.split("/")
        )
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("invalid workspace-relative location")
    return value


@dataclass(frozen=True)
class AccessFailure:
    kind: FailureKind
    relative_path: str | None
    winerror: int | None = None
    errno: int | None = None


@dataclass(frozen=True)
class Usage:
    """Totals include the proposed addition; incomplete totals are lower bounds."""

    status: Literal["compliant", "exceeded", "unknown"]
    files: int
    bytes: int
    failure: AccessFailure | None = None
    limit_exceeded: bool = False
