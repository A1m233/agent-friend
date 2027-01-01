"""Bounded file output for ordinary Bridge, Memory and Voice logs."""

from __future__ import annotations

import logging
import os
import sys
from contextlib import suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Condition, Thread


class RuntimeLogHandler(RotatingFileHandler):
    """One pending batch and one in-flight batch per file, no polling while idle."""

    MAX_RECORDS = 256
    MAX_BYTES = 512 * 1024
    ERROR_RESERVE = 64 * 1024
    BATCH_SECONDS = 0.2
    DRAIN_SECONDS = 0.3

    def __init__(self, path: Path) -> None:
        self._ready = Condition()
        self._worker: Thread | None = None
        self._pending: list[tuple[str, int]] = []
        self._pending_bytes = 0
        self._dropped = 0
        self._writing = False
        self._urgent = False
        self._stopping = False
        super().__init__(path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")

    @staticmethod
    def _line(text: str) -> tuple[str, int]:
        # TextIOWrapper expands LF to CRLF on Windows.
        return text, len(text.encode("utf-8")) + (text.count("\n") if os.linesep == "\r\n" else 0)

    def emit(self, record: logging.LogRecord) -> None:
        # Format once, after the originating thread's filters. Never queue request
        # objects, traceback frames or mutable LogRecord instances.
        try:
            line, size = self._line(self.format(record) + self.terminator)
        except Exception:
            line, size = "", self.MAX_BYTES + 1
        with self._ready:
            if self._stopping:
                return
            if self._worker is None:
                worker = Thread(
                    target=self._run, name="af-log-" + Path(self.baseFilename).stem, daemon=True
                )
                try:
                    worker.start()
                except RuntimeError:
                    self._dropped += 1
                    return
                self._worker = worker
            urgent = record.levelno >= logging.ERROR
            first = not self._pending
            # Leave room for a first error even during a flood of routine messages.
            capacity = self.MAX_BYTES if urgent else self.MAX_BYTES - self.ERROR_RESERVE
            if (
                len(self._pending) >= self.MAX_RECORDS - int(not urgent)
                or self._pending_bytes + size > capacity
            ):
                self._dropped += 1
            else:
                self._pending.append((line, size))
                self._pending_bytes += size
            self._urgent |= (
                urgent
                or self._dropped > 0
                or self._pending_bytes >= 64 * 1024
                or len(self._pending) >= self.MAX_RECORDS - 1
            )
            if first or self._urgent:
                self._ready.notify()

    def _run(self) -> None:
        # Never acquire Handler.lock here. logging.shutdown holds it while draining.
        unconfirmed = 0
        while True:
            with self._ready:
                self._ready.wait_for(lambda: bool(self._pending or self._dropped or self._stopping))
                if self._stopping and not (self._pending or self._dropped):
                    break
                self._ready.wait_for(lambda: self._urgent or self._stopping, self.BATCH_SECONDS)
                batch, self._pending = self._pending, []
                dropped, self._dropped = self._dropped, 0
                self._pending_bytes = 0
                self._urgent = False
                self._writing = True
            count = len(batch)
            try:
                if dropped or unconfirmed:
                    notice = logging.LogRecord(
                        "runtime_logging",
                        logging.WARNING,
                        "",
                        0,
                        "file_log_gap dropped=%d unconfirmed=%d",
                        (dropped, unconfirmed),
                        None,
                    )
                    batch.insert(0, self._line(self.format(notice) + self.terminator))
                self._write_batch(batch)
                unconfirmed = 0
            except Exception:
                # A partial write cannot be safely replayed. Avoid handleError(),
                # which can print the failed message and arguments to stderr.
                self._close_stream()
                if not unconfirmed:
                    with suppress(Exception):
                        print(
                            "Runtime file log write failed. Some records may be missing.",
                            file=sys.stderr,
                        )
                unconfirmed += count + dropped
            finally:
                with self._ready:
                    self._writing = False
                    self._ready.notify_all()
        self._close_stream()

    def _write_batch(self, batch: list[tuple[str, int]]) -> None:
        if self.stream is None:
            self.stream = self._open()
        offset = self.stream.tell()
        chunk: list[str] = []
        for line, size in batch:
            if offset and self.maxBytes > 0 and offset + size >= self.maxBytes:
                if chunk:
                    self.stream.write("".join(chunk))
                    chunk.clear()
                self.doRollover()
                offset = 0
            chunk.append(line)
            offset += size
        self.stream.write("".join(chunk))
        self.stream.flush()

    def _close_stream(self) -> None:
        stream, self.stream = self.stream, None
        if stream is not None:
            with suppress(OSError, ValueError):
                stream.close()

    def flush(self) -> None:
        with self._ready:
            if self._pending or self._dropped:
                self._urgent = True
                self._ready.notify()
            self._ready.wait_for(
                lambda: not (self._pending or self._writing or self._dropped), self.DRAIN_SECONDS
            )

    def close(self) -> None:
        with self._ready:
            if self._stopping:
                return
            self._stopping = True
            self._ready.notify()
        if self._worker is None:
            self._close_stream()
        else:
            self._worker.join(self.DRAIN_SECONDS)
        # FileHandler.close() would also synchronously flush a potentially stalled stream.
        logging.Handler.close(self)
