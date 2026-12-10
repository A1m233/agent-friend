"""Receive count-worker evidence outside the bounded process output tail."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

from .types import RootBinding, relative_location

# A canonical 4096-character relative path can expand to 12 ASCII bytes per
# character in JSON. The worker also caps the plan at 4096 entries.
_MAX_LINE = 64 * 1024
_MAX_ENTRIES = 4096


class CountJournal:
    def __init__(
        self, path: Path, operation: str, binding: RootBinding, acknowledgement: Path
    ) -> None:
        self.operation = operation
        self.volume = binding.volume
        self.buffer = bytearray()
        self.intents = 0
        self.changed = 0
        self.acknowledged = 0
        self.completed = 0
        self.acknowledgement = acknowledgement
        self.invalid = False
        self.terminal: dict[str, Any] | None = None
        # Replace the previous session journal only after creating a complete
        # header. A crash with no terminal record leaves an unknown outcome.
        stage = path.with_suffix(f".{uuid4().hex}.tmp")
        try:
            with stage.open("xb") as header:
                header.write(
                    json.dumps({"operation_id": operation, "root": asdict(binding)}).encode()
                    + b"\n"
                )
                header.flush()
                os.fsync(header.fileno())
            os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)
        self.stream: BinaryIO = path.open("ab")

    def close(self) -> None:
        self.stream.close()

    @property
    def pending(self) -> bool:
        return self.intents != self.completed

    def receive(self, chunk: bytes) -> None:
        if self.invalid or self.stream.closed:
            return
        try:
            for i, part in enumerate(chunk.split(b"\n")):
                if i:
                    self._line(bytes(self.buffer))
                    self.buffer.clear()
                if len(self.buffer) + len(part) > _MAX_LINE:
                    raise ValueError("oversize count journal record")
                self.buffer.extend(part)
            self.stream.flush()
        except (ValueError, TypeError, KeyError, OSError, RecursionError, AttributeError):
            # Never interrupt the process listener or silently certify a prefix.
            self.invalid = True
            self.buffer.clear()

    def _line(self, raw: bytes) -> None:
        row = json.loads(raw)
        if self.terminal is not None or not isinstance(row, dict):
            raise ValueError
        if "schema_version" in row:
            if (
                row.get("schema_version") != 1
                or row.get("operation_id") != self.operation
                or row.get("changed") != []
                or type(row.get("journal_intents")) is not int
                or row["journal_intents"] != self.intents
                or type(row.get("changed_count")) is not int
                or row["changed_count"] != self.changed
                or (row.get("status") == "verified" and self.pending)
            ):
                raise ValueError
            self.terminal = row
        elif set(row) == {"intent", "relative_path", "binding"}:
            if (
                self.acknowledged != self.completed
                or type(row["intent"]) is not int
                or row["intent"] != self.intents
                or self.intents >= _MAX_ENTRIES
                or not isinstance(row["relative_path"], str)
                or relative_location(row["relative_path"]) == "."
                or RootBinding(**row["binding"]).volume != self.volume
            ):
                raise ValueError
            self.intents += 1
        elif set(row) == {"checkpoint"}:
            if (
                type(row["checkpoint"]) is not int
                or row["checkpoint"] != self.intents
                or self.intents <= self.acknowledged
                or self.acknowledged != self.completed
            ):
                raise ValueError
            self.stream.write(raw + b"\n")
            self.stream.flush()
            os.fsync(self.stream.fileno())
            with self.acknowledgement.open("r+b") as ack:
                if ack.seek(0, os.SEEK_END) != self.acknowledged:
                    raise ValueError
                ack.write(b"1" * (self.intents - self.acknowledged))
            self.acknowledged = self.intents
            return
        elif set(row) in ({"changed"}, {"unchanged"}):
            seq = next(iter(row.values()))
            if self.completed >= self.acknowledged or type(seq) is not int or seq != self.completed:
                raise ValueError
            self.changed += int("changed" in row)
            self.completed += 1
        else:
            raise ValueError
        self.stream.write(raw + b"\n")

    def finish(self) -> dict[str, Any]:
        if self.invalid or self.buffer or self.terminal is None:
            raise ValueError("incomplete count journal")
        self.stream.flush()
        os.fsync(self.stream.fileno())
        return self.terminal
