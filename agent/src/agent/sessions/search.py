"""Deterministic full-text search over user-visible session history."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from threading import RLock
from typing import Literal, Protocol

from .catalog import SessionCatalog, SessionDescriptor
from .errors import SessionNotFoundError
from .events import Event
from .query import SourceVersion
from .reading import session_reader
from .residency import retained_bytes
from .store import SessionStore

SearchRole = Literal["user", "assistant"]
SearchMatchedField = Literal["content", "attachment_name"]

_EXCERPT_CONTEXT_CHARS = 64


class SessionRevisionSnapshot(Protocol):
    def current_revisions(self, session_ids: Iterable[str]) -> dict[str, int]: ...


@dataclass(frozen=True)
class SearchTextSegment:
    text: str
    matched: bool


@dataclass(frozen=True)
class SessionTitleSearchResult:
    result_id: str
    kind: Literal["title"]
    session_id: str
    session_title: str
    archived: bool
    updated_at: datetime
    segments: tuple[SearchTextSegment, ...]


@dataclass(frozen=True)
class SessionMessageSearchResult:
    result_id: str
    kind: Literal["message"]
    session_id: str
    session_title: str
    archived: bool
    role: SearchRole
    occurred_at: datetime
    anchor_event_uuid: str
    matched_field: SearchMatchedField
    segments: tuple[SearchTextSegment, ...]


@dataclass(frozen=True)
class SessionSearchResponse:
    query: str
    title_total: int
    message_total: int
    title_results: tuple[SessionTitleSearchResult, ...]
    message_results: tuple[SessionMessageSearchResult, ...]


@dataclass(frozen=True)
class _SearchTextBlock:
    event_uuid: str
    text: str


@dataclass(frozen=True)
class _SearchMessage:
    message_key: str
    role: SearchRole
    occurred_at: datetime
    content_blocks: tuple[_SearchTextBlock, ...]
    attachment_names: tuple[str, ...] = ()


@dataclass
class _MessageBuilder:
    message_key: str
    role: SearchRole
    occurred_at: datetime
    content_blocks: list[_SearchTextBlock] = field(default_factory=list)
    attachment_names: tuple[str, ...] = ()

    def freeze(self) -> _SearchMessage:
        return _SearchMessage(
            message_key=self.message_key,
            role=self.role,
            occurred_at=self.occurred_at,
            content_blocks=tuple(self.content_blocks),
            attachment_names=self.attachment_names,
        )


@dataclass(frozen=True)
class _CachedSearchDocument:
    messages: tuple[_SearchMessage, ...]
    created_at: datetime | None = None
    source_version: SourceVersion | None = None
    estimated_bytes: int = 0


class SessionSearchService:
    """Build and reuse a source-version-aware, process-local session search index."""

    def __init__(
        self,
        store: SessionStore,
        catalog: SessionCatalog,
        revisions: SessionRevisionSnapshot | None = None,
        *,
        max_cache_bytes: int = 64 * 1024**2,
    ) -> None:
        self._store = store
        self._catalog = catalog
        # Keep the constructor compatible. Only the actual source version can
        # validate a projection, including after an external journal rewrite.
        self._cache: dict[str, _CachedSearchDocument] = {}
        self._lock = RLock()
        self._max_cache_bytes = max_cache_bytes

    def search(
        self,
        query: str,
        *,
        message_limit: int = 50,
        title_limit: int = 10,
    ) -> SessionSearchResponse:
        normalized_query = query.strip()
        if not normalized_query:
            raise ValueError("q 不能为空")
        if len(normalized_query) > 200:
            raise ValueError("q 不能超过 200 个字符")
        if not 1 <= message_limit <= 50:
            raise ValueError("message_limit 必须在 1 到 50 之间")
        if not 1 <= title_limit <= 10:
            raise ValueError("title_limit 必须在 1 到 10 之间")

        pattern = re.compile(re.escape(normalized_query), re.IGNORECASE)
        title_results: list[SessionTitleSearchResult] = []
        message_results: list[SessionMessageSearchResult] = []
        title_total = message_total = 0
        # Consume one document at a time. Evicting the cache is ineffective if a
        # per-request documents dict still retains every searched conversation.
        for descriptor, document in self._refresh_documents():
            titles = self._match_titles((descriptor,), pattern)
            matches = self._match_messages(
                (descriptor,), {descriptor.session_id: document}, pattern
            )
            title_total += len(titles)
            message_total += len(matches)
            title_results.extend(titles)
            title_results.sort(key=lambda item: (-item.updated_at.timestamp(), item.session_id))
            del title_results[title_limit:]
            message_results.extend(matches[:message_limit])
            message_results.sort(
                key=lambda item: (
                    -item.occurred_at.timestamp(),
                    item.session_id,
                    item.anchor_event_uuid,
                )
            )
            del message_results[message_limit:]

        return SessionSearchResponse(
            query=normalized_query,
            title_total=title_total,
            message_total=message_total,
            title_results=tuple(title_results[:title_limit]),
            message_results=tuple(message_results[:message_limit]),
        )

    def conversation_text(self, session_id: str) -> list[dict[str, str]]:
        """Read only this history and keep each visible block's navigation anchor."""
        with session_reader(self._store).snapshot(session_id) as read:
            return [
                {"anchor": block.event_uuid, "text": block.text, "role": message.role}
                for message in _project_search_messages(read.search_events())
                for block in message.content_blocks
                if block.text
            ]

    def _refresh_documents(
        self,
    ) -> Iterator[tuple[SessionDescriptor, _CachedSearchDocument]]:
        # Cross-conversation full-text search needs a single stable directory
        # snapshot. Release the directory transaction before opening any journal.
        descriptors = self._catalog.list_all()
        with self._lock:
            stale = set(self._cache)

        for descriptor in descriptors:
            stale.discard(descriptor.session_id)
            with self._lock:
                cached = self._cache.get(descriptor.session_id)
            previous_cached = cached
            try:
                version = session_reader(self._store).version(descriptor.session_id)
            except SessionNotFoundError:
                continue
            if (
                cached is None
                or cached.source_version != version
                or cached.created_at != descriptor.created_at
            ):
                if descriptor.created_at is not None and not self._catalog.contains(
                    descriptor.session_id, created_at=descriptor.created_at
                ):
                    self.discard(descriptor.session_id)
                    continue
                try:
                    with session_reader(self._store).snapshot(descriptor.session_id) as read:
                        if descriptor.created_at is not None and version != read.source_version:
                            # The source changed between the identity check and
                            # opening the snapshot. Do not attribute it to the old row.
                            continue
                        messages = _project_search_messages(read.search_events())
                        version = read.source_version
                except SessionNotFoundError:
                    with self._lock:
                        self._cache.pop(descriptor.session_id, None)
                    continue
                cached = _CachedSearchDocument(
                    messages=messages,
                    created_at=descriptor.created_at,
                    source_version=version,
                    estimated_bytes=retained_bytes(messages) + 512,
                )
                with self._lock:
                    if self._cache.get(descriptor.session_id) is previous_cached:
                        self._cache[descriptor.session_id] = cached
                    # Text projections are derived and cheaply evicted; the store
                    # remains the sole owner of source freshness and file reads.
                    self.trim(self._max_cache_bytes)
            yield descriptor, cached
        with self._lock:
            for cached_id in stale:
                self._cache.pop(cached_id, None)

    def discard(self, session_id: str) -> None:
        with self._lock:
            self._cache.pop(session_id, None)

    def trim(self, budget: int) -> int:
        with self._lock:
            total = sum(item.estimated_bytes for item in self._cache.values())
            while self._cache and (len(self._cache) > 64 or total > budget):
                total -= self._cache.pop(next(iter(self._cache))).estimated_bytes
            return total

    @staticmethod
    def _match_titles(
        descriptors: tuple[SessionDescriptor, ...], pattern: re.Pattern[str]
    ) -> list[SessionTitleSearchResult]:
        results = [
            SessionTitleSearchResult(
                result_id=f"title:{descriptor.session_id}",
                kind="title",
                session_id=descriptor.session_id,
                session_title=descriptor.display_title,
                archived=descriptor.archived,
                updated_at=descriptor.updated_at,
                segments=_segments(descriptor.display_title, pattern),
            )
            for descriptor in descriptors
            if pattern.search(descriptor.display_title)
        ]
        results.sort(key=lambda item: (-item.updated_at.timestamp(), item.session_id))
        return results

    @staticmethod
    def _match_messages(
        descriptors: tuple[SessionDescriptor, ...],
        documents: dict[str, _CachedSearchDocument],
        pattern: re.Pattern[str],
    ) -> list[SessionMessageSearchResult]:
        results: list[SessionMessageSearchResult] = []
        for descriptor in descriptors:
            document = documents[descriptor.session_id]
            for message in document.messages:
                match = _first_message_match(message, pattern)
                if match is None:
                    continue
                field_name, anchor, text = match
                results.append(
                    SessionMessageSearchResult(
                        result_id=(f"message:{descriptor.session_id}:{message.message_key}"),
                        kind="message",
                        session_id=descriptor.session_id,
                        session_title=descriptor.display_title,
                        archived=descriptor.archived,
                        role=message.role,
                        occurred_at=message.occurred_at,
                        anchor_event_uuid=anchor,
                        matched_field=field_name,
                        segments=_excerpt_segments(text, pattern),
                    )
                )
        results.sort(
            key=lambda item: (
                -item.occurred_at.timestamp(),
                item.session_id,
                item.anchor_event_uuid,
            )
        )
        return results


