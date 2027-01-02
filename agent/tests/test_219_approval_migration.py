"""Exercise migration through the same approval broker used before a side effect."""

from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agent.approvals import (
    ApprovalBroker,
    ApprovalModeConflictError,
    SessionApprovalModeState,
)
from agent.approvals.models import TurnApprovalScope
from agent.computer_use.approval import PendingComputerApproval
from agent.filesystem.models import ApprovalItem, PendingFilesystemApproval
from agent.sessions import Session, SessionMetadataStore, SessionPersistError, SessionRevisionStore

_AUTO = SessionApprovalModeState("session_auto", 7)
_REVOKED = SessionApprovalModeState("per_request", 8)


def _journal(root: Path, day: int, sid: str = "a") -> None:
    session = Session.new(
        "旧会话", "default", "fake", session_id=sid, created_at=datetime(2026, 9, day, tzinfo=UTC)
    )
    (root / f"{sid}.jsonl").write_text(session.events[0].to_jsonl() + "\n", encoding="utf-8")


def _legacy(root: Path) -> Path:
    """Seed v1 disk records without invoking a writer that might migrate them."""
    for sid in ("a", "b", "c"):
        _journal(root, 1, sid)
    meta = root / "metadata.json"
    meta.write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": {
                    "a": {"display_title": "自定义标题", **_AUTO.to_dict()},
                    "b": {"approval_mode": "auto_review", "approval_mode_version": 3},
                    "c": {"archived_at": "2026-09-01T01:02:03Z", **_REVOKED.to_dict()},
                },
            }
        ),
        encoding="utf-8",
    )
    (root / "session-revisions.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": {
                    "a": {"deleted": False, "revision": 29},
                    "removed": {"deleted": True, "revision": 47},
                },
            }
        ),
        encoding="utf-8",
    )
    return meta


def _permission(root: Path) -> PendingFilesystemApproval:
    return PendingFilesystemApproval.create(
        session_id="a",
        run_id="run",
        tool_call_id="file",
        reason="migration probe",
        items=(ApprovalItem("file", root / "unused.txt", "file", frozenset({"edit"})),),
        actions=(),
    )


def _check_revocation(root: Path, broker: ApprovalBroker) -> None:
    assert broker.mode_state("a") == _REVOKED
    stale = _permission(root)
    assert broker.request(stale, timeout_seconds=0) is None
    assert stale.status == "expired"
    assert not broker.decision_current(stale)
    with pytest.raises(ApprovalModeConflictError) as conflict:
        broker.set_session_mode("a", mode="session_auto", expected_version=7)
    assert conflict.value.current == _REVOKED
    assert not broker.pending()


def test_display_snapshot_cannot_authorize_after_another_writer_revokes(tmp_path: Path) -> None:
    path = _legacy(tmp_path)
    store = SessionMetadataStore(path)
    broker = ApprovalBroker(mode_store=store)
    grant = _permission(tmp_path)
    assert broker.request(grant, timeout_seconds=0).approved
    assert grant.decision_source == "session_auto"
    assert broker.decision_current(grant)
    with store.read_item("a") as displayed:
        assert displayed.approval_mode == "session_auto"
        other = ApprovalBroker(mode_store=SessionMetadataStore(path))
        assert other.set_session_mode("a", mode="per_request", expected_version=7) == _REVOKED
        assert not broker.decision_current(grant)
        _check_revocation(tmp_path, broker)
    for _ in range(2):
        reopened = SessionMetadataStore(path)
        _check_revocation(tmp_path, ApprovalBroker(mode_store=reopened))
        assert reopened.get("a").display_title == "自定义标题"
        assert reopened.get("b").approval_mode == "auto_review"
        assert reopened.get("b").approval_mode_version == 3
        assert reopened.get("c").archived_at == datetime(2026, 9, 1, 1, 2, 3, tzinfo=UTC)
        assert reopened.get("c").approval_mode_version == 8
    # Re-enabling the same mode must not revive the old authorization.
    broker.set_session_mode("a", mode="session_auto", expected_version=8)
    assert not broker.decision_current(grant)
    assert broker.request(_permission(tmp_path), timeout_seconds=0).approved


def _contender(root: Path, ready: Any, results: Any) -> None:
    ready.wait(timeout=45)
    meta = SessionMetadataStore(root / "metadata.json")
    broker = ApprovalBroker(mode_store=meta)
    try:
        state = broker.set_session_mode("a", mode="per_request", expected_version=7)
        success = True
    except ApprovalModeConflictError as exc:
        state = exc.current
        success = False
    revisions = SessionRevisionStore(root / "session-revisions.json")
    if success:
        meta.set_display_title("a", "改名")
    else:
        meta.set_archived_at("a", datetime(2026, 12, 31, tzinfo=UTC))
    results.put((success, state, revisions.next_revision("a")))


