"""Targeted hints for the session directory; the owner verifies each source."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from time import monotonic

from watchfiles import watch

from ..metadata import SessionMetadataStore

logger = logging.getLogger(__name__)


class DirectoryWatcher:
    """Watch only the root journals and the authoritative management store.

    Callbacks run on the watcher thread. In particular, invalidate should schedule
    a reconciliation, not wait for an entire startup scan to complete.
    """

    def __init__(
        self,
        root: Path,
        metadata: SessionMetadataStore | None,
        *,
        paths: Callable[[set[Path]], None],
        changed: Callable[[tuple[str, ...]], None],
        invalidate: Callable[[], None],
    ) -> None:
        self._root = root
        self._metadata = metadata
        self._paths = paths
        self._changed = changed
        self._invalidate = invalidate
        self._lifecycle = threading.Lock()
        self._stop = threading.Event()
        self._subscribed = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def healthy(self) -> bool:
        return self._subscribed.is_set() and not self._stop.is_set()

    def start(self) -> None:
        with self._lifecycle:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="agent-friend-session-directory", daemon=True
            )
            self._thread.start()

    def close(self) -> None:
        with self._lifecycle:
            self._stop.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
            if thread.is_alive():
                logger.warning("session directory watcher is still stopping")

    def _run(self) -> None:
        backoff = 0.25
        while not self._stop.is_set():
            started = monotonic()
            try:
                # A new profile may not have persisted a session yet. Never
                # create a directory or watch its (possibly busy) parent.
                if not self._root.is_dir():
                    self._stop.wait(1)
                    continue
                self._subscribe()
            except Exception:
                if not self._stop.is_set():
                    logger.warning("session directory watcher interrupted", exc_info=True)
            finally:
                self._subscribed.clear()
            if monotonic() - started > 5:
                backoff = 0.25
            self._stop.wait(backoff)
            backoff = min(30, 2 * backoff)

    def _subscribe(self) -> None:
        root = self._root.resolve(strict=True)
        identity = root.stat()
        metadata = self._metadata
        metadata_files = (
            {metadata.path.absolute(), metadata.database_path.absolute()} if metadata else set()
        )
        cursor = metadata.change_cursor() if metadata else ("", 0)
        # The generator registers the native watch on first iteration. Accept
        # timeouts to detect a directory replacement, never to rescan its files.
        with closing(
            watch(
                root,
                recursive=False,
                watch_filter=None,
                force_polling=False,
                ignore_permission_denied=False,
                debounce=150,
                step=50,
                rust_timeout=1_000,
                yield_on_timeout=True,
                stop_event=self._stop,
            )
        ) as source:
            for changes in source:
                if self._stop.is_set():
                    return
                if not os.path.samestat(identity, self._root.stat()):
                    return
                if not self._subscribed.is_set():
                    # Close the interval between discovery and the first
                    # subscription, including gaps after a failed native watch.
                    self._invalidate()
                    self._subscribed.set()
                journals: set[Path] = set()
                metadata_changed = False
                for _, raw_path in changes:
                    observed = Path(raw_path)
                    if observed.parent != root:
                        continue
                    path = self._root / observed.name
                    if os.path.normcase(path.suffix) == ".jsonl":
                        journals.add(path)
                    elif path.absolute() in metadata_files:
                        metadata_changed = True
                if journals and not self._stop.is_set():
                    self._paths(journals)
                if metadata_changed and metadata is not None and not self._stop.is_set():
                    cursor, ids = metadata.changes_since(cursor)
                    if self._stop.is_set():
                        return
                    if ids is None:
                        self._invalidate()
                    elif ids:
                        self._changed(ids)
