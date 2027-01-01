"""``agent_bridge.app._configure_logging`` 单测。

覆盖：
- root logger 同时挂载 stream + RotatingFileHandler
- ``memory`` logger ``propagate=False`` 且有独立 file handler
- format prefix 符合 ``{ISO8601 ms} [{LEVEL:5}] [{name}] {message}``
- 反复调用不重复挂 handler
- ``AGENT_FRIEND_LOG_DIR`` env 把日志写到临时目录
"""

from __future__ import annotations

import logging
import typing
from collections.abc import Iterator
from pathlib import Path

import pytest
from agent.paths import LOG_DIR_ENV
from agent_bridge.app import IsoLocalFormatter, _configure_logging
from runtime_config.file_logging import RuntimeLogHandler


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    """每次测试前清理 memory / root handler，避免跨测试状态污染。"""
    root = logging.getLogger()
    memory = logging.getLogger("memory")
    old_handlers = {logger: logger.handlers[:] for logger in (root, memory)}
    old_level, old_propagate = root.level, memory.propagate
    for logger, handlers in old_handlers.items():
        for handler in handlers:
            logger.removeHandler(handler)
    memory.propagate = True
    yield
    for logger, handlers in old_handlers.items():
        for handler in list(logger.handlers):
            if isinstance(handler, RuntimeLogHandler) or type(handler) is logging.StreamHandler:
                logger.removeHandler(handler)
                handler.close()
        for handler in handlers:
            logger.addHandler(handler)
    root.setLevel(old_level)
    memory.propagate = old_propagate


def test_root_has_stream_and_file_handler(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(LOG_DIR_ENV, str(tmp_path))
    _configure_logging("INFO")

    root = logging.getLogger()
    assert any(isinstance(h, logging.StreamHandler) for h in root.handlers)
    assert any(
        isinstance(h, logging.handlers.RotatingFileHandler)
        and h.baseFilename == str(tmp_path / "agent_bridge.log")
        for h in root.handlers
    )


def test_packaged_logging_keeps_file_without_duplicate_console(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(LOG_DIR_ENV, str(tmp_path))
    _configure_logging("INFO", console=False)
    root = logging.getLogger()
    assert not any(type(handler) is logging.StreamHandler for handler in root.handlers)
    assert any(
        isinstance(handler, logging.handlers.RotatingFileHandler) for handler in root.handlers
    )
    root.warning("single-file-record")
    for handler in root.handlers:
        handler.flush()
    assert (tmp_path / "agent_bridge.log").read_text(encoding="utf-8").count(
        "single-file-record"
    ) == 1


def test_memory_logger_isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(LOG_DIR_ENV, str(tmp_path))
    _configure_logging("INFO")

    memory = logging.getLogger("memory")
    assert memory.propagate is False
    assert len(memory.handlers) == 1
    assert isinstance(memory.handlers[0], logging.handlers.RotatingFileHandler)
    assert memory.handlers[0].baseFilename == str(tmp_path / "memory.log")


def test_memory_log_does_not_propagate_to_root_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(LOG_DIR_ENV, str(tmp_path))
    _configure_logging("INFO")

    memory = logging.getLogger("memory")
    memory.info("memory-only-message")
    memory.handlers[0].flush()

    bridge_log = tmp_path / "agent_bridge.log"
    memory_log = tmp_path / "memory.log"
    assert memory_log.exists()
    assert "memory-only-message" in memory_log.read_text(encoding="utf-8")
    assert not bridge_log.exists() or "memory-only-message" not in bridge_log.read_text(
        encoding="utf-8"
    )


def test_format_prefix_matches_design() -> None:
    formatter = IsoLocalFormatter()
    record = logging.LogRecord(
        name="agent.runtime.listeners",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="cursor feed thread spawned",
        args=(),
        exc_info=None,
    )
    record.created = 1750325025.123
    text = formatter.format(record)
    assert text.startswith("2025-06-19T")
    assert "[INFO ]" in text
    assert "[agent.runtime.listeners]" in text
    assert "cursor feed thread spawned" in text


def test_repeated_calls_do_not_duplicate_handlers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(LOG_DIR_ENV, str(tmp_path))
    _configure_logging("INFO")
    previous = [
        h
        for logger in (logging.getLogger(), logging.getLogger("memory"))
        for h in logger.handlers
        if isinstance(h, RuntimeLogHandler)
    ]
    logging.getLogger("memory").info("before-reconfiguration")
    _configure_logging("INFO")

    assert len(previous) == 2
    assert all(h.stream is None for h in previous)
    assert "before-reconfiguration" in (tmp_path / "memory.log").read_text(encoding="utf-8")
    root = logging.getLogger()
    assert len(root.handlers) == 2
    memory = logging.getLogger("memory")
    assert len(memory.handlers) == 1


def test_rotation_creates_backup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """用小 maxBytes 触发滚文件：写超阈值后 .1 出现。"""
    monkeypatch.setenv(LOG_DIR_ENV, str(tmp_path))
    _configure_logging("INFO")

    memory = logging.getLogger("memory")
    handler = typing.cast(logging.handlers.RotatingFileHandler, memory.handlers[0])
    # 临时把阈值降到 128 字节以触发 rotation
    handler.maxBytes = 128
    handler.backupCount = 2

    for _ in range(50):
        memory.info("x" * 50)

    handler.flush()
    backups = list(tmp_path.glob("memory.log*"))
    assert any(b.name == "memory.log.1" for b in backups)
    assert len(backups) <= 3


def test_unwritable_logs_do_not_block_startup_or_leak_memory_to_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "not-a-directory"
    path.write_text("occupied", encoding="utf-8")
    monkeypatch.setenv(LOG_DIR_ENV, str(path))
    _configure_logging("INFO", console=False)
    logging.getLogger("memory").error("private-memory")
    logging.getLogger().warning("test-bridge-error")
    stderr = capsys.readouterr().err
    assert "file log unavailable" in stderr
    assert "test-bridge-error" in stderr
    assert "private-memory" not in stderr


def test_media_privacy_filters_apply_before_background_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_bridge.protocols.im.adapters.qq_media_logging import private_media_transport

    monkeypatch.setenv(LOG_DIR_ENV, str(tmp_path))
    _configure_logging("INFO", console=False)
    transport = logging.getLogger("httpx")
    with private_media_transport():
        transport.error("signed-url?token=private")
    transport.error("ordinary-error")
    logging.getLogger().handlers[0].flush()
    written = (tmp_path / "agent_bridge.log").read_text(encoding="utf-8")
    assert "ordinary-error" in written
    assert "private" not in written
