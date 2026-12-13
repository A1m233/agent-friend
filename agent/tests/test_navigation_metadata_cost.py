from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

import pytest
from agent.file_fingerprint import file_fingerprint
from agent.sessions import metadata as metadata_module
from agent.sessions import store as store_module
from agent.sessions.errors import SessionPersistError
from agent.sessions.store import SessionSummary

from agent import Event, JsonlSessionStore, Session, SessionManager, SessionMetadataStore

NOW = datetime(2025, 1, 2, tzinfo=UTC)


def journal(
    root: Path, sid: str, seconds: int, *, name: str | None = None, origin: str | None = None
) -> Path:
    session = Session.new(
        sid, "default", "test/model", session_id=sid, created_at=NOW, origin_kind=origin
    )
    session.events.append(
        Event(
            type="user_message",
            uuid=f"{sid}-u",
            ts=NOW + timedelta(seconds=seconds),
            payload={"content": "latest"},
        )
    )
    path = root / f"{name or sid}.jsonl"
    path.write_bytes(b"".join((event.to_jsonl() + "\n").encode() for event in session.events))
    return path


def test_navigation_filters_authoritative_headers_before_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    # The filename of a legacy/imported log need not be the authoritative ID.
    journal(tmp_path, "visible", 3, name="unrelated")
    journal(tmp_path, "other", 4)
    journal(tmp_path, "archived", 9)
    journal(tmp_path, "scheduled", 6, origin="scheduled_task")
    journal(tmp_path, "inner", 7, origin="inner_world")
    (tmp_path / "damaged.jsonl").write_bytes(b"not-a-header\n")
    metadata.set_display_title("visible", "My DISPLAY")
    metadata.set_archived_at("archived", NOW)
    actual = store._last_conversation_event_at
    activity: list[str] = []

    def capture(
        path: Path, *, sid: str, fallback: datetime, navigation_source: TextIO | None = None
    ) -> datetime:
        activity.append(sid)
        return actual(path, sid=sid, fallback=fallback, navigation_source=navigation_source)

    monkeypatch.setattr(store, "_last_conversation_event_at", capture)
    manager = SessionManager(store, metadata_store=metadata)
    try:
        assert [row.session_id for row in manager.list(navigation=True)] == ["other", "visible"]
        assert set(activity) == {"other", "visible"}
        activity.clear()
        (row,) = manager.list(navigation=True, query=" DiSpLaY ")
        assert (row.session_id, row.title, row.updated_at) == (
            "visible",
            "My DISPLAY",
            NOW + timedelta(seconds=3),
        )
        assert activity == ["visible"]
        activity.clear()
        assert [row.session_id for row in manager.list(navigation=True, archived=True)] == [
            "archived"
        ]
        assert activity == ["archived"]
        assert [
            row.session_id for row in manager.list(navigation=True, include_scheduled=True)
        ] == ["scheduled", "other", "visible"]
    finally:
        manager.close()


def test_healthy_navigation_skips_repeated_decodes_and_refreshes_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    path = journal(tmp_path, "target", 3)
    with path.open("rb") as source:
        if file_fingerprint(source) is None:
            pytest.skip("this volume does not provide a reusable change token")
    decoded = 0
    original = store._decode_summary_head

    def decode(line: str) -> tuple[SessionSummary | None, str | None]:
        nonlocal decoded
        decoded += 1
        return original(line)

    monkeypatch.setattr(store, "_decode_summary_head", decode)
    assert store.project_navigation(lambda row: row)[0].updated_at == NOW + timedelta(seconds=3)
    assert store.project_navigation(lambda row: row)[0].updated_at == NOW + timedelta(seconds=3)
    assert decoded == 1
    before = path.stat()
    original_bytes = path.read_bytes()
    replacement = original_bytes.replace(b"00:00:03", b"00:00:09")
    assert len(original_bytes) == len(replacement) and replacement != original_bytes
    with path.open("r+b") as writer:
        writer.write(replacement)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert JsonlSessionStore(tmp_path).project_navigation(lambda row: row)[
        0
    ].updated_at == NOW + timedelta(seconds=9)
    assert store.project_navigation(lambda row: row)[0].updated_at == NOW + timedelta(seconds=9)
    assert decoded == 2


