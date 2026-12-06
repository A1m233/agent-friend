"""Reopen real workspace/lifecycle stores after an interrupted read or cleanup."""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from agent.command_runtime import CommandRuntime
from agent.command_runtime.lifecycle import store as lifecycle
from agent.session_workspaces import native
from agent.session_workspaces.coordination import (
    CleanupObservation,
    WorkspaceConflict,
    workspace_owner,
)
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceScope, WorkspaceUnavailable
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.session_workspaces.usage import MAX_SESSION_WORKSPACE_FILE_BYTES
from agent.sessions import JsonlSessionStore, Session

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows selected-object and cleanup bindings"
)


@pytest.fixture(autouse=True)
def original_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lifecycle, "capture_boot_observation", lambda: "boot-A")


def _reopen_on_boot(monkeypatch: pytest.MonkeyPatch, relation: str) -> None:
    # A smaller uptime is insufficient even after a crash. A genuine reboot
    # may have a higher uptime by the time AF is next opened.
    monkeypatch.setattr(lifecycle, "uptime_ms", lambda: 60_000 if relation == "changed" else 20)
    monkeypatch.setattr(lifecycle, "capture_boot_observation", lambda: "next-observation")

    def compare(previous: str, current: str) -> str:
        assert (previous, current) == ("boot-A", "next-observation")
        return relation

    monkeypatch.setattr(lifecycle, "compare_boot_observations", compare)


class FixtureRecovery(WorkspaceRecoveryService):
    def __init__(self, manager: WorkspaceManager, runtime: CommandRuntime) -> None:
        self.startup_observed = threading.Event()
        super().__init__(manager, runtime)

    def _reconcile_intents(self, scope_key: str | None = None) -> None:
        super()._reconcile_intents(scope_key)
        self.startup_observed.set()

    @property
    def available(self) -> bool:
        return True


@contextmanager
def _instance(
    root: Path, instance: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[WorkspaceManager, CommandRuntime, FixtureRecovery]]:
    manager = WorkspaceManager(root / "command-workspaces")
    runtime = CommandRuntime(
        None,
        codex_home=root / "home",
        execution_root=root / "execution",
        lifecycle_dir=root / "lifecycle",
        runtime_instance_id=instance,
    )
    monkeypatch.setattr(runtime, "start_process", _unexpected)
    pending = manager.store.pending_intents()
    service = FixtureRecovery(manager, runtime)
    # Observe startup with the production executor still accepting work.
    if pending:
        assert service.startup_observed.wait(5)
    try:
        yield manager, runtime, service
    finally:
        service.close()
        runtime.close()


def _unexpected(*args: Any, **kwargs: Any) -> None:
    pytest.fail("status observation attempted a command or deletion")


def _unknown_worker(manager: WorkspaceManager, runtime: CommandRuntime, calls: list[str]) -> Any:
    def submit(
        scope: WorkspaceScope, capability: str, paths: tuple[str, ...], op: str, *selected: Any
    ) -> dict[str, str]:
        calls.append(capability)
        manager.store.mark_intent_dispatch(
            scope.key, capability, op, runtime.instance_id, "fixture-worker"
        )
        runtime._lifecycle.begin(
            "fixture-worker",
            scope="sandbox",
            session_id=scope.key,
            run_id=op,
            tool_call_id=op,
            uptime_ms=50_000,
            executor_instance_id="fixture-executor",
        )
        runtime._lifecycle.change(
            "fixture-worker",
            phase="finished",
            start_disposition="may_have_started",
            dispatch_sealed=True,
            resource_state="unverified",
            resource_evidence="start_unconfirmed",
            execution_result="unknown",
            reconciliation_required=True,
            failure="start_unconfirmed",
        )
        return {
            "status": "blocked",
            "phase": "requires_reconciliation",
            "worker_execution": "unknown",
            "error_code": "workspace_worker_outcome_unknown",
        }

    return submit


