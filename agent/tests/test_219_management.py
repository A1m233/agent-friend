"""Interrupt each authority handoff and bound work on the post-migration hot path."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent.sessions import Session, SessionMetadataStore, SessionPersistError, SessionRevisionStore
from agent.sessions import metadata as metadata_module
from agent.sessions.management import database


def _v1(path: Path, records: dict[str, object]) -> bytes:
    raw = json.dumps({"version": 1, "sessions": records}, ensure_ascii=False, indent=2).encode()
    path.write_bytes(raw)
    return raw


@pytest.mark.parametrize("stop", ["database", "backup", "marker", "after-marker"])
def test_retry_interrupted_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    path = tmp_path / "metadata.json"
    legacy = _v1(path, {"s": {"display_title": "保留"}, "b": {"display_title": "B"}})
    store = SessionMetadataStore(path)
    backup = path.with_name("metadata.json.v1.bak")
    replace = Path.replace

    def interrupt(source: Path, dest: Path) -> Path:
        if (
            (stop == "database" and dest == store.database_path)
            or (stop == "backup" and dest == backup)
            or (stop == "marker" and dest == path)
        ):
            raise OSError("write interrupted")
        result = replace(source, dest)
        if stop == "after-marker" and dest == path:
            raise OSError("lost publication acknowledgement")
        return result

    with monkeypatch.context() as patch, pytest.raises(SessionPersistError):
        patch.setattr(Path, "replace", interrupt)
        store.set_display_title("s", "must not commit")
    if stop != "after-marker":
        assert path.read_bytes() == legacy
    for _ in range(2):
        reader = SessionMetadataStore(path)
        # Deletion can be the first reader. It already holds the v1 writer lock.
        with reader.mutation_lock():
            assert reader.get_many(["s"])["s"].display_title == "保留"
        assert reader.get("b").display_title == "B"
        assert reader.change_cursor()[1] == 2
        assert json.loads(path.read_bytes())["sessions"] is None
        assert backup.read_bytes() == legacy


def test_rename_and_archive_never_update_approval_or_its_binding(tmp_path: Path) -> None:
    store = SessionMetadataStore(tmp_path / "metadata.json")
    assert store.compare_and_set_approval_mode("s", expected_version=0, mode="session_auto")[1]
    marker = store.path.read_bytes()
    store.set_display_title("s", "renamed")
    when = datetime(2026, 11, 1, tzinfo=UTC)
    store.set_archived_at("s", when)
    current = SessionMetadataStore(store.path).get("s")
    assert current.display_title == "renamed"
    assert current.archived_at == when
    assert current.approval_mode == "session_auto"
    assert current.approval_mode_version == 1
    assert store.path.read_bytes() == marker


def test_publication_rechecks_the_local_file_before_activating_a_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionMetadataStore(tmp_path / "metadata.json")
    session = Session.new("session", "default", "fake", session_id="s")
    journal = tmp_path / "s.jsonl"
    journal.write_text(session.events[0].to_jsonl() + "\n", encoding="utf-8")
    store.set_display_title("s", "title")
    identity = store.approval_identity("s")
    replace = database._replace

    def switch_journal(dest: Path, data: bytes) -> None:
        replace(dest, data)
        prior = journal.rename(tmp_path / "other.jsonl")
        journal.write_bytes(prior.read_bytes())

    monkeypatch.setattr(database, "_replace", switch_journal)
    state, changed = store.compare_and_set_approval_mode(
        "s", expected_identity=identity, expected_version=0, mode="session_auto"
    )
    assert not changed
    assert state.mode == "per_request"
    assert state.version == 1
    assert store.approval_identity("s") != identity
    assert SessionMetadataStore(store.path).get("s").approval_mode == "per_request"


def test_pending_import_rejects_changed_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "session-revisions.json"
    legacy = _v1(path, {"s": {"revision": 9, "deleted": True}})

    def fail(*args: object) -> None:
        raise OSError("full volume")

    with monkeypatch.context() as patch, pytest.raises(SessionPersistError):
        patch.setattr(database, "_replace", fail)
        SessionRevisionStore(path).next_revision("s")
    competing = _v1(path, {"s": {"revision": 10}})
    with pytest.raises(SessionPersistError):
        SessionRevisionStore(path).next_revision("s")
    assert path.read_bytes() == competing
    path.write_bytes(legacy)
    assert SessionRevisionStore(path).next_revision("s") == 10
    assert SessionRevisionStore(path).next_revision("s", deleted=True) == 11
    assert path.with_name("session-revisions.json.v1.bak").read_bytes() == legacy


@pytest.mark.parametrize("new_grant", [True, False])
@pytest.mark.parametrize("marker_written", [True, False])
def test_incomplete_approval_change_cannot_grant_or_revive_permission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_grant: bool,
    marker_written: bool,
) -> None:
    path = tmp_path / "metadata.json"
    store = SessionMetadataStore(path)
    store.set_display_title("s", "A")
    version = 0
    if not new_grant:
        state, changed = store.compare_and_set_approval_mode(
            "s", expected_version=0, mode="session_auto"
        )
        assert changed
        version = state.version
    cursor = store.change_cursor()
    replace = database._replace

    def interrupt(dest: Path, data: bytes) -> None:
        assert dest == path
        if marker_written:
            replace(dest, data)
        raise OSError("interrupted during publication")

    with monkeypatch.context() as patch, pytest.raises(SessionPersistError):
        patch.setattr(database, "_replace", interrupt)
        store.compare_and_set_approval_mode(
            "s", expected_version=version, mode="auto_review" if new_grant else "per_request"
        )
    for _ in range(2):
        reader = SessionMetadataStore(path)
        current = reader.get("s")
        assert current.display_title == "A"
        assert current.approval_mode == "per_request"
        assert current.approval_mode_version == version + 1
        assert reader.changes_since(cursor)[1] == ("s",)
        _, changed = reader.compare_and_set_approval_mode(
            "s", expected_version=version, mode="session_auto"
        )
        assert not changed
    assert reader.compare_and_set_approval_mode(
        "s", expected_version=version + 1, mode="session_auto"
    )[1]


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("metadata", b'{"version":2,"sessions":{}}'),
        ("metadata", b'{"sessions":{"key":{},"key":{}}}'),
        ("metadata", b'{"sessions":{"s":{"archived_at":"yesterday"}}}'),
        ("metadata", b'{"sessions":{"s":{"approval_mode":"unknown"}}}'),
        ("metadata", b'{"sessions":{"s":{"display_title":[]}}}'),
        ("metadata", b'{"sessions":{"s":{"approval_mode_version":-1}}}'),
        ("revision", b'{"sessions":{"s":{"revision":true}}}'),
        ("revision", b'{"sessions":{"s":{"revision":1,"deleted":1}}}'),
        ("revision", b'{"sessions":{"s":{"revision":-1}}}'),
        ("revision", b'{"sessions":{"s":{"revision":9223372036854775808}}}'),
    ],
)
def test_invalid_import_never_publishes(tmp_path: Path, kind: str, payload: bytes) -> None:
    path = tmp_path / f"{kind}.json"
    path.write_bytes(payload)
    with pytest.raises(SessionPersistError):
        if kind == "metadata":
            SessionMetadataStore(path).set_display_title("another", "A")
        else:
            SessionRevisionStore(path).next_revision("another")
    assert not path.with_name(path.name + ".sqlite3").exists()
    assert not path.with_name(path.name + ".v1.bak").exists()
    assert path.read_bytes() == payload


def test_bounded_changes_include_import_delete_and_report_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metadata_module, "_CHANGE_LIMIT", 3)
    path = tmp_path / "metadata.json"
    reader = SessionMetadataStore(path)
    first = reader.change_cursor()
    assert first == ("", 0)
    _v1(path, {"a": {"display_title": "A"}, "b": {"display_title": "B"}})
    start, imported = reader.changes_since(first)
    assert imported == ("a", "b")
    writer = SessionMetadataStore(path)
    writer.set_display_title("a", "C")
    writer.set_display_title("a", "C")  # no change
    writer.set_archived_at("a", datetime(2026, 1, 1, tzinfo=UTC))
    writer.delete("b")
    latest, changed = reader.changes_since(start)
    assert changed == ("a", "b")
    assert latest[1] == start[1] + 3
    assert reader.changes_since(first) == (latest, None)
    assert reader.changes_since(("foreign", latest[1])) == (latest, None)
    assert reader.changes_since(latest) == (latest, ())
    assert set(reader.get_many(["a", "b"])) == {"a"}

    def fail(db: sqlite3.Connection, sid: str) -> None:
        raise sqlite3.OperationalError("injected change tracking failure")

    monkeypatch.setattr(metadata_module, "_track", fail)
    with pytest.raises(SessionPersistError):
        writer.set_display_title("a", "lost")
    assert reader.get("a").display_title == "C"
    assert reader.change_cursor() == latest


@pytest.mark.parametrize(
    ("field", "invalid"), [("revision", -1), ("revision", "bad"), ("deleted", 2)]
)
def test_corrupt_revision_cannot_silently_restart_at_zero(
    tmp_path: Path, field: str, invalid: int | str
) -> None:
    store = SessionRevisionStore(tmp_path / "session-revisions.json")
    assert store.next_revision("s") == 1
    with closing(sqlite3.connect(store.database_path)) as db, db:
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute(f"UPDATE revisions SET {field}=? WHERE sid='s'", (invalid,))
    with pytest.raises(SessionPersistError):
        store.next_revision("s", deleted=True)
    with pytest.raises(SessionPersistError):
        store.current_revision("s")
    assert store.next_revision("other") == 1


@pytest.mark.parametrize("size", [10, 10000])
def test_hot_key_work_is_bounded_after_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    revisions = SessionRevisionStore(tmp_path / "session-revisions.json")
    _v1(metadata.path, {str(i): {"display_title": f"T{i}"} for i in range(size)})
    _v1(revisions.path, {str(i): {"revision": i} for i in range(size)})
    cursor = metadata.change_cursor()
    assert revisions.current_revision("2") == 2
    marker = metadata.path.read_bytes(), revisions.path.read_bytes()
    assert all(len(raw) < 256 for raw in marker)
    connect = database.ManagementDatabase._open
    instructions = 0

    def count() -> int:
        nonlocal instructions
        instructions += 1
        return 0

    def measured_open(owner: database.ManagementDatabase) -> sqlite3.Connection:
        connection = connect(owner)
        connection.set_progress_handler(count, 1)
        return connection

    monkeypatch.setattr(database.ManagementDatabase, "_open", measured_open)
    assert metadata.get("1").display_title == "T1"
    metadata.set_display_title("1", "edited")
    metadata.set_archived_at("2", datetime(2026, 1, 1, tzinfo=UTC))
    assert metadata.get_many(["1", "2"])["1"].display_title == "edited"
    assert metadata.changes_since(cursor)[1] == ("1", "2")
    assert revisions.next_revision("2") == 3
    assert revisions.current_revisions(["1", "2", "absent"]) == {"1": 1, "2": 3, "absent": 0}
    assert marker == (metadata.path.read_bytes(), revisions.path.read_bytes())
    assert metadata.compare_and_set_approval_mode("1", expected_version=0, mode="session_auto")[1]
    # SQLite bytecode steps count table scans even when the result contains one row.
    assert 0 < instructions < 4000
