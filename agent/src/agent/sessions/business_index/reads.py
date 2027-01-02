"""Bounded contention handling for replayable business-index reads."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import sleep
from typing import Literal

from ..errors import SessionIndexBusyError
from ..query import CancelCheck, check_cancel


def is_index_busy(error: sqlite3.Error) -> bool:
    return (getattr(error, "sqlite_errorcode", 0) & 0xFF) in {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    }


def is_index_corrupt(error: sqlite3.Error) -> bool:
    return (getattr(error, "sqlite_errorcode", 0) & 0xFF) in {
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
    }


def retry_index_read[T](read: Callable[[], T], cancel: CancelCheck) -> T:
    """Each attempt opens its own read transaction so the next can see a new snapshot."""
    delays = iter((0.01, 0.02, 0.04, 0.08))
    while True:
        check_cancel(cancel)
        try:
            return read()
        except sqlite3.Error as exc:
            check_cancel(cancel)
            if not is_index_busy(exc):
                raise
            delay = next(delays, None)
            if delay is None:
                raise SessionIndexBusyError("会话索引暂时繁忙，请重试") from exc
            sleep(delay)


def opening_pragma(
    db: sqlite3.Connection,
    statement: Literal["PRAGMA user_version", "PRAGMA journal_mode=WAL"],
    cancel: CancelCheck,
) -> sqlite3.Cursor:
    """The first statement may race another connection opening the WAL."""
    delays = iter((0.002, 0.005, 0.01))
    while True:
        check_cancel(cancel)
        try:
            return db.execute(statement)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) not in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_BUSY_RECOVERY,
            ):
                raise
            check_cancel(cancel)
            delay = next(delays, None)
            if delay is None:
                raise
            sleep(delay)


@contextmanager
def read_database(path: Path, cancel: CancelCheck = None) -> Iterator[sqlite3.Connection]:
    """Pin a read-only WAL snapshot without taking the maintenance writer's lock."""
    cancelled: list[BaseException] = []

    def progress() -> int:
        try:
            check_cancel(cancel)
        except BaseException as exc:
            cancelled.append(exc)
            return 1
        return 0

    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            db.row_factory = sqlite3.Row
            if cancel is not None:
                db.set_progress_handler(progress, 1000)
            db.execute("BEGIN")
            yield db
    except sqlite3.Error:
        if cancelled:
            raise cancelled[0] from None
        raise