def _set_host_read_denied(monkeypatch: pytest.MonkeyPatch, target: Path) -> list[Path]:
    opened = Path.open
    content_reads: list[Path] = []

    def open_file(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == target and (args[0] if args else kwargs.get("mode")) == "rb":
            content_reads.append(path)
            raise PermissionError("selected content unavailable")
        return opened(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    return content_reads


@pytest.mark.parametrize(
    "state",
    [
        "closed",
        "system_restarted",
        "same_boot_unknown",
        "foreign_boot_unknown",
        "active_owner",
        "changed_file",
        "changed_root",
    ],
)
def test_interrupted_read_does_not_block_normal_writes_after_settled_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    calls: list[str] = []
    unresolved = state in {"same_boot_unknown", "foreign_boot_unknown"}
    with _instance(tmp_path, "original", monkeypatch) as (manager, runtime, service):
        target = manager.ensure(manager.plan("selected"))
        independent = manager.ensure(manager.plan("independent"))
        selected = target.path / "image.dat"
        selected.write_bytes(b"asset")
        with native.pin_root(target.path) as pinned:
            identity = native.named_binding(pinned, selected.name, directory=False)
        content_reads = _set_host_read_denied(monkeypatch, selected)
        monkeypatch.setattr(service, "_worker", _unknown_worker(manager, runtime, calls))
        outcome = service.repair(
            target,
            capability="read",
            selected=[selected.name],
            expected_selected={selected.name: identity},
            operation_id="deliver",
        )
        assert outcome["phase"] == "requires_reconciliation"
        assert calls == ["read"]
        with pytest.raises(WorkspaceConflict):
            manager.store.begin_host_use("external-host")
        if not unresolved and state != "system_restarted":
            runtime._lifecycle.change(
                "fixture-worker",
                resource_state="closed",
                reconciliation_required=False,
                resource_evidence="observed_exit_owned_scope_empty",
            )
        if state == "changed_file":
            selected.rename(tmp_path / "original-image")
            selected.write_bytes(b"new")
        if state == "changed_root":
            target.path.rename(tmp_path / "original-workspace")
            target.path.mkdir()
            selected.write_bytes(b"new")
    if unresolved or state == "system_restarted":
        _reopen_on_boot(
            monkeypatch,
            {
                "system_restarted": "changed",
                "same_boot_unknown": "same",
                "foreign_boot_unknown": "unknown",
            }[state],
        )
    attempts_before_restart = len(content_reads)
    owner = workspace_owner(manager.store.directory, target.key)
    if state == "active_owner":
        owner.acquire()
    try:
        with _instance(tmp_path, "reopened", monkeypatch) as (reopened, new_runtime, recovery):
            monkeypatch.setattr(recovery, "_worker", _unexpected)
            recovery.reconcile_read(target.key)
            if state == "active_owner" or unresolved:
                assert len(reopened.store.pending_intents(target.key)) == 1
                with pytest.raises(WorkspaceConflict):
                    reopened.store.begin_host_use("external-host")
                if unresolved:
                    record = new_runtime.command_resource_record("fixture-worker")
                    assert record and record.resource_evidence == "start_unconfirmed"
                    assert record.resource_state == "unverified" and record.reconciliation_required
                    assert (
                        record.execution_result == "unknown" and record.boot_observation == "boot-A"
                    )
                    assert len(content_reads) == attempts_before_restart and calls == ["read"]
                    return
                owner.release()
                recovery.reconcile_read(target.key)
            if state == "system_restarted":
                record = new_runtime.command_resource_record("fixture-worker")
                assert record and record.resource_evidence == "system_restarted"
                assert (
                    record.execution_result == "unknown"
                    and record.first_failure == "start_unconfirmed"
                )
            recovery.reconcile_read(target.key)
            receipt = reopened.store.snapshot(target.key, target.binding).receipt
            changed = state in {"changed_file", "changed_root"}
            expected_error = "workspace_object_changed" if changed else "workspace_access_denied"
            assert receipt and receipt.status == "failed" and receipt.last_error == expected_error
            assert not reopened.store.pending_intents(target.key)
            if changed:
                assert len(content_reads) == attempts_before_restart
            if state == "changed_root":
                with pytest.raises(WorkspaceConflict, match="root_changed"):
                    reopened.preflight(reopened.plan("selected"))
                write_target = independent
            else:
                write_target = target
                assert reopened.preflight(target).bytes == (3 if state == "changed_file" else 5)
            with pytest.raises(WorkspaceUnavailable, match="quota_exceeded"):
                reopened.preflight(write_target, added_bytes=2**40)
            reopened.use(write_target, "normal-write", "sandbox", ["."])
            reopened.finish_use(write_target, "normal-write", "closed")
            recovery.track_process([independent], "other-host", "host")
            recovery.release_unstarted([independent], "other-host")
            if not changed:
                with pytest.raises(PermissionError):
                    selected.read_bytes()
            assert calls == ["read"]
    finally:
        if state == "active_owner":
            owner.release()


@pytest.mark.parametrize("relation", ["same", "unknown", "changed"])
def test_cleanup_status_after_session_deletion_never_replays_grant_or_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relation: str,
) -> None:
    from agent.session_workspaces import safe_cleanup

    calls: list[str] = []
    sid = "removed-session"
    sessions = JsonlSessionStore(tmp_path / "sessions")
    sessions.create(
        Session.new(session_id=sid, title="fixture", persona="default", model="fixture")
    )
    rebooted = relation == "changed"
    with _instance(tmp_path, "original", monkeypatch) as (manager, runtime, service):
        target = manager.ensure(manager.plan(sid))
        retained = target.path / "asset"
        retained.write_bytes(b"retain")

        def failed_removal(scope: WorkspaceScope) -> tuple[CleanupObservation, str]:
            calls.append("physical")
            return CleanupObservation(
                "failed", 0, native_error=5
            ), "workspace_cleanup_access_denied"

        verify = service._verify

        def verify_grant(
            scope: WorkspaceScope, capability: native.Capability, paths: tuple[str, ...]
        ) -> dict[str, Any]:
            if capability == "delete":
                raise PermissionError("cleanup grant not observed")
            return verify(scope, capability, paths)

        monkeypatch.setattr(manager, "_remove_workspace", failed_removal)
        monkeypatch.setattr(service, "_verify", verify_grant)
        monkeypatch.setattr(service, "_worker", _unknown_worker(manager, runtime, calls))
        with manager.deleting_session(
            sid,
            session_exists=lambda: sessions.exists(sid),
            grant_for_cleanup=service.grant_for_cleanup,
        ):
            sessions.delete(sid)
        assert not sessions.exists(sid) and calls == ["physical", "delete"]
        assert manager.store.pending_intents(target.key)
    _reopen_on_boot(monkeypatch, relation)
    # Trap both automatic startup and subsequent explicit status queries.
    monkeypatch.setattr(FixtureRecovery, "_worker", _unexpected)
    monkeypatch.setattr(safe_cleanup, "remove_workspace", _unexpected)
    with _instance(tmp_path, "reopened", monkeypatch) as (reopened, new_runtime, recovery):
        record = new_runtime.command_resource_record("fixture-worker")
        assert record and record.resource_evidence == (
            "system_restarted" if rebooted else "start_unconfirmed"
        )
        assert record.execution_result == "unknown" and record.first_failure == "start_unconfirmed"
        assert record.reconciliation_required is not rebooted
        recovery.reconcile_cleanup(sid)
        first = reopened.store.cleanup_status(target.key)
        recovery.reconcile_cleanup(sid)
        assert first and reopened.store.cleanup_status(target.key) == first
        assert first["native_error"] == 5 and first["removed_count"] == 0
        assert retained.read_bytes() == b"retain" and not sessions.exists(sid)
        assert bool(reopened.store.pending_intents(target.key)) is not rebooted
        if rebooted:
            assert first["status"] == "failed"
            reopened.store.begin_host_use("other-host")
            reopened.store.finish_host_use("other-host", resource_state="closed")
        else:
            with pytest.raises(WorkspaceConflict):
                reopened.store.begin_host_use("other-host")
        assert calls == ["physical", "delete"]


@pytest.mark.parametrize("has_pending_disposition", [False, True])
def test_cleanup_replacement_distinguishes_object_loss_from_in_flight_disposition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_pending_disposition: bool,
) -> None:
    from agent.session_workspaces import safe_cleanup

    class Interrupted(BaseException):
        """The owner disappears without running its Exception handlers."""

    manager = WorkspaceManager(tmp_path / "command-workspaces")
    sid = "cleanup-replacement"
    scope = manager.ensure(manager.plan(sid))
    independent = manager.ensure(manager.plan("independent"))
    selected = scope.path / "item"
    selected.write_bytes(b"original")
    sessions = JsonlSessionStore(tmp_path / "sessions")
    sessions.create(
        Session.new(session_id=sid, title="fixture", persona="default", model="fixture")
    )
    dispositions: list[str] = []

    def interrupt(item: native.PinnedObject) -> None:
        dispositions.append(item.path.name)
        raise Interrupted

    monkeypatch.setattr(safe_cleanup, "_dispose", interrupt)
    with (
        pytest.raises(Interrupted),
        manager.deleting_session(sid, session_exists=lambda: sessions.exists(sid)),
    ):
        sessions.delete(sid)
        if not has_pending_disposition:
            raise Interrupted
    original = manager.store.pending_intents(scope.key)[0]
    assert not sessions.exists(sid) and not original.data["workers"]
    retained = tmp_path / "kept-original"
    if has_pending_disposition:
        assert original.data["phase"] == "physical" and original.data["pending"]["path"] == "item"
        assert dispositions == ["item"]
        selected.rename(retained)
    else:
        assert original.data["phase"] == "logical" and not original.data.get("pending")
        assert not dispositions
        scope.path.rename(retained)
        scope.path.mkdir()
    selected.write_bytes(b"replacement")
    monkeypatch.setattr(safe_cleanup, "remove_workspace", _unexpected)
    monkeypatch.setattr(FixtureRecovery, "_worker", _unexpected)
    with _instance(tmp_path, "replacement-runtime", monkeypatch) as (reopened, _, service):
        service.reconcile_cleanup(sid)
        first = reopened.store.cleanup_status(scope.key)
        service.reconcile_cleanup(sid)
        assert first and reopened.store.cleanup_status(scope.key) == first
        assert selected.read_bytes() == b"replacement"
        assert (
            retained if has_pending_disposition else retained / "item"
        ).read_bytes() == b"original"
        if has_pending_disposition:
            assert reopened.store.pending_intents(scope.key)
            with pytest.raises(WorkspaceConflict):
                reopened.store.begin_host_use("external-host")
        else:
            assert not reopened.store.pending_intents(scope.key)
            assert (first["status"], first["error"], first["removed_count"]) == (
                "failed",
                "session_delete_unconfirmed",
                0,
            )
            with (
                pytest.raises(WorkspaceConflict, match="cleanup_recorded"),
                reopened.store.inspection(scope.key, scope.binding),
            ):
                pytest.fail("old tombstone admitted a write")
            service.track_process([independent], "other-host", "host")
            service.release_unstarted([independent], "other-host")


