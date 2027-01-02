"""Reconcile journal identities and user-managed titles without authorizing writes."""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from itertools import batched
from pathlib import Path
from threading import Lock
from typing import BinaryIO

from ...file_fingerprint import file_fingerprint
from ..errors import SessionPersistError
from ..metadata import SessionMetadata, SessionMetadataStore
from ..query import CancelCheck, check_cancel
from ..recovery_scan import RecoverySource
from ..session import Session
from ..store import JsonlSessionStore, SessionSummary
from .index import DirectoryEntry, NavigationIndex


def _display(summary: SessionSummary, settings: SessionMetadata | None) -> SessionSummary:
    if settings is None:
        return summary
    return replace(
        summary,
        title=settings.display_title or summary.title,
        archived_at=settings.archived_at,
    )


class DirectoryProjection:
    def __init__(
        self,
        store: JsonlSessionStore,
        metadata: SessionMetadataStore | None,
        index: NavigationIndex,
    ) -> None:
        self.store = store
        self.metadata = metadata
        self.index = index

    def _read(self, path: Path, previous: DirectoryEntry | None) -> DirectoryEntry | None:
        """Pin one source through header and actual last chat time. Absence is explicit."""
        if path.parent != self.store.base_dir or path.is_symlink():
            raise SessionPersistError("会话目录来源无效")
        try:
            source = path.open("rb")
        except FileNotFoundError:
            return None
        with source:
            token = file_fingerprint(source)
            try:
                header, _ = self.store._decode_summary_head(source.readline().decode())
            except UnicodeDecodeError as exc:
                raise SessionPersistError("无法核实会话目录身份") from exc
            if header is None:
                raise SessionPersistError("无法核实会话目录身份")
            return self._entry(path, source, header, token, previous)

    def _entry(
        self,
        path: Path,
        source: BinaryIO,
        header: SessionSummary,
        token: list[int] | None,
        previous: DirectoryEntry | None,
        check: CancelCheck = None,
        *,
        inventory: bool = False,
    ) -> DirectoryEntry:
        if (
            previous is not None
            and token is not None
            and previous.fingerprint == token
            and previous.summary.session_id == header.session_id
            and previous.summary.created_at == header.created_at
        ):
            stamp = previous.summary.updated_at
        else:
            stamp = self.store._last_conversation_event_at(
                path,
                sid=header.session_id,
                fallback=header.created_at,
                navigation_source=source,
                require_verified=True,
                # Batched upsert already caches the verified timestamp. Do
                # not also create a temporary file and replace it for every
                # inactive session on first launch.
                cache_result=not inventory,
                cancel_check=check,
            )
        if token != file_fingerprint(source) or not os.path.samestat(
            os.fstat(source.fileno()), path.stat()
        ):
            raise SessionPersistError("会话目录来源已变化")
        return DirectoryEntry(replace(header, updated_at=stamp), path, token)

    def by_id(self, sid: str) -> str | None:
        previous = self.index.lookup(sid)
        path = self.store._existing_path(sid)
        if path is None:
            path = previous.path if previous else self.store._path(sid)
        return self.refresh(path, requested=sid)

    def refresh(self, path: Path, *, requested: str | None = None) -> str | None:
        """Resolve the path once, including replacements with a different session ID."""
        old = self.index.lookup_path(path)
        entry = self._read(path, old)
        if entry is None:
            if old is not None:
                sid = old.summary.session_id
                moved = self.store._existing_path(sid)
                if moved is not None and moved != path:
                    return self.refresh(moved, requested=sid)
                return self.index.remove(sid)
            return self.index.remove(requested) if requested is not None else None
        sid = entry.summary.session_id
        info = self.metadata.display_items(sid).get(sid) if self.metadata else None
        changed = None
        with self.index.bulk():
            if old and old.summary.session_id != sid:
                changed = self.index.remove(old.summary.session_id)
            elif requested and sid != requested:
                changed = self.index.remove(requested)
            return (
                self.index.upsert(_display(entry.summary, info), path, entry.fingerprint) or changed
            )

    def reconcile(
        self,
        check: CancelCheck,
        publish: Callable[[str], None],
        guard: Callable[[], AbstractContextManager[None]],
    ) -> list[RecoverySource]:
        """Share a single discovery pass with startup transaction reconciliation.

        The initial directory can be large. Keep only lightweight header data;
        acquire the publication guard and the SQLite writer in bounded batches.
        """
        prior = {entry.path: entry for entry in self.index.entries()}
        expected = {entry.summary.session_id: entry for entry in prior.values()}
        headers: dict[Path, DirectoryEntry] = {}
        collected = Lock()

        def observe(
            path: Path, session: Session, token: list[int] | None, handle: BinaryIO
        ) -> None:
            row, _ = self.store.summary_from_head(session.events[0])
            if row is not None and not path.is_symlink():
                captured = self._entry(
                    path, handle, row, token, prior.get(path), check, inventory=True
                )

                with collected:
                    headers[path] = captured

        sources = list(self.store.discover_sources(check, observe, cold_inventory=not prior))
        items = self.metadata.display_items() if self.metadata else {}
        present = {entry.summary.session_id for entry in headers.values()}
        # A failed header read is not evidence of deletion. Verify missing
        # paths individually and let concurrently moved rows win.
        for path, known in prior.items():
            check_cancel(check)
            if path in headers or known.summary.session_id in present:
                continue
            try:
                path.stat()
            except FileNotFoundError:
                with guard():
                    if self.index.lookup_path(path) == known:
                        mark = self.refresh(path)
                        expected.pop(known.summary.session_id, None)
                        if mark:
                            publish(mark)
        for batch in batched(headers.values(), 100):
            changes = []
            for entry in batch:
                check_cancel(check)
                row = _display(entry.summary, items.get(entry.summary.session_id))
                updated = replace(entry, summary=row)
                if prior.get(entry.path) != updated:
                    changes.append(updated)
            if not changes:
                continue
            mark = None
            with guard(), self.index.bulk():
                for updated in changes:
                    sid, path = updated.summary.session_id, updated.path
                    old, original = prior.get(path), expected.get(sid)
                    # Verify both coordinates. Advance our own expectations
                    # after moves, even for swaps across batch boundaries.
                    if self.index.lookup_path(path) != old or self.index.lookup(sid) != original:
                        continue
                    if old is not None and old.summary.session_id != sid:
                        mark = self.index.remove(old.summary.session_id) or mark
                        expected.pop(old.summary.session_id, None)
                    if original is not None and original.path != path:
                        prior.pop(original.path, None)
                    mark = self.index.upsert(updated.summary, path, updated.fingerprint) or mark
                    prior[path] = expected[sid] = updated
            if mark:
                publish(mark)
        check_cancel(check)
        self.index.set_ready()
        return sources
