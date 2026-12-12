"""Deletion reservations coordinate independent Bridge/CLI manager instances."""

from __future__ import annotations

import multiprocessing
from pathlib import Path

import pytest
from agent.sessions import JsonlSessionStore, Session, SessionManager, SessionMetadataStore
from agent.sessions.errors import SessionWriterConflictError


def _try_metadata_changes(directory: Path) -> None:
    manager = SessionManager(
        JsonlSessionStore(directory),
        metadata_store=SessionMetadataStore(directory / "metadata.json"),
    )
    with pytest.raises(SessionWriterConflictError):
        manager.rename("original", "changed")
    with pytest.raises(SessionWriterConflictError):
        manager.unarchive("original")
    manager.rename("chatting", "can rename during a turn")


def test_cross_process_archive_guard_spares_titles_of_other_active_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    manager = SessionManager(store, metadata_store=SessionMetadataStore(tmp_path / "metadata.json"))
    for sid in ("original", "chatting"):
        store.create(Session.new(session_id=sid, title=sid, persona="default", model="fixture"))
    manager.archive("original")
    delete = store.delete

    def delete_after_competitor(sid: str) -> None:
        child = multiprocessing.get_context("spawn").Process(
            target=_try_metadata_changes, args=(tmp_path,)
        )
        child.start()
        try:
            child.join(60)
            assert child.exitcode == 0
        finally:
            if child.is_alive():
                child.terminate()
                child.join(10)
            child.close()
        delete(sid)

    monkeypatch.setattr(store, "delete", delete_after_competitor)
    lease = store.acquire_writer_lease("chatting")
    try:
        assert manager.delete_archived() == ["original"]
        assert manager.summary("chatting").title == "can rename during a turn"
    finally:
        lease.release()


@pytest.mark.parametrize("fail_last", [False, True])
def test_global_attachment_sweep_runs_once_per_committed_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_last: bool
) -> None:
    store = JsonlSessionStore(tmp_path)
    manager = SessionManager(store, metadata_store=SessionMetadataStore(tmp_path / "metadata.json"))
    sessions = ("one", "two", "three")
    for sid in sessions:
        store.create(Session.new(session_id=sid, title=sid, persona="default", model="fixture"))
        manager.archive(sid)
    sweeps: list[int] = []
    deleted: list[str] = []
    delete = store.delete

    def remove(sid: str) -> None:
        if fail_last and len(deleted) == 2:
            raise OSError("last unlink failed")
        delete(sid)
        deleted.append(sid)

    def sweep(sid: str, operation_id: str) -> None:
        sweeps.append(sum(not store.exists(name) for name in sessions))

    monkeypatch.setattr(store, "delete", remove)
    if fail_last:
        with pytest.raises(OSError, match="last unlink failed"):
            manager.deletions.run("archived", "", cleanup={"attachments": sweep})
        assert sweeps == [2]
    else:
        manager.deletions.run("archived", "", cleanup={"attachments": sweep})
        assert sweeps == [3]
    manager.close()
