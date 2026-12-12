"""Read nonempty JSONL records backwards from a pinned file prefix."""

from __future__ import annotations

from collections.abc import Iterator
from typing import BinaryIO

from ..query import CancelCheck, check_cancel

CHUNK_BYTES = 64 * 1024


class SnapshotReadError(OSError):
    """The pinned journal prefix could not be read."""


def reverse_lines(
    source: BinaryIO,
    length: int,
    metrics: dict[str, int] | None = None,
    cancel_check: CancelCheck = None,
) -> Iterator[tuple[int, bytes, bool]]:
    position = length
    # Keep fragments separately: concatenating a large record on every chunk is quadratic.
    pending: list[bytes] = []
    while position:
        check_cancel(cancel_check)
        size = min(CHUNK_BYTES, position)
        position -= size
        try:
            source.seek(position)
            chunk = source.read(size)
        except OSError as exc:
            raise SnapshotReadError(str(exc)) from exc
        if metrics is not None:
            metrics["readBytes"] += len(chunk)
        if len(chunk) != size:
            raise SnapshotReadError("diagnostic snapshot truncated")
        pieces = chunk.split(b"\n")
        # The rightmost piece continues the partial record from the next chunk.
        pending.append(pieces.pop())
        if pieces:
            tail = b"".join(reversed(pending))
            offset = position + sum(len(p) + 1 for p in pieces)
            if tail.strip():
                yield offset, tail, False
            for index in range(len(pieces) - 1, 0, -1):
                offset -= len(pieces[index]) + 1
                if pieces[index].strip():
                    yield offset, pieces[index], False
            pending = [pieces[0]]
    tail = b"".join(reversed(pending))
    if tail.strip():
        yield 0, tail, False
    if metrics is not None:
        metrics["scanStart"] = position
