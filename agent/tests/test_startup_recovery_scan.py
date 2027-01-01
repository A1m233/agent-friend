from __future__ import annotations

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as ThreadEvent
from typing import BinaryIO, Literal

import pytest
from agent.file_fingerprint import file_fingerprint
from agent.sessions import edit_journal
from agent.sessions.changes import SessionChangeBroker, SessionRevisionStore
from agent.sessions.query import CancelCheck
from agent.sessions.recovery import ToolTransactionReconciler
from agent.sessions.recovery_scan import RecoveryChecks
from agent.sessions.store import NotifyingSessionStore

from agent import Event, JsonlSessionStore, Session, SessionManager

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _session(sid: str = "old") -> Session:
    return Session.new("chat", "default", "m", session_id=sid, created_at=_NOW)


def _start(run: str, owner: str | None) -> Event:
    meta = {"owner_runtime_instance_id": owner} if owner else {}
    return Event("run_started", "start", _NOW, {"run_id": run}, meta)


def _terminal(run: str) -> Event:
    return Event("run_terminal", "end", _NOW, {"run_id": run}, {"run_id": run})


@pytest.mark.parametrize("cancel", [False, True])
def test_direct_execution_read_defers_startup_until_verified_or_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    """A companionship wake does not go through the human submission guard."""
    path = tmp_path / "old.jsonl"
    rows = [*_session().events, _start("run", "earlier")]
    if not cancel:
        rows.append(_terminal("run"))
    path.write_bytes(b"".join((event.to_jsonl() + "\n").encode() for event in rows))
    _needs_reliable_token(path)
    store = JsonlSessionStore(tmp_path)
    rec = ToolTransactionReconciler(store, runtime_instance_id="new")
    manager = SessionManager(store, transaction_reconciler=rec)
    started, resume, waiting = ThreadEvent(), ThreadEvent(), ThreadEvent()
    read = store.load_execution
    verify = store.load_verified_business
    observed: list[str] = []

    def opening(sid: str, *, cancel_check: CancelCheck = None) -> Session:
        started.set()
        assert resume.wait(timeout=5)
        if cancel:
            raise InterruptedError
        return read(sid, cancel_check=cancel_check)

    def observe(sid: str, *, cancel_check: CancelCheck = None) -> Session:
        observed.append(sid)
        return verify(sid, cancel_check=cancel_check)

    def status(
        owner: ToolTransactionReconciler, sid: str, created_at: datetime
    ) -> Literal["idle", "binding", "resident"]:
        value = manager.startup_recovery_status(owner, sid, created_at)
        waiting.set()
        return value

    monkeypatch.setattr(store, "load_execution", opening)
    monkeypatch.setattr(store, "load_verified_business", observe)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            wake = pool.submit(manager.open_for_execution, "old")
            assert started.wait(timeout=5)
            recovery = pool.submit(rec.reconcile_known_sessions, binding_status=status)
            try:
                assert waiting.wait(timeout=5)
                assert manager.startup_recovery_status(rec, "old", _NOW) == "binding"
                assert not observed
            finally:
                resume.set()
            if cancel:
                with pytest.raises(InterruptedError):
                    wake.result(timeout=5)
            else:
                assert wake.result(timeout=5).session_id == "old"
            report = recovery.result(timeout=5)[0]
            assert not report.failed
            assert report.appended_run_terminals == int(cancel)
            assert observed == (["old"] if cancel else [])
    finally:
        resume.set()
        manager.close()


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


def _needs_reliable_token(path: Path) -> None:
    with path.open("rb") as handle:
        if file_fingerprint(handle) is None:
            pytest.skip("no reliable journal change sequence on this filesystem")


def _call(kind: Literal["tool_call_request", "tool_call_result"], key: str) -> Event:
    return Event(
        kind,
        f"{kind}-{key}",
        _NOW,
        {"event_tool_call_id": key, "tool_call_id": "provider", "tool_name": "local"},
        {"run_id": "run", "owner_runtime_instance_id": "old"},
    )


def test_terminal_and_standalone_delivery_advance_closed_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    store.create(_session())
    _needs_reliable_token(tmp_path / "old.jsonl")
    store.append_event("old", _start("run", "old"))
    store.append_event("old", _call("tool_call_request", "tool"))
    store.append_event("old", _call("tool_call_result", "tool"))
    store.append_event("old", _terminal("run"))

    def no_scan(*_: object, **__: object) -> None:
        pytest.fail("healthy, completed generation required another tool recovery read")

    monkeypatch.setattr(JsonlSessionStore, "load_verified_business", no_scan)
    for action in ("none", "delivery"):
        if action == "delivery":
            JsonlSessionStore(tmp_path).append_event(
                "old", Event("todo_reminder", "reminder", _NOW, {"title": "later"})
            )
        reopened = JsonlSessionStore(tmp_path)
        reports = ToolTransactionReconciler(
            reopened, runtime_instance_id="new"
        ).reconcile_known_sessions()
        assert len(reports) == 1 and not reports[0].failed


