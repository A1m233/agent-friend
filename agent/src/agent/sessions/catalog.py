"""Read-only catalog for resolving user-visible session titles."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from .errors import SessionNotFoundError
from .metadata import SessionMetadataStore
from .reading import session_reader
from .store import SessionStore, SessionSummary, navigation_summaries

if TYPE_CHECKING:
    from .navigation.service import SessionDirectory

_LEADING_TITLE_RE = re.compile(r"^\s*(.+?)\s*[（(【\[]")


@dataclass(frozen=True)
class SessionDescriptor:
    session_id: str
    display_title: str
    archived: bool
    updated_at: datetime
    created_at: datetime | None = None

    @classmethod
    def from_directory(cls, row: SessionSummary) -> SessionDescriptor:
        return cls(
            row.session_id, row.title, row.archived_at is not None, row.updated_at, row.created_at
        )

    @property
    def aliases(self) -> tuple[str, ...]:
        full = normalize_session_title(self.display_title)
        match = _LEADING_TITLE_RE.match(self.display_title)
        leading = normalize_session_title(match.group(1)) if match else ""
        if leading and leading != full:
            return (full, leading)
        return (full,)


SessionResolutionStatus = Literal["matched", "ambiguous", "not_found"]


@dataclass(frozen=True)
class SessionResolution:
    status: SessionResolutionStatus
    matched: SessionDescriptor | None = None
    candidates: tuple[SessionDescriptor, ...] = ()


class SessionCatalog:
    """Combine raw summaries with management metadata without owning mutations."""

    def __init__(
        self,
        store: SessionStore,
        metadata_store: SessionMetadataStore | None = None,
    ) -> None:
        self._store = store
        self._metadata_store = metadata_store
        self.directory: SessionDirectory | None = None

    def contains(self, session_id: str, *, created_at: datetime | None = None) -> bool:
        reader = session_reader(self._store)
        if not reader.exists(session_id):
            return False
        try:
            identity = reader.identity(session_id)
        except SessionNotFoundError:
            return False
        return identity.origin_kind not in {"scheduled_task", "inner_world"} and (
            created_at is None or identity.created_at == created_at
        )

    def list_all(self) -> tuple[SessionDescriptor, ...]:
        return tuple(self._iter_visible())

    def _iter_visible(self) -> Iterator[SessionDescriptor]:
        if self.directory is not None:
            for batch in self.directory.iter_visible():
                yield from map(SessionDescriptor.from_directory, batch)
            return
        metadata = self._metadata_store.load_all() if self._metadata_store is not None else {}
        descriptors: list[SessionDescriptor] = []
        for summary in navigation_summaries(self._store):
            if summary.origin_kind in {"scheduled_task", "inner_world"}:
                continue
            item = metadata.get(summary.session_id)
            title = item.display_title if item is not None and item.display_title else summary.title
            descriptors.append(
                SessionDescriptor(
                    session_id=summary.session_id,
                    display_title=title,
                    archived=bool(item is not None and item.archived_at is not None),
                    updated_at=summary.updated_at,
                )
            )
        descriptors.sort(key=lambda item: (-item.updated_at.timestamp(), item.session_id))
        yield from descriptors

    def resolve(self, title_query: str) -> SessionResolution:
        needle = normalize_session_title(title_query)
        if not needle:
            return SessionResolution("not_found")
        if self.directory is not None:
            exact = self.directory.exact_title(title_query)
            if exact:
                return self._resolution([SessionDescriptor.from_directory(row) for row in exact])
        # Arbitrary substring and normalized alias lookup can require all titles.
        # Keep only the first five results of the best matching level so far.
        levels: tuple[Callable[[tuple[str, ...]], bool], ...] = (
            lambda aliases: aliases[0] == needle,
            lambda aliases: needle in aliases[1:],
            lambda aliases: any(alias.startswith(needle) for alias in aliases),
            lambda aliases: any(needle in alias for alias in aliases),
        )
        best = len(levels)
        matches: list[SessionDescriptor] = []
        for item in self._iter_visible():
            aliases = item.aliases
            for level, accepts in enumerate(levels):
                if level > best:
                    break
                if not accepts(aliases):
                    continue
                if level < best:
                    best = level
                    matches.clear()
                if len(matches) < 5:
                    matches.append(item)
                break
            if best == 0 and len(matches) == 5:
                break
        return self._resolution(matches)

    def _resolution(self, matches: list[SessionDescriptor]) -> SessionResolution:
        if len(matches) == 1:
            match = matches[0]
            if match.created_at is not None and not self.contains(
                match.session_id, created_at=match.created_at
            ):
                return SessionResolution("not_found")
            return SessionResolution("matched", matched=match)
        if matches:
            return SessionResolution("ambiguous", candidates=tuple(matches))
        return SessionResolution("not_found")


def normalize_session_title(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(normalized.split()).strip()