def test_first_open_race_has_one_winning_revocation_and_keeps_revisions(tmp_path: Path) -> None:
    path = _legacy(tmp_path)
    ctx = multiprocessing.get_context("spawn")
    ready, results = ctx.Barrier(2), ctx.Queue()
    children = [ctx.Process(target=_contender, args=(tmp_path, ready, results)) for _ in range(2)]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(60)
            assert child.exitcode == 0
        outcomes = [results.get(timeout=2) for _ in children]
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(10)
            child.close()
        results.close()
    assert sorted(won for won, _, _ in outcomes) == [False, True]
    assert all(state == _REVOKED for _, state, _ in outcomes)
    assert sorted(rev for _, _, rev in outcomes) == [30, 31]
    revisions = SessionRevisionStore(tmp_path / "session-revisions.json")
    assert revisions.current_revisions(["a", "removed"]) == {"a": 31, "removed": 47}
    assert revisions.next_revision("removed") == 48
    store = SessionMetadataStore(path)
    assert store.get("a").display_title == "改名"
    assert store.get("a").archived_at == datetime(2026, 12, 31, tzinfo=UTC)
    _check_revocation(tmp_path, ApprovalBroker(mode_store=store))


def _exit_before_notification(path: Path) -> None:
    def lost_notification(_sid: str, state: SessionApprovalModeState) -> None:
        os._exit(42 if state == _REVOKED else 43)

    broker = ApprovalBroker(
        mode_store=SessionMetadataStore(path),
        on_mode_changed=lost_notification,
    )
    broker.set_session_mode("a", mode="per_request", expected_version=7)


def test_revocation_survives_writer_exit_before_notification(tmp_path: Path) -> None:
    path = _legacy(tmp_path)
    broker = ApprovalBroker(mode_store=SessionMetadataStore(path))
    grant = _permission(tmp_path)
    assert broker.request(grant, timeout_seconds=0).approved
    process = multiprocessing.get_context("spawn").Process(
        target=_exit_before_notification, args=(path,)
    )
    process.start()
    try:
        process.join(60)
        assert process.exitcode == 42
    finally:
        if process.is_alive():
            process.terminate()
            process.join(10)
        process.close()
    assert not broker.decision_current(grant)
    _check_revocation(tmp_path, broker)
    _check_revocation(tmp_path, ApprovalBroker(mode_store=SessionMetadataStore(path)))


def test_recreated_session_id_cannot_inherit_auto_grant(tmp_path: Path) -> None:
    path = _legacy(tmp_path)
    broker = ApprovalBroker(mode_store=SessionMetadataStore(path))
    grant = _permission(tmp_path)
    assert broker.request(grant, timeout_seconds=0).approved
    _journal(tmp_path, 2)
    assert not broker.decision_current(grant)
    for candidate in (broker, ApprovalBroker(mode_store=SessionMetadataStore(path))):
        assert candidate.mode_state("a").mode == "per_request"
        with pytest.raises(ApprovalModeConflictError):
            candidate.set_session_mode("a", mode="session_auto", expected_version=7)
        assert candidate.request(_permission(tmp_path), timeout_seconds=0) is None