@pytest.mark.parametrize("reader", ["full", "receipts", "business", "execution"])
def test_completed_foreground_scan_can_also_certify_imported_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    path = tmp_path / "old.jsonl"
    events = [*_session().events, _start("run", "old"), _terminal("run")]
    path.write_bytes(b"".join((e.to_jsonl() + "\n").encode() for e in events))
    _needs_reliable_token(path)
    first = JsonlSessionStore(tmp_path)
    if reader == "execution":
        first.load_execution("old")
    elif reader == "full":
        first.load("old")
    else:
        first._history_version("old", None, inputs_only=reader == "receipts")
    assert _marker(tmp_path).is_file()
    store = JsonlSessionStore(tmp_path)

    def no_scan(*_: object, **__: object) -> None:
        pytest.fail("completed foreground read did not hand over the verified version")

    monkeypatch.setattr(store, "load_verified_business", no_scan)
    rec = ToolTransactionReconciler(store, runtime_instance_id="new")
    assert not rec.reconcile_known_sessions()[0].failed


def test_later_request_cannot_steal_a_legacy_result_under_previous_proof(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path)
    session = _session()
    session.events.extend(
        [
            _start("run", "old"),
            _call("tool_call_request", "tool"),
            Event(
                "tool_execution_checkpoint",
                "unknown",
                _NOW,
                {"event_tool_call_id": "tool", "recovery_mode": "queryable"},
                {"run_id": "run", "owner_runtime_instance_id": "old"},
            ),
            Event(
                "tool_call_result", "legacy", _NOW, {"tool_call_id": "provider"}, {"run_id": "run"}
            ),
            Event("run_terminal", "late-end", _NOW, {"run_id": "run"}, {"run_id": "run"}),
        ]
    )
    store.create(session)
    rec = ToolTransactionReconciler(store, runtime_instance_id="new")
    assert rec.reconcile_known_sessions()[0].unknown_tool_calls == 0
    # Direct transaction identifiers take priority over provider aliases.
    # The old result no longer proves that the first operation finished.
    JsonlSessionStore(tmp_path).append_events(
        "old",
        [
            _call("tool_call_request", "provider"),
            _call("tool_call_result", "provider"),
            _terminal("run"),
        ],
    )
    reopened = ToolTransactionReconciler(JsonlSessionStore(tmp_path), runtime_instance_id="new")
    assert reopened.reconcile_known_sessions()[0].unknown_tool_calls == 1


@pytest.mark.parametrize("read_again", [False, True])
def test_run_terminal_cannot_certify_a_pending_host_operation(
    tmp_path: Path, read_again: bool
) -> None:
    store = JsonlSessionStore(tmp_path)
    store.create(_session())
    store.append_events(
        "old",
        [
            _start("run", "old"),
            _call("tool_call_request", "tool"),
            _call("tool_call_result", "another-tool"),
            Event(
                "tool_execution_checkpoint",
                "unknown",
                _NOW,
                {"event_tool_call_id": "tool", "recovery_mode": "queryable"},
                {"run_id": "run", "owner_runtime_instance_id": "old"},
            ),
            _terminal("run"),
        ],
    )
    if read_again:
        store.load("old")
    before = (tmp_path / "old.jsonl").read_bytes()
    for _ in range(2):
        rec = ToolTransactionReconciler(JsonlSessionStore(tmp_path), runtime_instance_id="new")
        report = rec.reconcile_known_sessions()[0]
        assert report.unknown_tool_calls == 1
        assert not report.appended_run_terminals
        assert (tmp_path / "old.jsonl").read_bytes() == before


def test_edit_of_checked_history_cannot_extend_prior_proof(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path)
    store.create(_session())
    store.append_events("old", [_start("run", "old"), _terminal("run")])
    store.append_event(
        "old",
        Event("turn_rewrite", "edit", _NOW, {"inactive_event_uuids": ["end"]}),
    )
    store.append_event("old", Event("todo_reminder", "after", _NOW, {}))
    report = ToolTransactionReconciler(
        JsonlSessionStore(tmp_path), runtime_instance_id="new"
    ).reconcile_known_sessions()[0]
    assert report.appended_run_terminals == 1