def _project_search_messages(events: Iterable[Event]) -> tuple[_SearchMessage, ...]:
    messages: list[_SearchMessage] = []
    hidden_run_ids: set[str] = set()
    current_assistant: _MessageBuilder | None = None
    pending_skip_assistant = False
    pending_reminder_card = False

    def finish_assistant() -> None:
        nonlocal current_assistant
        if current_assistant is not None and current_assistant.content_blocks:
            messages.append(current_assistant.freeze())
        current_assistant = None

    def ensure_assistant(event: Event) -> _MessageBuilder:
        nonlocal current_assistant
        if current_assistant is None:
            current_assistant = _MessageBuilder(
                message_key=event.uuid,
                role="assistant",
                occurred_at=event.ts,
            )
        return current_assistant

    for event in events:
        payload = event.payload
        run_id = _string(event.meta.get("run_id"))
        if event.type != "system_trigger" and run_id and run_id in hidden_run_ids:
            continue

        if event.type == "system_trigger":
            visibility = _string(payload.get("output_visibility"))
            presentation = _string(payload.get("presentation"))
            source_kind = _string(payload.get("source_kind"))
            has_reminder_card = source_kind == "todo_reminder" and pending_reminder_card
            pending_reminder_card = False
            if presentation == "none" and run_id:
                hidden_run_ids.add(run_id)
                finish_assistant()
                continue
            if visibility == "user" and (
                presentation != "conversation"
                or (source_kind == "todo_reminder" and not has_reminder_card)
            ):
                pending_skip_assistant = True
                if run_id:
                    hidden_run_ids.add(run_id)
                    pending_skip_assistant = False
                    finish_assistant()
            continue

        if event.type == "todo_reminder":
            if _string(payload.get("presentation")) == "none":
                pending_reminder_card = False
                continue
            finish_assistant()
            ensure_assistant(event)
            pending_reminder_card = True
            continue

        if event.type in {"user_message", "user_input_received"}:
            finish_assistant()
            messages.append(
                _SearchMessage(
                    message_key=event.uuid,
                    role="user",
                    occurred_at=event.ts,
                    content_blocks=(
                        _SearchTextBlock(
                            event_uuid=event.uuid, text=_string(payload.get("content"))
                        ),
                    ),
                    attachment_names=_attachment_names(payload.get("attachments")),
                )
            )
            pending_skip_assistant = False
            pending_reminder_card = False
            continue

        if event.type == "assistant_message":
            if pending_skip_assistant:
                pending_skip_assistant = False
                finish_assistant()
                continue
            content = _string(payload.get("content"))
            if content:
                ensure_assistant(event).content_blocks.append(
                    _SearchTextBlock(event_uuid=event.uuid, text=content)
                )
            continue

        if event.type == "run_error":
            if pending_skip_assistant:
                pending_skip_assistant = False
                finish_assistant()
                continue
            ensure_assistant(event)
            finish_assistant()
            continue

        if event.type == "tool_call_request":
            ensure_assistant(event)

    finish_assistant()
    return tuple(messages)


