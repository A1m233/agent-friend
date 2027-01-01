from __future__ import annotations

import logging
import os
from pathlib import Path
from threading import Event

import pytest
from runtime_config.file_logging import RuntimeLogHandler


def make_record(text: str, level: int = logging.INFO) -> logging.LogRecord:
    return logging.LogRecord("source", level, "", 0, text, (), None)


def test_burst_is_coalesced_and_explicit_flush_and_close_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "burst.log"
    handler = RuntimeLogHandler(path)
    # Hold the scheduling deadline open so the test counts actual batches deterministically.
    monkeypatch.setattr(handler, "BATCH_SECONDS", 30.0)
    writes: list[int] = []
    original = handler._write_batch

    def write(batch: list[tuple[str, int]]) -> None:
        writes.append(len(batch))
        original(batch)

    monkeypatch.setattr(handler, "_write_batch", write)
    try:
        for i in range(200):
            handler.handle(make_record(f"事件 {i}"))
        handler.flush()
        assert writes == [200]
        assert path.read_text(encoding="utf-8").splitlines() == [f"事件 {i}" for i in range(200)]
        handler.handle(make_record("last"))
    finally:
        handler.close()
    assert writes == [200, 1]
    assert path.read_text(encoding="utf-8").endswith("last\n")


def test_stalled_disk_keeps_queue_bounded_and_preserves_error_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "slow.log"
    handler = RuntimeLogHandler(path)
    entered, release = Event(), Event()
    original = handler._write_batch

    def stall(batch: list[tuple[str, int]]) -> None:
        entered.set()
        release.wait(timeout=5)
        original(batch)

    monkeypatch.setattr(handler, "_write_batch", stall)
    try:
        handler.handle(make_record("initial", logging.ERROR))
        assert entered.wait(timeout=2)
        for _ in range(1_000):
            handler.handle(make_record("noise"))
        handler.handle(make_record("first failure", logging.ERROR))
        assert len(handler._pending) == handler.MAX_RECORDS
        assert handler._pending_bytes <= handler.MAX_BYTES
        assert handler._dropped == 1_000 - (handler.MAX_RECORDS - 1)
    finally:
        release.set()
        handler.close()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "initial"
    assert lines[-1] == "first failure"
    assert "file_log_gap dropped=745 unconfirmed=0" in lines


def test_normal_deadline_closes_without_waiting_for_a_stalled_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "close.log"
    handler = RuntimeLogHandler(path)
    entered, release = Event(), Event()
    original = handler._write_batch

    def stall(batch: list[tuple[str, int]]) -> None:
        entered.set()
        release.wait(timeout=5)
        original(batch)

    monkeypatch.setattr(handler, "_write_batch", stall)
    monkeypatch.setattr(handler, "DRAIN_SECONDS", 0.01)
    try:
        handler.handle(make_record("delayed"))
        assert entered.wait(timeout=2)
        limit = handler.MAX_BYTES - handler.ERROR_RESERVE
        handler.handle(make_record("x" * (limit - len(os.linesep))))
        assert handler._pending_bytes == limit
        assert handler._dropped == 0
        handler.handle(make_record("out-of-space"))
        handler.handle(make_record("critical", logging.ERROR))
        handler.close()
        assert handler._worker is not None and handler._worker.is_alive()
        assert handler._pending_bytes <= handler.MAX_BYTES
        assert handler._dropped == 1
    finally:
        release.set()
        handler.close()
    handler._worker.join(timeout=2)
    assert not handler._worker.is_alive()
    saved = path.read_text(encoding="utf-8")
    assert saved.endswith("critical\n")
    assert "out-of-space" not in saved


def test_rotating_a_batch_counts_utf8_and_platform_newlines(tmp_path: Path) -> None:
    path = tmp_path / "rotate.log"
    handler = RuntimeLogHandler(path)
    handler.BATCH_SECONDS = 30.0
    messages = [f"事件 {n}" for n in range(8)]
    size = len((messages[0] + os.linesep).encode("utf-8"))
    handler.maxBytes = 2 * size + 1
    handler.backupCount = 2
    try:
        for message in messages:
            handler.handle(make_record(message))
    finally:
        handler.close()
    for index in range(3):
        segment = path.with_name(f"rotate.log.{index}") if index else path
        start = 6 - 2 * index
        assert segment.read_text(encoding="utf-8").splitlines() == messages[start : start + 2]
        assert segment.stat().st_size == 2 * size
    assert not path.with_name("rotate.log.3").exists()


def test_write_failure_does_not_echo_private_content_and_next_batch_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "failure.log"
    handler = RuntimeLogHandler(path)
    original = handler._write_batch

    def fail(batch: list[tuple[str, int]]) -> None:
        raise OSError("private-error-content")

    try:
        monkeypatch.setattr(handler, "_write_batch", fail)
        handler.handle(make_record("private-message"))
        handler.flush()
        monkeypatch.setattr(handler, "_write_batch", original)
        handler.handle(make_record("recovered"))
    finally:
        handler.close()
    text = path.read_text(encoding="utf-8")
    stderr = capsys.readouterr().err
    assert "file_log_gap dropped=0 unconfirmed=1" in text
    assert "recovered" in text
    assert "private" not in stderr + text
    assert "file log write failed" in stderr


def test_invalid_and_oversized_messages_report_gaps(tmp_path: Path) -> None:
    path = tmp_path / "big.log"
    handler = RuntimeLogHandler(path)
    try:
        handler.handle(make_record("secret" * (handler.MAX_BYTES // 6 + 1)))
        handler.flush()
        handler.handle(make_record("invalid \ud800"))
    finally:
        handler.close()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines == ["file_log_gap dropped=1 unconfirmed=0"] * 2