def test_external_rewrite_before_append_cannot_advance_prior_proof(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path)
    store.create(_session())
    store.append_events("old", [_start("runA", "old"), _terminal("runA")])
    path = tmp_path / "old.jsonl"
    original = path.stat()
    body = path.read_bytes()
    last = body.index(b"run_terminal")
    path.write_bytes(body[:last] + body[last:].replace(b"runA", b"runB"))
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    store.append_event("old", Event("todo_reminder", "after", _NOW, {}))
    report = ToolTransactionReconciler(
        JsonlSessionStore(tmp_path), runtime_instance_id="new"
    ).reconcile_known_sessions()[0]
    assert report.appended_run_terminals == 1


def test_appended_obligations_match_durable_rows_when_borrowed_payload_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    store.create(_session())
    store.append_event("old", _start("runA", "old"))
    end = _terminal("runB")
    encode = Event.to_jsonl

    def mutate_after_encode(event: Event) -> str:
        data = encode(event)
        if event is end:
            end.payload["run_id"] = "runA"
        return data

    with monkeypatch.context() as scoped:
        scoped.setattr(Event, "to_jsonl", mutate_after_encode)
        store.append_event("old", end)
    rec = ToolTransactionReconciler(JsonlSessionStore(tmp_path), runtime_instance_id="next")
    assert rec.reconcile_known_sessions()[0].appended_run_terminals == 1


@pytest.mark.parametrize("binds", [False, True])
def test_slow_foreground_read_is_never_overtaken_by_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binds: bool
) -> None:
    from agent.sessions import recovery

    store = JsonlSessionStore(tmp_path)
    store.create(_session())
    store.append_event("old", _start("run", "old"))
    rec = ToolTransactionReconciler(store, runtime_instance_id="new")
    checks = 0
    elapsed = 0.0

    def advance() -> float:
        nonlocal elapsed
        elapsed += 60
        return elapsed

    def status(
        owner: ToolTransactionReconciler, sid: str, created_at: datetime
    ) -> Literal["idle", "binding", "resident"]:
        nonlocal checks
        assert owner is rec and sid == "old" and created_at == _NOW
        checks += 1
        if checks <= 3:
            return "binding"
        return "resident" if binds else "idle"

    monkeypatch.setattr(recovery, "monotonic", advance)
    report = rec.reconcile_known_sessions(binding_status=status)[0]
    assert checks >= 4
    assert not report.failed and report.appended_run_terminals == (0 if binds else 1)


@pytest.mark.parametrize("cancel", [False, True])
def test_preparation_read_hands_off_only_a_complete_closed_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    path = tmp_path / "old.jsonl"
    rows = [*_session().events, _start("run", "old")]
    if not cancel:
        rows.append(_terminal("run"))
    path.write_bytes(b"".join((event.to_jsonl() + "\n").encode() for event in rows))
    _needs_reliable_token(path)
    store = JsonlSessionStore(tmp_path)
    rec = ToolTransactionReconciler(store, runtime_instance_id="new")
    manager = SessionManager(store, transaction_reconciler=rec)
    reading, waiting, resume = ThreadEvent(), ThreadEvent(), ThreadEvent()
    verify = store.load_verified_business
    calls: list[str] = []

    def prepare(sid: str, cancel_check: CancelCheck) -> Session:
        reading.set()
        assert resume.wait(timeout=5)
        return store.load(sid, cancel_check=cancel_check)

    def check(
        owner: ToolTransactionReconciler, sid: str, created_at: datetime
    ) -> Literal["idle", "binding", "resident"]:
        state = manager.startup_recovery_status(owner, sid, created_at)
        if state == "binding":
            waiting.set()
        return state

    def observe(sid: str, *, cancel_check: CancelCheck) -> Session:
        calls.append(sid)
        return verify(sid, cancel_check=cancel_check)

    monkeypatch.setattr(manager, "_load_for_preparation", prepare)
    monkeypatch.setattr(store, "load_verified_business", observe)
    try:
        assert manager.prepare_execution("old") == "preparing"
        assert reading.wait(timeout=5)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                rec.reconcile_known_sessions,
                mutation=manager.mutation,
                binding_status=check,
            )
            try:
                assert waiting.wait(timeout=3)
                assert not future.done() and not calls
                if cancel:
                    manager.cancel_preparation("old")
            finally:
                resume.set()
            report = future.result(timeout=5)[0]
        assert not report.failed
        assert report.appended_run_terminals == int(cancel)
        assert calls == (["old"] if cancel else [])
    finally:
        resume.set()
        manager.close()
