from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as ThreadEvent
from typing import BinaryIO

import pytest
from agent.file_fingerprint import file_fingerprint
from agent.sessions import edit_journal
from agent.sessions.changes import SessionChangeBroker, SessionRevisionStore
from agent.sessions.query import CancelCheck
from agent.sessions.recovery import ToolTransactionReconciler
from agent.sessions.recovery_scan import RecoveryChecks
from agent.sessions.store import NotifyingSessionStore

from agent import Event, JsonlSessionStore, Session

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _session(sid: str = "old") -> Session:
    return Session.new("chat", "default", "m", session_id=sid, created_at=_NOW)


def _start(run: str, owner: str | None) -> Event:
    meta = {"owner_runtime_instance_id": owner} if owner else {}
    return Event("run_started", "start", _NOW, {"run_id": run}, meta)


def _terminal(run: str) -> Event:
    return Event("run_terminal", "end", _NOW, {"run_id": run}, {"run_id": run})


def _marker(root: Path, sid: str = "old") -> Path:
    return RecoveryChecks(root).path(sid)


@pytest.mark.parametrize("count", [10, 1000])
def test_reopened_recovery_reads_no_checked_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    session = _session()
    session.events.extend(
        Event("user_message", str(idx), _NOW, {"content": "x" * 512}) for idx in range(count)
    )
    path = tmp_path / "old.jsonl"
    path.write_bytes(b"".join(e.to_jsonl().encode() + b"\n" for e in session.events))
    with path.open("rb") as handle:
        reusable = file_fingerprint(handle) is not None
    bytes_read: list[int] = []
    original = JsonlSessionStore._read_snapshot_bytes

    def measure(reader: BinaryIO, length: int, check: CancelCheck) -> Iterator[bytes]:
        for chunk in original(reader, length, check):
            bytes_read.append(len(chunk))
            yield chunk

    def forbid_navigation(*args: object, **kwargs: object) -> None:
        pytest.fail("tool recovery should only inspect session identities")

    monkeypatch.setattr(JsonlSessionStore, "_read_snapshot_bytes", staticmethod(measure))
    monkeypatch.setattr(JsonlSessionStore, "_last_conversation_event_at", forbid_navigation)
    monkeypatch.setattr(JsonlSessionStore, "list", forbid_navigation)
    for first in (True, False):
        store = NotifyingSessionStore(
            JsonlSessionStore(tmp_path),
            SessionChangeBroker(SessionRevisionStore(tmp_path / "revision.json")),
        )
        bytes_read.clear()
        reports = ToolTransactionReconciler(
            store, runtime_instance_id="new"
        ).reconcile_known_sessions()
        assert len(reports) == 1 and not reports[0].failed
        if first:
            assert sum(bytes_read) == path.stat().st_size
        elif reusable:
            assert _marker(tmp_path).exists()
            assert not bytes_read
        else:
            # Filesystems without a reliable change token always inspect the bytes again.
            assert sum(bytes_read) == path.stat().st_size
    assert not list((tmp_path / ".business").glob("*.sqlite3"))


def test_same_size_rewrite_cannot_hide_an_unfinished_run_in_a_healthy_index(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path)
    session = _session()
    session.events.extend([_start("runA", "owner"), _terminal("runA")])
    store.create(session)
    first = ToolTransactionReconciler(store, runtime_instance_id="new")
    assert first.reconcile_known_sessions()[0].appended_run_terminals == 0

    path = tmp_path / "old.jsonl"
    original = path.stat()
    content = path.read_bytes()
    start = content.index(b"run_terminal")
    path.write_bytes(content[:start] + content[start:].replace(b"runA", b"runB"))
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    reopened = JsonlSessionStore(tmp_path)
    report = ToolTransactionReconciler(
        reopened, runtime_instance_id="new"
    ).reconcile_known_sessions()[0]
    assert not report.failed and report.appended_run_terminals == 1
    assert reopened.load("old").events[-1].payload["run_id"] == "runA"


