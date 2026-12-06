from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from agent.command_runtime.lifecycle.store import LifecycleStore, LifecycleUnavailable


@pytest.fixture(autouse=True)
def stable_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "agent.command_runtime.lifecycle.store.capture_boot_observation", lambda: "boot-A"
    )


@pytest.mark.parametrize("directory", ["home/journal", "exec/journal"])
def test_runtime_journal_cannot_live_inside_executor_writable_roots(
    tmp_path: Path, directory: str
) -> None:
    from agent.command_runtime import CommandRuntime

    with pytest.raises(ValueError, match="outside"):
        CommandRuntime(
            None,
            codex_home=tmp_path / "home",
            execution_root=tmp_path / "exec",
            lifecycle_dir=tmp_path / directory,
        )


def test_restart_preserves_uncertain_work_and_first_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.command_runtime.lifecycle.store.uptime_ms", lambda: 100_000)
    first = LifecycleStore("first", tmp_path / "journal")
    assert first.error is None
    first.begin("proc_unknown", uptime_ms=100_000)
    first.change(
        "proc_unknown",
        phase="starting",
        execution_result="unknown",
        resource_state="unverified",
        resource_evidence="start_unconfirmed",
        start_disposition="may_have_started",
        reconciliation_required=True,
        failure="start_timeout",
    )
    first.change("proc_unknown", failure="connection_lost")
    first.close()
    second = LifecycleStore("second", tmp_path / "journal")
    try:
        assert second.error is None
        record = second.blockers()[0]
        assert record.phase == "finished"
        assert record.execution_result == "unknown"
        assert record.first_failure == "start_timeout"
        assert record.failures == ["start_timeout", "connection_lost"]
        assert record.resource_evidence == "start_unconfirmed"
    finally:
        second.close()


def test_proven_system_restart_closes_resources_without_rewriting_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = LifecycleStore("first", tmp_path / "journal")
    first.begin("proc_unknown", uptime_ms=100_000)
    first.change(
        "proc_unknown",
        phase="starting",
        execution_result="unknown",
        resource_state="unverified",
        reconciliation_required=True,
    )
    first.close()
    monkeypatch.setattr(
        "agent.command_runtime.lifecycle.store.capture_boot_observation", lambda: "boot-B"
    )
    monkeypatch.setattr(
        "agent.command_runtime.lifecycle.store.compare_boot_observations", lambda _a, _b: "changed"
    )
    monkeypatch.setattr("agent.command_runtime.lifecycle.store.uptime_ms", lambda: 200_000)
    second = LifecycleStore("second", tmp_path / "journal")
    try:
        record = second.get("proc_unknown")
        assert record is not None and record.resource_state == "closed"
        assert record.execution_result == "unknown"
        assert not second.blockers(maintenance=True)
    finally:
        second.close()


def _v1(op: str, **facts: object) -> dict[str, object]:
    return {
        "operation_id": op,
        "runtime_instance_id": "old",
        "kind": "command",
        "scope": "sandbox",
        "parent_operation_id": None,
        "executor_instance_id": None,
        "session_id": "s",
        "run_id": "r",
        "tool_call_id": "t",
        "phase": "finished",
        "execution_result": "not_started",
        "resource_state": "unverified",
        "resource_evidence": "previous_runtime_unconfirmed",
        "reconciliation_required": True,
        "stop_reason": None,
        "exit_code": None,
        "first_failure": None,
        "failures": [],
        "created_at": 12.0,
        "updated_at": 13.0,
        "uptime_ms": 100_000,
        "version": 4,
        **facts,
    }


def _write_legacy(directory: Path, *records: dict[str, object]) -> bytes:
    # Create the same protected directory used by the old writer.
    LifecycleStore("fixture", directory).close()
    payload = {"records": records, "recoveries": []}
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    raw = json.dumps({"schemaVersion": 1, "payloadSha256": digest, **payload}).encode()
    (directory / "state.json").write_bytes(raw)
    return raw


@pytest.mark.parametrize("confirmed", [False, True])
def test_v1_parent_preparation_after_older_runtime_overwrote_reason(
    tmp_path: Path, confirmed: bool
) -> None:
    directory = tmp_path / "journal"
    child = _v1(
        "prepare",
        kind="prepare",
        parent_operation_id="proc",
        executor_instance_id="executor",
        first_failure="preparation_failed",
        failures=["preparation_failed"],
    )
    if confirmed:
        child.update(
            resource_state="closed",
            resource_evidence="builtin_preparation_finished",
            reconciliation_required=False,
        )
    _write_legacy(directory, child, _v1("proc"))
    store = LifecycleStore("new", directory)
    try:
        assert store.error is None
        assert json.loads((directory / "state.json").read_bytes())["schemaVersion"] == 2
        parent = store.get("proc")
        assert (
            parent is not None
            and parent.start_disposition == "not_submitted"
            and parent.dispatch_sealed
        )
        assert parent.resource_evidence == (
            "preparation_children_closed" if confirmed else "preparation_children_pending"
        )
        assert {r.operation_id for r in store.blockers()} == (
            set() if confirmed else {"proc", "prepare"}
        )
        migrated = store.get("prepare")
        assert migrated is not None and migrated.start_disposition == "legacy_unknown"
        assert migrated.first_failure == "preparation_failed"
        assert "boot_observation" not in migrated.public()
    finally:
        store.close()