def test_same_timestamp_but_different_creation_event_cannot_inherit_grant(tmp_path: Path) -> None:
    path = _legacy(tmp_path)
    broker = ApprovalBroker(mode_store=SessionMetadataStore(path))
    granted = _permission(tmp_path)
    assert broker.request(granted, timeout_seconds=0).approved
    replacement = Session.new(
        "另一段对话",
        "default",
        "fake",
        session_id="a",
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    journal = tmp_path / "a.jsonl"
    journal.write_text(replacement.events[0].to_jsonl() + "\n", encoding="utf-8")
    assert not broker.decision_current(granted)
    reopened = ApprovalBroker(mode_store=SessionMetadataStore(path))
    assert reopened.request(_permission(tmp_path), timeout_seconds=0) is None


def test_identical_restored_history_keeps_settings_but_requires_a_new_decision(
    tmp_path: Path,
) -> None:
    path = _legacy(tmp_path)
    broker = ApprovalBroker(mode_store=SessionMetadataStore(path))
    granted = _permission(tmp_path)
    assert broker.request(granted, timeout_seconds=0).approved
    journal = tmp_path / "a.jsonl"
    restored = tmp_path / "restored"
    restored.write_bytes(journal.read_bytes())
    restored.replace(journal)
    assert not broker.decision_current(granted)
    reopened = ApprovalBroker(mode_store=SessionMetadataStore(path))
    assert reopened.mode_state("a") == _AUTO
    assert reopened.request(_permission(tmp_path), timeout_seconds=0).approved


def test_replacement_already_in_auto_mode_is_not_a_successful_change_for_an_old_card(
    tmp_path: Path,
) -> None:
    path = _legacy(tmp_path)
    store = SessionMetadataStore(path)
    broker = ApprovalBroker(mode_store=store)
    broker.set_session_mode("a", mode="per_request", expected_version=7)

    # Simulate a complete, internally consistent restore while the host checks
    # readiness. The replacement happens to be auto-enabled at the same version.
    other = tmp_path / "other"
    other.mkdir()
    _journal(other, 2)
    restored = SessionMetadataStore(other / path.name)
    enabled = SessionApprovalModeState("session_auto", 8)
    restored.path.write_text(
        json.dumps({"version": 1, "sessions": {"a": enabled.to_dict()}}),
        encoding="utf-8",
    )
    assert restored.get("a").approval_mode == "session_auto"

    def replace_session(_: object) -> None:
        (other / "a.jsonl").replace(tmp_path / "a.jsonl")
        restored.path.replace(path)
        restored.database_path.replace(store.database_path)

    card = _permission(tmp_path)
    conflicts: list[SessionApprovalModeState] = []

    def submit(row: dict[str, object]) -> None:
        if row["status"] != "pending":
            return
        try:
            broker.decide_and_enable_session_auto(
                card.request_id,
                session_id="a",
                run_id="run",
                expected_request_version=card.version,
                expected_mode_version=8,
                precondition=replace_session,
            )
        except ApprovalModeConflictError as exc:
            conflicts.append(exc.current)

    broker.add_listener(submit)
    assert broker.request(card, timeout_seconds=0) is None
    assert conflicts == [enabled]
    assert not broker.decision_current(card)


def test_deleted_authority_never_reuses_a_grant_version(tmp_path: Path) -> None:
    _journal(tmp_path, 1)
    path = tmp_path / "metadata.json"
    store = SessionMetadataStore(path)
    original = ApprovalBroker(mode_store=store)
    original.set_session_mode("a", mode="session_auto", expected_version=0)
    grant = _permission(tmp_path)
    assert original.request(grant, timeout_seconds=0).approved
    # The durable delete precedes a different session reusing the same id.
    (tmp_path / "a.jsonl").rename(tmp_path / "deleted")
    store.delete("a")
    assert "a" not in store.load_all()
    _journal(tmp_path, 2)
    current = ApprovalBroker(mode_store=SessionMetadataStore(path))
    state = current.mode_state("a")
    assert state.mode == "per_request"
    with pytest.raises(ApprovalModeConflictError):
        current.set_session_mode("a", mode="session_auto", expected_version=0)
    enabled = current.set_session_mode("a", mode="session_auto", expected_version=state.version)
    assert enabled.version > grant.approval_mode_version
    assert current.request(_permission(tmp_path), timeout_seconds=0).approved
    assert not original.decision_current(grant)


def test_unbound_legacy_policy_cannot_attach_to_later_session(tmp_path: Path) -> None:
    path = _legacy(tmp_path)
    (tmp_path / "a.jsonl").rename(tmp_path / "moved")
    broker = ApprovalBroker(mode_store=SessionMetadataStore(path))
    assert broker.mode_state("a").mode == "per_request"
    _journal(tmp_path, 2)
    assert broker.request(_permission(tmp_path), timeout_seconds=0) is None
    reopened = ApprovalBroker(mode_store=SessionMetadataStore(path))
    assert reopened.mode_state("a").mode == "per_request"


def test_standalone_grant_cannot_transfer_to_a_new_persistent_session(tmp_path: Path) -> None:
    path = tmp_path / "metadata.json"
    broker = ApprovalBroker(mode_store=SessionMetadataStore(path))
    broker.set_session_mode("a", mode="session_auto", expected_version=0)
    grant = _permission(tmp_path)
    assert broker.request(grant, timeout_seconds=0).approved
    _journal(tmp_path, 1)
    assert not broker.decision_current(grant)
    reopened = ApprovalBroker(mode_store=SessionMetadataStore(path))
    assert reopened.request(_permission(tmp_path), timeout_seconds=0) is None


def test_turn_grant_cannot_transfer_even_if_session_and_run_ids_are_reused(tmp_path: Path) -> None:
    def card(request_id: str) -> PendingComputerApproval:
        return PendingComputerApproval(
            request_id=request_id,
            session_id="a",
            run_id="run",
            tool_call_id="tool",
            kind="computer_use",
            turn_scope=TurnApprovalScope("Editor", "observe", frozenset(), frozenset()),
            details={"application": "Editor", "operation": "observe"},
        )

    _journal(tmp_path, 1)
    broker = ApprovalBroker(mode_store=SessionMetadataStore(tmp_path / "metadata.json"))
    first = card("first")

    def allow_first(row: dict[str, object]) -> None:
        if row["status"] == "pending" and row["request_id"] == first.request_id:
            broker.decide(
                first.request_id,
                first.fully_approved_decision(),
                session_id="a",
                run_id="run",
                expected_kind=first.kind,
                expected_version=first.version,
                lifetime="turn",
            )

    broker.add_listener(allow_first)
    assert broker.request(first, timeout_seconds=0).approved
    assert broker.request(card("same"), timeout_seconds=0).approved
    assert broker.decision_current(first)
    _journal(tmp_path, 2)
    assert not broker.decision_current(first)
    assert broker.request(card("replacement"), timeout_seconds=0) is None


@pytest.mark.parametrize(
    "invalid",
    [
        {"approval_mode": "session_auto"},
        {"approval_mode": "session_auto", "approval_mode_version": 0},
        {"approval_mode": "auto_review", "approval_mode_version": True},
    ],
)
def test_ambiguous_legacy_grant_never_becomes_active(
    tmp_path: Path, invalid: dict[str, object]
) -> None:
    path = _legacy(tmp_path)
    data = json.loads(path.read_bytes())
    data["sessions"]["a"] = invalid
    broken = json.dumps(data).encode()
    path.write_bytes(broken)
    broker = ApprovalBroker(mode_store=SessionMetadataStore(path))
    with pytest.raises(SessionPersistError):
        broker.request(_permission(tmp_path), timeout_seconds=0)
    assert path.read_bytes() == broken
    assert not broker.pending()
    # No partial publication may prevent an explicit repair and retry.
    _legacy(tmp_path)
    assert broker.mode_state("a") == _AUTO


@pytest.mark.parametrize("damage", [{"type": []}, {"ts": None}, {"uuid": "another"}])
def test_invalid_journal_identity_blocks_use_of_an_existing_grant(
    tmp_path: Path, damage: dict[str, object]
) -> None:
    broker = ApprovalBroker(mode_store=SessionMetadataStore(_legacy(tmp_path)))
    grant = _permission(tmp_path)
    assert broker.request(grant, timeout_seconds=0).approved
    journal = tmp_path / "a.jsonl"
    head = json.loads(journal.read_bytes())
    journal.write_text(json.dumps({**head, **damage}) + "\n", encoding="utf-8")
    with pytest.raises(SessionPersistError):
        broker.decision_current(grant)
    with pytest.raises(SessionPersistError):
        broker.request(_permission(tmp_path), timeout_seconds=0)
    assert not broker.pending()


@pytest.mark.parametrize(
    "fault", ["replayed", "missing", "truncated", "other-generation", "stale-copy"]
)
def test_reopened_store_rejects_inconsistent_authority(tmp_path: Path, fault: str) -> None:
    path = _legacy(tmp_path)
    original = path.read_bytes()
    store = SessionMetadataStore(path)
    broker = ApprovalBroker(mode_store=store)
    assert broker.mode_state("a") == _AUTO
    snapshot = tmp_path / "prior.sqlite3"
    if fault == "stale-copy":
        with (
            closing(sqlite3.connect(store.database_path)) as src,
            closing(sqlite3.connect(snapshot)) as dst,
        ):
            src.backup(dst)
    assert broker.set_session_mode("a", mode="per_request", expected_version=7) == _REVOKED
    if fault == "replayed":
        path.write_bytes(original)
    elif fault == "missing":
        store.database_path.rename(tmp_path / "missing.sqlite3")
    elif fault == "truncated":
        store.database_path.write_bytes(b"truncated")
    elif fault == "stale-copy":
        snapshot.replace(store.database_path)
    else:
        foreign = tmp_path / "another"
        foreign.mkdir()
        other = SessionMetadataStore(_legacy(foreign))
        assert other.get("a").approval_mode == "session_auto"
        other.database_path.replace(store.database_path)
    for _ in range(2):
        with pytest.raises(SessionPersistError):
            ApprovalBroker(mode_store=SessionMetadataStore(path)).request(
                _permission(tmp_path), timeout_seconds=0
            )
        with pytest.raises(SessionPersistError):
            broker.set_session_mode("a", mode="session_auto", expected_version=8)
