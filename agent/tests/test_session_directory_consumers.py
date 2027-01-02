"""The directory selects candidates. Source identity still gates history reads."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent.sessions.access.service import ConversationAccessError, ConversationAccessService
from agent.sessions.navigation.service import SessionDirectory

from agent import (
    Event,
    JsonlSessionStore,
    Session,
    SessionCatalog,
    SessionManager,
    SessionMetadataStore,
    SessionSearchService,
)

_WHEN = datetime(2026, 10, 1, tzinfo=UTC)


@pytest.fixture
def indexed(
    tmp_path: Path,
) -> Iterator[tuple[ConversationAccessService, SessionManager, SessionDirectory]]:
    store = JsonlSessionStore(tmp_path)
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    for number, (sid, title, origin) in enumerate(
        (
            ("private", "Private", "inner_world"),
            ("timer", "Timer", "scheduled_task"),
            ("old", "Old", None),
            ("latest", "Latest", None),
        )
    ):
        store.create(
            Session.new(
                title,
                "default",
                "test/model",
                session_id=sid,
                origin_kind=origin,
                created_at=_WHEN + timedelta(seconds=number),
            )
        )
    store.append_event(
        "latest",
        Event("user_message", "question", _WHEN + timedelta(minutes=1), {"content": "question"}),
    )
    manager = SessionManager(store, metadata_store=metadata)
    catalog = SessionCatalog(store, metadata)
    directory = manager.directory
    assert directory is not None
    catalog.directory = directory
    try:
        directory.ensure_current()
        manager.archive("old")
        manager.rename("old", "ＡＦ  中文")
        yield ConversationAccessService(store, catalog), manager, directory
    finally:
        manager.close()


def _other_titles(directory: SessionDirectory, amount: int) -> None:
    template = directory.page(limit=1).items[0]
    with directory.index.bulk():
        for i in range(amount):
            row = replace(
                template,
                session_id=f"other-{i:04d}",
                title=f"AF 中文（别名 {i}）",
                updated_at=_WHEN + timedelta(seconds=10),
            )
            directory.index.upsert(row, directory.store.base_dir / f"{row.session_id}.jsonl", None)


@pytest.mark.parametrize("amount", [10, 1000])
def test_single_history_page_ignores_unrelated_sessions(
    indexed: tuple[ConversationAccessService, SessionManager, SessionDirectory],
    monkeypatch: pytest.MonkeyPatch,
    amount: int,
) -> None:
    access, _, directory = indexed
    _other_titles(directory, amount)
    monkeypatch.setattr(access.catalog, "list_all", Mock(side_effect=AssertionError))
    monkeypatch.setattr(directory, "iter_visible", Mock(side_effect=AssertionError))
    page = Mock(wraps=directory.page)
    contains = Mock(wraps=access.catalog.contains)
    preview = Mock(wraps=access.page)
    monkeypatch.setattr(directory, "page", page)
    monkeypatch.setattr(access.catalog, "contains", contains)
    monkeypatch.setattr(access, "page", preview)
    result = access.list_conversations(limit=1)
    assert result["total"] == amount + 2
    assert result["next_cursor"]
    assert result["conversations"][0]["preview"] == "question"
    page.assert_called_once_with(scope="all", limit=1, cursor=None)
    assert contains.call_count == 1
    preview.assert_called_once_with("latest", limit=1)
    assert access.existing_inner_id() == "private"


def test_history_directory_cursor_pins_change_position_and_archive_scope(
    indexed: tuple[ConversationAccessService, SessionManager, SessionDirectory],
) -> None:
    access, manager, directory = indexed
    first = access.list_conversations(limit=1)
    token = first["next_cursor"]
    assert token and first["total"] == 2
    second = access.list_conversations(limit=1, cursor=token)
    assert second["next_cursor"] is None
    old = second["conversations"][0]
    assert (old["title"], old["archived"]) == ("ＡＦ  中文", True)
    manager.rename("old", "Renamed")
    with pytest.raises(ConversationAccessError) as changed:
        access.list_conversations(limit=1, cursor=token)
    assert changed.value.code == "directory_changed"
    directory.index.reset()
    with pytest.raises(ConversationAccessError) as rebuilt:
        access.list_conversations(limit=1, cursor=token)
    assert rebuilt.value.code == "directory_changed"
    with pytest.raises(ConversationAccessError) as tampered:
        access.list_conversations(limit=1, cursor="invalid" + token)
    assert tampered.value.code == "invalid_cursor"


def test_wake_listing_checks_only_changed_identities(
    indexed: tuple[ConversationAccessService, SessionManager, SessionDirectory],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    access, _, directory = indexed
    monkeypatch.setattr(access.catalog, "list_all", Mock(side_effect=AssertionError))
    monkeypatch.setattr(directory, "page", Mock(side_effect=AssertionError))
    access.wake_snapshot = lambda _: {
        "wake_id": "wake",
        "entries": [
            {"session_id": sid} for sid in ("missing", "private", "timer", "latest", "old")
        ],
    }
    result = access.list_conversations(scope="changed_since_wake")
    assert [row["session_id"] for row in result["conversations"]] == ["latest", "old"]


def test_normalized_exact_title_beats_aliases_even_across_batches(
    indexed: tuple[ConversationAccessService, SessionManager, SessionDirectory],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    access, manager, directory = indexed
    _other_titles(directory, 105)
    with monkeypatch.context() as patch:
        patch.setattr(directory, "iter_visible", Mock(side_effect=AssertionError))
        result = access.catalog.resolve(" af\n中文 ")
        assert result.matched and result.matched.session_id == "old" and result.matched.archived
        manager.rename("latest", "af 中文")
        duplicate = access.catalog.resolve("AF 中文")
        assert duplicate.status == "ambiguous"
        assert [row.session_id for row in duplicate.candidates] == ["latest", "old"]
    partial = access.catalog.resolve("别名")
    assert partial.status == "ambiguous"
    assert [row.session_id for row in partial.candidates] == [f"other-{i:04d}" for i in range(5)]


@pytest.mark.parametrize("sid", ["private", "timer", "latest"])
def test_search_and_preview_reject_stale_or_hidden_identity(
    indexed: tuple[ConversationAccessService, SessionManager, SessionDirectory], sid: str
) -> None:
    access, _, directory = indexed
    revisions = Mock()
    search = SessionSearchService(access.store, access.catalog, revisions)
    assert search.search("Latest").title_total == 1
    entry = directory.index.lookup(sid)
    assert entry
    candidate = replace(
        entry.summary,
        origin_kind=None,
        created_at=_WHEN - timedelta(days=1) if sid == "latest" else entry.summary.created_at,
        updated_at=_WHEN + timedelta(days=1),
    )
    directory.index.upsert(candidate, entry.path, None)
    with pytest.raises(ConversationAccessError) as stale:
        access.list_conversations(limit=1)
    assert stale.value.code == "directory_changed"
    assert access.catalog.resolve(candidate.title).status == "not_found"
    assert search.search(candidate.title).title_total == 0
    assert search.search("中文").title_results[0].archived
    revisions.current_revisions.assert_not_called()