def test_v1_established_reboot_closure_survives_upgrade_and_later_reload(tmp_path: Path) -> None:
    directory = tmp_path / "journal"
    _write_legacy(
        directory,
        _v1(
            "proc",
            executor_instance_id="old-executor",
            execution_result="unknown",
            resource_state="closed",
            resource_evidence="system_restarted",
            reconciliation_required=False,
            first_failure="start_timeout",
            failures=["start_timeout"],
        ),
    )
    for owner in ("upgraded", "reopened"):
        store = LifecycleStore(owner, directory)
        try:
            assert store.error is None and not store.blockers(maintenance=True)
            row = store.get("proc")
            assert row is not None and row.resource_state == "closed"
            assert row.resource_evidence == "legacy_system_restarted"
            assert row.execution_result == "unknown" and row.first_failure == "start_timeout"
        finally:
            store.close()


def test_malformed_v1_keeps_original_bytes_and_does_not_invent_unsent(tmp_path: Path) -> None:
    directory = tmp_path / "journal"
    ambiguous = _v1("proc")
    del ambiguous["executor_instance_id"]
    original = _write_legacy(directory, ambiguous)
    store = LifecycleStore("new", directory)
    try:
        assert store.error == "lifecycle_state_unavailable"
        assert (directory / "state.json").read_bytes() == original
        with pytest.raises(LifecycleUnavailable):
            store.begin("other")
    finally:
        store.close()


def test_prior_uptime_only_or_foreign_boot_does_not_release_or_reanchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "journal"
    _write_legacy(directory, _v1("setup", kind="setup"))
    monkeypatch.setattr("agent.command_runtime.lifecycle.store.uptime_ms", lambda: 5)
    first = LifecycleStore("new", directory)
    assert first.blockers()[0].boot_observation == "boot-A"
    first.close()
    monkeypatch.setattr(
        "agent.command_runtime.lifecycle.store.capture_boot_observation", lambda: "boot-B"
    )
    monkeypatch.setattr(
        "agent.command_runtime.lifecycle.store.compare_boot_observations", lambda _a, _b: "changed"
    )
    second = LifecycleStore("on-B", directory)
    assert not second.blockers()
    closed = second.get("setup")
    assert closed is not None and closed.resource_evidence == "system_restarted"
    second.close()
    monkeypatch.setattr(
        "agent.command_runtime.lifecycle.store.capture_boot_observation", lambda: "foreign"
    )
    monkeypatch.setattr(
        "agent.command_runtime.lifecycle.store.compare_boot_observations", lambda _a, _b: "unknown"
    )
    third = LifecycleStore("third", directory)
    try:
        row = third.blockers()[0]
        assert row.boot_observation == "boot-A"
        monkeypatch.setattr(
            "agent.command_runtime.lifecycle.store.compare_boot_observations",
            lambda *_: pytest.fail("diagnostic export resampled boot"),
        )
        assert third.boot_status(row) == "unknown"
    finally:
        third.close()


def test_sealing_converges_only_after_all_children_and_never_reopens_by_late_write(
    tmp_path: Path,
) -> None:
    store = LifecycleStore("rt", tmp_path / "journal")
    try:
        store.begin("parent", phase="preparing")
        for name in ("early", "late"):
            store.begin(
                name,
                kind="prepare",
                parent_operation_id="parent",
                phase="preparing",
                resource_state="unverified",
                reconciliation_required=True,
            )
        store.change(
            "early", phase="finished", resource_state="closed", reconciliation_required=False
        )
        before = store.get("parent")
        assert before is not None and before.phase == "preparing"
        parent = store.change("parent", dispatch_sealed=True)
        assert (
            parent.reconciliation_required
            and parent.resource_evidence == "preparation_children_pending"
        )
        with pytest.raises(LifecycleUnavailable, match="sealed"):
            store.begin("too-late", kind="prepare", parent_operation_id="parent")
        store.change(
            "late", phase="finished", resource_state="closed", reconciliation_required=False
        )
        persisted = json.loads((tmp_path / "journal/state.json").read_bytes())
        assert {r["operation_id"]: r["resource_state"] for r in persisted["records"]} == {
            "parent": "closed",
            "early": "closed",
            "late": "closed",
        }
        closed = store.get("late")
        stale = store.change("late", resource_state="unverified", reconciliation_required=True)
        assert closed == stale
        assert not store.blockers()
        reopened = store.reopen_unstarted("parent")
        assert not reopened.dispatch_sealed and reopened.resource_state == "not_created"
        store.change(
            "parent",
            start_disposition="may_have_started",
            execution_result="unknown",
            resource_state="unverified",
            reconciliation_required=True,
            dispatch_sealed=True,
        )
        with pytest.raises(LifecycleUnavailable, match="not_retryable"):
            store.reopen_unstarted("parent")
        store.change("parent", start_disposition="acknowledged")
        active = store.get("parent")
        assert active is not None and active.reconciliation_required
    finally:
        store.close()