def test_metadata_display_validates_source_and_never_decides_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "metadata.json"
    store = SessionMetadataStore(path)
    store.set_display_title("sid", "alpha")
    with path.open("rb") as source:
        if file_fingerprint(source) is None:
            pytest.skip("this volume does not provide a reusable change token")
    parses = 0
    raw = store._parse_mapping

    def observe(data: str | bytes) -> dict[str, Any]:
        nonlocal parses
        parses += 1
        return raw(data)

    monkeypatch.setattr(store, "_parse_mapping", observe)

    def title() -> str | None:
        row = store.navigation_metadata()("sid")
        return row.display_title if row else None

    assert title() == title() == "alpha" and parses == 1
    before = path.stat()
    body = path.read_bytes().replace(b"alpha", b"bravo")
    temporary = tmp_path / "replacement.json"
    temporary.write_bytes(body)
    os.utime(temporary, ns=(before.st_atime_ns, before.st_mtime_ns))
    temporary.replace(path)
    assert title() == "bravo" and parses == 2
    # A different owner can overwrite the same underlying file, size and mtime.
    with path.open("r+b") as writer:
        writer.write(body.replace(b"bravo", b"delta"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert title() == "delta" and parses == 3
    with monkeypatch.context() as scoped:
        scoped.setattr(metadata_module, "file_fingerprint", lambda _f: None)
        assert title() == title() == "delta" and parses == 5
    path.write_bytes(b"{bad")
    with pytest.raises(SessionPersistError):
        title()
    with pytest.raises(SessionPersistError):
        store.set_display_title("else", "must-not-write")
    assert path.read_bytes() == b"{bad"
    path.unlink()
    assert title() is None
    path.write_bytes(json.dumps({"sessions": {"sid": {"display_title": "new"}}}).encode())
    assert title() == "new"


def test_retargeted_session_directory_checks_the_opened_files(tmp_path: Path) -> None:
    targets = [tmp_path / name for name in ("first", "second")]
    for idx, target in enumerate(targets):
        target.mkdir()
        journal(target, "target", 2 + idx)
        SessionMetadataStore(target / "metadata.json").set_display_title("target", target.name)
    link = tmp_path / "active"

    def point_to(target: Path) -> None:
        if os.name == "nt":
            result = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], capture_output=True
            )
            if result.returncode:
                pytest.skip("junctions unavailable in the temporary directory")
        else:
            link.symlink_to(target, target_is_directory=True)

    def remove_link() -> None:
        if link.is_symlink():
            link.unlink()
        elif link.is_junction():
            link.rmdir()

    point_to(targets[0])
    manager = SessionManager(
        JsonlSessionStore(link), metadata_store=SessionMetadataStore(link / "metadata.json")
    )
    try:
        (row,) = manager.list(navigation=True)
        assert (row.title, row.updated_at) == ("first", NOW + timedelta(seconds=2))
        remove_link()
        point_to(targets[1])
        (row,) = manager.list(navigation=True)
        assert (row.title, row.updated_at) == ("second", NOW + timedelta(seconds=3))
    finally:
        manager.close()
        remove_link()


@pytest.mark.parametrize("unrelated", [10, 100])
def test_visible_output_bounds_tail_work_and_healthy_metadata_decodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unrelated: int
) -> None:
    metadata = SessionMetadataStore(tmp_path / "metadata.json")
    archive = {"archived_at": NOW.isoformat()}
    records = {f"other-{i}": archive for i in range(unrelated)}
    metadata.path.write_bytes(json.dumps({"sessions": records}).encode())
    journal(tmp_path, "visible", 3)
    for sid in records:
        journal(tmp_path, sid, 8)
    with metadata.path.open("rb") as source:
        if file_fingerprint(source) is None:
            pytest.skip("this volume does not provide a reusable change token")
    manager = SessionManager(JsonlSessionStore(tmp_path), metadata_store=metadata)
    with monkeypatch.context() as scoped:

        def forbidden(*args: object, **kwargs: object) -> Any:
            pytest.fail("warm display performed an unnecessary source decode or tail read")

        try:
            assert [row.session_id for row in manager.list(navigation=True)] == ["visible"]
            assert len(list((tmp_path / ".activity").glob("*.json"))) == 1
            scoped.setattr(JsonlSessionStore, "_decode_summary_head", forbidden)
            scoped.setattr(metadata, "_parse_mapping", forbidden)
            scoped.setattr(store_module, "latest_timestamp", forbidden)
            assert [row.session_id for row in manager.list(navigation=True)] == ["visible"]
        finally:
            manager.close()


def test_no_filesystem_token_never_accepts_weak_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    path = journal(tmp_path, "target", 3)
    old_time = NOW + timedelta(seconds=99)
    store._activity_times.publish("target", store._source_version(path), old_time)
    monkeypatch.setattr(store_module, "file_fingerprint", lambda stream: None)
    assert store.project_navigation(lambda row: row)[0].updated_at == NOW + timedelta(seconds=3)


def test_unfiltered_startup_enumeration_keeps_legacy_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    path = journal(tmp_path, "target", 3)
    stamp = NOW + timedelta(seconds=3)
    store._activity_times.publish("target", store._source_version(path), stamp)

    def forbidden(*args: object, **kwargs: object) -> Any:
        pytest.fail("an unfiltered maintenance enumeration upgraded a legacy activity receipt")

    monkeypatch.setattr(store_module, "latest_timestamp", forbidden)
    assert store.list_navigation()[0].updated_at == stamp