def _first_message_match(
    message: _SearchMessage, pattern: re.Pattern[str]
) -> tuple[SearchMatchedField, str, str] | None:
    for block in message.content_blocks:
        if pattern.search(block.text):
            return "content", block.event_uuid, block.text
    for attachment_name in message.attachment_names:
        if pattern.search(attachment_name):
            return "attachment_name", message.message_key, attachment_name
    return None


def _segments(text: str, pattern: re.Pattern[str]) -> tuple[SearchTextSegment, ...]:
    matches = tuple(pattern.finditer(text))
    if not matches:
        return (SearchTextSegment(text=text, matched=False),)
    segments: list[SearchTextSegment] = []
    cursor = 0
    for match in matches:
        if match.start() > cursor:
            segments.append(SearchTextSegment(text=text[cursor : match.start()], matched=False))
        segments.append(SearchTextSegment(text=match.group(0), matched=True))
        cursor = match.end()
    if cursor < len(text):
        segments.append(SearchTextSegment(text=text[cursor:], matched=False))
    return tuple(segments)


def _excerpt_segments(text: str, pattern: re.Pattern[str]) -> tuple[SearchTextSegment, ...]:
    first = pattern.search(text)
    if first is None:
        return (SearchTextSegment(text=text, matched=False),)
    start = max(0, first.start() - _EXCERPT_CONTEXT_CHARS)
    end = min(len(text), first.end() + _EXCERPT_CONTEXT_CHARS)
    excerpt = text[start:end]
    segments = list(_segments(excerpt, pattern))
    if start > 0:
        segments.insert(0, SearchTextSegment(text="…", matched=False))
    if end < len(text):
        segments.append(SearchTextSegment(text="…", matched=False))
    return tuple(segments)


def _attachment_names(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    names: list[str] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        asset_id = _string(item.get("asset_id"))
        display_name = _string(item.get("display_name"))
        media_type = _string(item.get("media_type"))
        kind = item.get("kind")
        if asset_id and display_name and media_type and (kind == "image" or kind == "document"):
            names.append(display_name)
    return tuple(names)


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""