def test_failed_count_with_closed_worker_returns_writes_to_actual_usage_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _instance(tmp_path, "count-runtime", monkeypatch) as (manager, runtime, service):
        scope = manager.ensure(manager.plan("count-failure"))
        private = scope.path / "private"
        private.mkdir()
        file = private / "data"
        file.write_bytes(b"count me")
        scan = os.scandir
        calls: list[str] = []

        def deny_selected_directory(path: Any) -> Any:
            if path == private:
                raise PermissionError("unreadable directory")
            return scan(path)

        def failed_count(
            target: WorkspaceScope, capability: str, selected: tuple[str, ...], op: str
        ) -> dict[str, Any]:
            assert target == scope and capability == "count" and not selected
            calls.append(op)
            manager.store.mark_count_dispatch(
                scope.key, scope.binding, op, runtime.instance_id, "failed-worker"
            )
            runtime._lifecycle.begin(
                "failed-worker", scope="sandbox", session_id=scope.key, run_id=op, tool_call_id=op
            )
            runtime._lifecycle.change(
                "failed-worker",
                phase="finished",
                execution_result="exited",
                resource_state="closed",
                resource_evidence="observed_exit_owned_scope_empty",
                exit_code=1,
            )
            return {
                "status": "failed",
                "phase": "worker_exited",
                "error_code": "workspace_unknown_owner",
                "worker_execution": "exited",
                "worker_exit_code": 1,
                "worker_process_id": "failed-worker",
            }

        monkeypatch.setattr(service, "_worker", failed_count)
        with monkeypatch.context() as denied:
            denied.setattr(os, "scandir", deny_selected_directory)
            result = service.repair(scope, operation_id="count-failed")
            assert result["worker_execution"] == "exited" and result["status"] == "failed"
            with pytest.raises(WorkspaceUnavailable, match="usage_unavailable") as blocked:
                manager.preflight(scope)
            assert (
                blocked.value.usage.failure and blocked.value.usage.failure.kind == "access_denied"
            )
        assert manager.preflight(scope).bytes == len(b"count me")
        with manager.materialization(scope, added_files=1, added_bytes=1):
            (scope.path / "after").write_bytes(b"x")
        with file.open("r+b") as stream:
            stream.truncate(MAX_SESSION_WORKSPACE_FILE_BYTES + 1)
        with pytest.raises(WorkspaceUnavailable, match="quota_exceeded") as over:
            manager.use(scope, "next", "sandbox", ["."])
        assert over.value.usage.bytes == MAX_SESSION_WORKSPACE_FILE_BYTES + 2
        assert calls == ["count-failed"]
