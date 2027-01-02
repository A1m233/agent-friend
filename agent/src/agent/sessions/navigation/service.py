"""Navigation consumers share a directory, never a second execution history."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock, RLock, Thread

import portalocker

from ..errors import SessionPersistError
from ..metadata import SessionMetadataStore
from ..query import CancelCheck, check_cancel
from ..read_views.activity import affects_activity
from ..recovery_scan import RecoverySource
from ..store import JsonlSessionStore, SessionSummary
from .index import DirectoryChanges, DirectoryPage, NavigationCorruptError, NavigationIndex
from .projection import DirectoryProjection
from .watcher import DirectoryWatcher

logger = logging.getLogger(__name__)


class SessionDirectory:
    """A live view owned by the persistent session manager.

    Standalone readers start lazily. Bridge shares the initial inventory with
    tool reconciliation, even when an HTTP reader wins the startup race.
    """

    affects_activity = staticmethod(affects_activity)

    def __init__(self, store: JsonlSessionStore, metadata: SessionMetadataStore | None):
        self.store = store
        self.index = NavigationIndex(store.base_dir)
        self._projection = DirectoryProjection(store, metadata, self.index)
        self._publisher: Callable[[str], None] | None = None
        self._last_mark: str | None = None
        self._inventory = Lock()
        self._publication = RLock()
        self._stopping = Event()
        self._subscribed = Event()
        self._rescan = Event()
        self._worker: Thread | None = None
        self._calibrated = False
        self._share = False
        self._sources: list[RecoverySource] | None = None
        self._retry: set[str] = set()
        self._retry_paths: set[Path] = set()
        self._watcher = DirectoryWatcher(
            store.base_dir,
            metadata,
            paths=self._paths,
            changed=self._changed,
            invalidate=self._invalidate,
        )

    @property
    def started(self) -> bool:
        return self._worker is not None

    def set_publisher(self, publish: Callable[[str], None]) -> None:
        self._publisher = publish

    def _publish(self, mark: str) -> None:
        if mark == self._last_mark:
            return
        self._last_mark = mark
        if self._publisher is not None:
            try:
                self._publisher(mark)
            except Exception:
                logger.warning("directory notification deferred", exc_info=True)

    def _observed(self) -> None:
        # Another process can win publication into our shared database.
        # Its clients heard the hint. Our subscribers still need their own.
        if self._publisher is not None and self._calibrated:
            self._publish(self.index.watermark())

    def start(self, *, share_recovery: bool = False) -> None:
        if self.started:
            return
        self._share = share_recovery
        self._worker = Thread(target=self._maintain, name="session-directory-repair", daemon=True)
        self._worker.start()
        self._watcher.start()

    def close(self) -> None:
        self._stopping.set()
        self._rescan.set()
        self._subscribed.set()
        self._watcher.close()
        if self._worker is not None:
            self._worker.join()
            self._worker = None
        self._publisher = None
        self._sources = None
        if self.store.directory is self:
            self.store.directory = None

    def _check(self) -> None:
        if self._stopping.is_set():
            raise SessionPersistError("会话目录已停止")

    def _invalidate(self) -> None:
        self._rescan.set()
        self._subscribed.set()

    def _maintain(self) -> None:
        delay = 1
        while self._rescan.wait():
            if self._stopping.is_set():
                return
            try:
                with self._inventory:
                    if self._rescan.is_set():
                        self._collect()
                        delay = 1
            except Exception:
                if not self._stopping.is_set():
                    logger.warning("could not refresh session inventory", exc_info=True)
                    self._stopping.wait(delay)
                    self._rescan.set()
                    delay = min(30, delay * 2)

    @contextmanager
    def _guard(self) -> Iterator[None]:
        # Serialize collection of a fresh point-in-time row and its publication
        # across managers. No body or metadata writer waits under a SQLite txn.
        with (
            self._publication,
            portalocker.Lock(
                self.store.base_dir / ".navigation.lock", mode="a", timeout=2, check_interval=0.01
            ),
        ):
            yield

    def _paths(self, paths: set[Path]) -> None:
        # Try transient writer contention once after the batch. Defer the
        # hint until *all* paths of a rename have been reconciled.
        self._refresh_paths(paths, retry=True)
        self._observed()

    def _refresh_paths(self, paths: set[Path], *, retry: bool) -> None:
        contended = set()
        for path in sorted(paths, key=lambda path: not path.exists()):
            if self._stopping.is_set():
                return
            try:
                with self._guard():
                    self._projection.refresh(self.store.base_dir / path.name)
                    self._retry_paths.discard(path)
            except (OSError, SessionPersistError, sqlite3.Error, portalocker.LockException) as exc:
                if retry and not isinstance(exc, SessionPersistError):
                    contended.add(path)
                    continue
                with self._publication:
                    if path not in self._retry_paths:
                        logger.warning("could not refresh changed journal", exc_info=True)
                    if len(self._retry_paths) < 100:
                        self._retry_paths.add(path)
                    else:
                        self._rescan.set()
        if contended and not self._stopping.wait(0.05):
            self._refresh_paths(contended, retry=False)

    def _changed(self, ids: tuple[str, ...]) -> None:
        for sid in ids:
            if self._stopping.is_set():
                return
            self.committed(sid)
        self._observed()

    def before_write(self, sid: str) -> None:
        """Persist the repair scope before a write can outrun its notification."""
        try:
            if not self._calibrated and not self.started and not self.index.path.is_file():
                return
            self.index.mark_pending(sid)
        except Exception:
            # Never make a user mutation depend on a disposable database.
            self._defer(sid)

    def _defer(self, sid: str) -> None:
        logger.warning("directory update deferred", exc_info=True)
        with self._publication:
            if len(self._retry) < 100:
                self._retry.add(sid)
            else:
                self._rescan.set()

    def committed(self, sid: str) -> None:
        try:
            if not self._calibrated and not self.started and not self.index.path.is_file():
                return
            with self._guard():
                changed = self._projection.by_id(sid)
                self._retry.discard(sid)
            if changed:
                self._publish(changed)
        except Exception:
            # The journal is durable. Reporting this as a failed append would
            # invite the caller to submit it a second time.
            self._defer(sid)

    def _collect(self, check: CancelCheck = None) -> None:
        self._check()
        self._rescan.clear()
        try:
            sources = self._projection.reconcile(check or self._check, self._publish, self._guard)
        except NavigationCorruptError:
            with self._guard():
                self.index.reset()
            sources = self._projection.reconcile(check or self._check, self._publish, self._guard)
            self._publish(self.index.watermark())
        if self._share and self._sources is None:
            self._sources = sources
        if self._last_mark is None:
            self._last_mark = self.index.watermark()
        else:
            self._observed()
        self._calibrated = True

    def reconcile(self) -> None:
        with self._inventory:
            self._collect()

    def recovery_sources(self, check: CancelCheck) -> Iterator[RecoverySource]:
        if self._share:
            self._subscribed.wait(1.5)
            with self._inventory:
                check_cancel(check)
                try:
                    if self._sources is None:
                        self._collect(check)
                except (sqlite3.Error, SessionPersistError, OSError, portalocker.LockException):
                    logger.warning("using independent transaction discovery", exc_info=True)
                self._share = False
                sources, self._sources = self._sources, None
            if sources is not None:
                yield from sources
                return
        yield from self.store.discover_sources(check)

    def _prepare(self, *, verified: bool = False) -> None:
        self._check()
        if not self._calibrated and self.started and not verified and self.index.ready():
            return
        if (
            not self._calibrated
            or (self._rescan.is_set() and (verified or not self.started))
            or not self.index.ready()
        ):
            if self.started and not self._calibrated:
                self._subscribed.wait(1.5)
            with self._inventory:
                if not self._calibrated or self._rescan.is_set() or not self.index.ready():
                    self._collect()
        with self._publication:
            retry = self._retry.copy()
            paths = self._retry_paths.copy()
        if paths:
            self._paths(paths)
            if verified and self._retry_paths:
                raise SessionPersistError("会话目录仍在核实")
        pending = self.index.pending()
        if retry or pending:
            for sid in retry.union(pending):
                with self._guard():
                    mark = self._projection.by_id(sid)
                    self._retry.discard(sid)
                if mark:
                    self._publish(mark)
            if verified and self.index.pending():
                raise SessionPersistError("会话目录仍在核实")

    def _read[T](self, read: Callable[[], T], *, verified: bool = False) -> T:
        try:
            try:
                self._prepare(verified=verified)
                return read()
            except NavigationCorruptError:
                with self._inventory:
                    with self._guard():
                        self.index.reset()
                    self._collect()
                self._publish(self.index.watermark())
                return read()
        except (sqlite3.Error, OSError, portalocker.LockException) as exc:
            raise SessionPersistError("会话目录暂不可用，请重试") from exc

    def ensure_current(self) -> None:
        self._read(lambda: None, verified=True)

    def watermark(self) -> str:
        return self._read(self.index.watermark)

    def page(
        self,
        *,
        scope: str = "active",
        q: str = "",
        limit: int = 50,
        cursor: str | None = None,
        around_id: str | None = None,
        ids: list[str] | None = None,
    ) -> DirectoryPage:
        return self._read(
            lambda: self.index.page(
                scope=scope, q=q, limit=limit, cursor=cursor, around_id=around_id, ids=ids
            )
        )

    def changes(self, after: str) -> DirectoryChanges:
        return self._read(lambda: self.index.changes(after))

    def oldest_inner_id(self) -> str | None:
        return self._read(self.index.oldest_inner_id, verified=True)

    def latest_non_scheduled_id(self) -> str | None:
        return self._read(self.index.latest_non_scheduled_id, verified=True)

    def exact_title(self, query: str) -> list[SessionSummary]:
        return self._read(lambda: self.index.exact_title(query), verified=True)

    def iter_visible(self) -> Iterator[list[SessionSummary]]:
        self.ensure_current()
        try:
            yield from self.index.iter_visible()
        except (OSError, sqlite3.Error) as exc:
            raise SessionPersistError("会话目录读取中断") from exc
