"""``voice_bridge.app._configure_logging`` file handler tests."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest
from runtime_config.file_logging import RuntimeLogHandler
from voice_bridge.app import _configure_logging


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    root = logging.getLogger()
    previous, level = root.handlers[:], root.level
    for handler in previous:
        root.removeHandler(handler)
    yield
    for handler in list(root.handlers):
        if isinstance(handler, RuntimeLogHandler) or type(handler) is logging.StreamHandler:
            root.removeHandler(handler)
            handler.close()
    for handler in previous:
        root.addHandler(handler)
    root.setLevel(level)


def test_file_log_uses_rotating_handler(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path))
    _configure_logging("INFO", file_log=True)

    root = logging.getLogger()
    file_handlers = [
        handler
        for handler in root.handlers
        if isinstance(handler, RotatingFileHandler)
        and getattr(handler, "_agent_friend_voice_bridge_file", False)
    ]
    assert len(file_handlers) == 1
    assert file_handlers[0].baseFilename == str(tmp_path / "voice_bridge.log")
    assert file_handlers[0].maxBytes == 10 * 1024 * 1024
    assert file_handlers[0].backupCount == 5


def test_frozen_file_logger_does_not_duplicate_console(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys

    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    _configure_logging("INFO", file_log=True)
    assert not any(
        type(handler) is logging.StreamHandler for handler in logging.getLogger().handlers
    )
    assert any(isinstance(handler, RotatingFileHandler) for handler in logging.getLogger().handlers)


def test_repeated_file_log_setup_does_not_duplicate_handler(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path))
    _configure_logging("INFO", file_log=True)
    _configure_logging("INFO", file_log=True)

    root = logging.getLogger()
    assert (
        sum(getattr(handler, "_agent_friend_voice_bridge_file", False) for handler in root.handlers)
        == 1
    )


def test_voice_reconfigure_level_and_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path))
    _configure_logging("WARNING", file_log=True)
    root = logging.getLogger()
    first = next(h for h in root.handlers if isinstance(h, RuntimeLogHandler))
    _configure_logging("INFO", file_log=True)
    root.info("speech-start")
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "second"))
    _configure_logging("INFO", file_log=True)
    assert first.stream is None
    root.info("speech-end")
    _configure_logging("INFO", file_log=False)
    assert not any(isinstance(h, RuntimeLogHandler) for h in root.handlers)
    assert "speech-start" in (tmp_path / "voice_bridge.log").read_text(encoding="utf-8")
    assert "speech-end" in (tmp_path / "second/voice_bridge.log").read_text(encoding="utf-8")