def test_prune_keeps_closed_children_for_an_unfinished_parent() -> None:
    store = LifecycleStore("rt")
    try:
        store.begin("parent")
        store.begin("child", kind="prepare", parent_operation_id="parent")
        store.change("child", phase="finished", resource_state="closed")
        for i in range(140):
            op = f"independent-{i}"
            store.begin(op)
            store.change(op, phase="finished", resource_state="closed", dispatch_sealed=True)
        assert store.get("child") is not None and len(store.records()) < 140
        parent = store.change("parent", dispatch_sealed=True)
        assert parent.resource_state == "closed"
        assert parent.resource_evidence == "preparation_children_closed"
    finally:
        store.close()


def test_failed_atomic_parent_child_convergence_keeps_previous_blockers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "journal"
    store = LifecycleStore("rt", directory)
    try:
        store.begin("parent")
        store.begin(
            "child",
            kind="prepare",
            parent_operation_id="parent",
            phase="preparing",
            resource_state="unverified",
            reconciliation_required=True,
        )
        store.change("parent", dispatch_sealed=True)
        before = (directory / "state.json").read_bytes()

        def denied(*args: object) -> None:
            raise OSError("disk unavailable")

        monkeypatch.setattr("agent.command_runtime.lifecycle.store.os.replace", denied)
        with pytest.raises(LifecycleUnavailable, match="write_failed"):
            store.change(
                "child", phase="finished", resource_state="closed", reconciliation_required=False
            )
        assert {r.operation_id for r in store.blockers()} == {"parent", "child"}
        assert (directory / "state.json").read_bytes() == before
    finally:
        store.close()


def test_second_owner_cannot_overwrite_journal(tmp_path: Path) -> None:
    first = LifecycleStore("first", tmp_path / "journal")
    first.begin("proc_original")
    second = LifecycleStore("second", tmp_path / "journal")
    try:
        assert second.error == "lifecycle_owner_active"
        with pytest.raises(LifecycleUnavailable):
            second.begin("proc_replacement")
        assert first.get("proc_original") is not None
    finally:
        second.close()
        first.close()


def test_closed_owner_cannot_overwrite_a_restarted_runtime(tmp_path: Path) -> None:
    first = LifecycleStore("first", tmp_path / "journal")
    first.begin("proc_old")
    first.close()
    second = LifecycleStore("second", tmp_path / "journal")
    try:
        second.begin("proc_new")
        with pytest.raises(LifecycleUnavailable, match="closed"):
            first.change("proc_old", phase="finished")
    finally:
        second.close()


def test_corrupt_journal_and_failed_write_do_not_allow_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = LifecycleStore("first", tmp_path / "journal")
    first.begin("proc_saved")
    first.close()
    (tmp_path / "journal/state.json").write_text(
        '{"schemaVersion":999,"records":[]}', encoding="utf-8"
    )
    corrupt = LifecycleStore("second", tmp_path / "journal")
    try:
        with pytest.raises(LifecycleUnavailable):
            corrupt.begin("proc_no_dispatch")
    finally:
        corrupt.close()
    memory = LifecycleStore("memory", tmp_path / "another")

    def fail(*_: object) -> None:
        raise OSError("disk unavailable")

    monkeypatch.setattr("agent.command_runtime.lifecycle.store.os.replace", fail)
    try:
        with pytest.raises(LifecycleUnavailable, match="write_failed"):
            memory.begin("proc_never_sent")
        with pytest.raises(LifecycleUnavailable):
            memory.begin("proc_no_retry")
    finally:
        memory.close()


def test_journal_excludes_command_material_and_protects_unresolved_records(tmp_path: Path) -> None:
    store = LifecycleStore("runtime", tmp_path / "journal")
    try:
        store.begin("proc_unknown")
        store.change("proc_unknown", resource_state="unverified", reconciliation_required=True)
        for index in range(140):
            operation = f"proc_{index}"
            store.begin(operation)
            store.change(operation, phase="finished", resource_state="closed")
        assert store.get("proc_unknown") is not None
        assert len(store.records()) < 140
        data = json.loads((tmp_path / "journal/state.json").read_text(encoding="utf-8"))
        assert all("argv" not in record and "env" not in record for record in data["records"])
        with pytest.raises(ValueError):
            store.change("proc_unknown", failure="secret command text")
    finally:
        store.close()