@pytest.mark.parametrize("request_only", [True, False])
@pytest.mark.parametrize("owner", ["current", None])
def test_unfinished_run_is_checked_again_and_only_closed_for_known_lost_owner(
    tmp_path: Path, request_only: bool, owner: str | None
) -> None:
    session = _session()
    meta = {"run_id": "open"}
    if owner is not None:
        meta["owner_runtime_instance_id"] = owner
    if request_only:
        payload = {"tool_call_id": "tool-a", "tool_name": "t"}
        session.events.extend(
            [
                Event("tool_call_request", "request", _NOW, payload, meta),
                Event("tool_call_result", "result", _NOW, payload, meta),
            ]
        )
    else:
        session.events.append(_start("open", owner))
    store = JsonlSessionStore(tmp_path)
    store.create(session)
    first = ToolTransactionReconciler(
        store, runtime_instance_id="current"
    ).reconcile_known_sessions()
    assert not first[0].failed and not first[0].appended_run_terminals
    assert not _marker(tmp_path).exists()
    restarted = ToolTransactionReconciler(JsonlSessionStore(tmp_path), runtime_instance_id="next")
    report = restarted.reconcile_known_sessions()[0]
    assert not report.failed and report.appended_run_terminals == (1 if owner else 0)
    assert not _marker(tmp_path).exists()


def test_edit_intent_is_recovered_before_trusting_unchanged_journal(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path)
    store.create(_session())
    reconciler = ToolTransactionReconciler(store, runtime_instance_id="new")
    assert not reconciler.reconcile_known_sessions()[0].failed
    path = tmp_path / "old.jsonl"
    with path.open("rb") as handle:
        intent = edit_journal.publish(
            path,
            handle,
            session_id="old",
            operation="edit",
            size=path.stat().st_size,
            verified_digest=None,
            chunks=[
                Event("turn_rewrite", "edit", _NOW, {"inactive_event_uuids": []})
                .to_jsonl()
                .encode()
                + b"\n",
                _start("open", "gone").to_jsonl().encode() + b"\n",
            ],
        )
    result = reconciler.reconcile_known_sessions()[0]
    assert not result.failed and result.appended_run_terminals == 1
    assert not intent.exists()


def test_unavailable_fingerprint_and_invalid_marker_never_override_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.sessions import recovery_scan

    store = JsonlSessionStore(tmp_path)
    store.create(_session())
    reconciler = ToolTransactionReconciler(store, runtime_instance_id="new")
    marker = _marker(tmp_path)
    marker.parent.mkdir(exist_ok=True)
    marker.write_bytes(b"{}")
    with monkeypatch.context() as scoped:
        scoped.setattr(recovery_scan, "file_fingerprint", lambda _: None)
        assert not reconciler.reconcile_known_sessions()[0].failed
        assert marker.read_bytes() == b"{}"
    assert not reconciler.reconcile_known_sessions()[0].failed
    path = tmp_path / "old.jsonl"
    with path.open("ab") as handle:
        handle.write(b"bad record\n")
    assert reconciler.reconcile_known_sessions()[0].failed
    assert reconciler.reconcile_known_sessions()[0].failed
    store.delete("old")
    assert not marker.exists()


def test_stop_during_recovery_does_not_certify_or_mutate_partially_read_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _session()
    session.events.extend(
        [
            Event("user_message", "large", _NOW, {"content": "x" * (2 * 1024 * 1024)}),
            _start("open", "gone"),
        ]
    )
    store = JsonlSessionStore(tmp_path)
    store.create(session)
    stopping = ThreadEvent()
    original = store._read_snapshot_bytes
    observed = []

    def stop_after_chunk(reader: BinaryIO, length: int, check: CancelCheck) -> Iterator[bytes]:
        for chunk in original(reader, length, check):
            observed.append(len(chunk))
            stopping.set()
            yield chunk

    reconciler = ToolTransactionReconciler(store, runtime_instance_id="new")
    with monkeypatch.context() as scoped:
        scoped.setattr(store, "_read_snapshot_bytes", stop_after_chunk)
        assert reconciler.reconcile_known_sessions(stopping=stopping) == ()
    assert len(observed) == 1 and not _marker(tmp_path).exists()
    assert store.load("old").events[-1].type == "run_started"
    assert reconciler.reconcile_known_sessions()[0].appended_run_terminals == 1
