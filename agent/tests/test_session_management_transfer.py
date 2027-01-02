from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from agent.sessions import Session
from agent.sessions.changes import SessionRevisionStore
from agent.sessions.errors import SessionPersistError
from agent.sessions.management.validation import (
    archived_for_transfer,
    validate_session_management,
)
from agent.sessions.metadata import SessionMetadataStore


def files(root: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in root.iterdir()}


def test_legacy_transfer_validates_without_publishing_a_new_generation(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    validate_session_management(root)
    assert not root.exists()
    root.mkdir()
    (root / "metadata.json").write_bytes(
        b'{"sessions":{"a":{"archived_at":"2023-02-01T10:00:00Z"},"b":{}}}'
    )
    (root / "session-revisions.json").write_bytes(
        b'{"version":1,"sessions":{"a":{"revision":123,"deleted":true}}}'
    )
    before = files(root)
    validate_session_management(root)
    assert archived_for_transfer(root, {"a", "b", "c"}) == {"a"}
    assert archived_for_transfer(root, {"b"}) == set()
    assert files(root) == before
    assert SessionRevisionStore(root / "session-revisions.json").next_revision("a") == 124


def test_transferred_pair_keeps_revocation_without_cold_backup(tmp_path: Path) -> None:
    source = SessionMetadataStore(tmp_path / "metadata.json")
    session = Session.new("old", "default", "fake", session_id="a")
    (tmp_path / "a.jsonl").write_text(session.events[0].to_jsonl() + "\n", encoding="utf-8")
    source.path.write_bytes(
        b'{"sessions":{"a":{"approval_mode":"session_auto","approval_mode_version":1}}}'
    )
    validate_session_management(tmp_path)
    assert not source.database_path.exists()
    assert source.get("a").approval_mode == "session_auto"
    previous = source.database_path.read_bytes()
    source.compare_and_set_approval_mode("a", expected_version=1, mode="per_request")
    (tmp_path / "metadata.json.v1.bak").unlink()
    revision = SessionRevisionStore(tmp_path / "session-revisions.json")
    revision.next_revision("a", deleted=True)
    before = files(tmp_path)
    validate_session_management(tmp_path)
    assert files(tmp_path) == before
    assert SessionMetadataStore(source.path).get("a").approval_mode == "per_request"
    assert SessionRevisionStore(revision.path).current_revision("a") == 1
    # A valid database predating revocation must not pass with today's marker.
    source.database_path.write_bytes(previous)
    with pytest.raises(SessionPersistError):
        validate_session_management(tmp_path)


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("metadata.json", b'{"sessions":{"one":{"approval_mode":"unknown"}}}'),
        ("session-revisions.json", b'{"sessions":{"one":{"revision":false}}}'),
        (
            "metadata.json.v1.bak",
            b'{"sessions":{"one":{"approval_mode":"session_auto","approval_mode_version":2}}}',
        ),
        ("metadata.json", b'{"version":2,"sessions":null}'),
        ("metadata.json.sqlite3-journal", b"possibly uncommitted"),
        ("session-revisions.json.sqlite3", b"corrupt"),
    ],
)
def test_invalid_source_does_not_create_or_repair_files(
    tmp_path: Path, name: str, payload: bytes
) -> None:
    (tmp_path / name).write_bytes(payload)
    with pytest.raises(SessionPersistError):
        validate_session_management(tmp_path)
    assert files(tmp_path) == {name: payload}


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE management_source SET published=0",
        "UPDATE management_source SET previous=authority",
        "UPDATE management_source SET kind='revision'",
        "UPDATE metadata SET archived='invalid_date'",
        "DROP TABLE metadata_changes",
    ],
)
def test_incomplete_or_incompatible_database_blocks_import(tmp_path: Path, damage: str) -> None:
    store = SessionMetadataStore(tmp_path / "metadata.json")
    store.set_display_title("one", "first")
    with closing(sqlite3.connect(store.database_path)) as db, db:
        db.execute(damage)
    (tmp_path / "metadata.json.v1.bak").write_text(
        json.dumps({"sessions": {"one": {"approval_mode": "session_auto"}}}), encoding="utf-8"
    )
    before = files(tmp_path)
    with pytest.raises(SessionPersistError):
        validate_session_management(tmp_path)
    assert files(tmp_path) == before
