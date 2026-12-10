"""Exercise qualification assertions without using a live Windows identity or executable."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.session_workspaces.types import AccessFailure, Usage

from agent import JsonlSessionStore, Session

SCRIPTS = Path(__file__).resolve().parents[1]


class _TestRecovery(WorkspaceRecoveryService):
    _tracks_owned_jobs = True

    @property
    def available(self) -> bool:
        return not self._closed and self.manager.state_available


@pytest.mark.parametrize("frozen", [False, True], ids=("bridge", "frozen-entry"))
def test_workspace_probe_binds_reopened_operation_and_detects_omissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, frozen: bool
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS / "command-runtime"))
    monkeypatch.syspath_prepend(str(SCRIPTS / "package"))
    reliability = importlib.import_module("workspace_probe.reliability")
    doctor = importlib.import_module("capability_smoke.workspace_maintenance")
    sid = "test-recovery"
    store = JsonlSessionStore(tmp_path / "sessions")
    store.create(Session.new("qualification", "default", "offline/fixture", session_id=sid))

    def open_service() -> _TestRecovery:
        return _TestRecovery(WorkspaceManager(tmp_path / "workspaces", tmp_path / "state"), None)

    service = open_service()
    manager = service.manager
    scope = manager.ensure(manager.plan(sid))
    observed: list[str] = []
    consumers = None
    if not frozen:
        consumer = importlib.import_module("workspace_probe.consumer")
        consumers = consumer.Consumers(tmp_path, store, manager, sid, service)
        consumers.bind_recovery(service)

    def inspect(path: Path, **kwargs):
        assert path == scope.path
        if observed:
            return Usage("compliant", 2, 57)
        return Usage("unknown", 0, 0, AccessFailure("access_denied", "private", 5, 13))

    def worker(bound, capability, selected, operation):
        assert bound == scope and capability == "count" and not selected
        observed.append(operation)
        return {
            "status": "verified",
            "phase": "worker_verified",
            "worker_process_id": "fixture",
            "worker_execution": "exited",
            "worker_exit_code": 0,
        }

    # Admission pins the root and invokes the scanner directly. Exercise both
    # preflight and read-only inspection without replacing the binding checks.
    faults = pytest.MonkeyPatch()
    faults.setattr("agent.session_workspaces.manager.scan_usage", inspect)
    monkeypatch.setattr(service, "_worker", worker)
    try:
        if frozen:
            count = doctor._confirmed_count(service, sid, scope)
            doctor._require_worker("count", count)
            assert (count["files"], count["bytes"]) == (2, 57)
            operation = count["operation_id"]
        else:
            assert service.note_failure(sid, "blocked-write", scope)
            assert service.note_failure(sid, "blocked-host", scope)
            with pytest.raises(RuntimeError, match="missing or duplicate"):
                reliability.confirm(store, service, sid)
            assert not observed
            assert consumers is not None
            blocked = consumers.blocked_attachments()
            assert blocked["cache_reused"] and blocked["original_image_verified"]
            result = reliability.confirm(store, service, sid)
            assert (result["status"], result["usage_status"]) == ("verified", "compliant")
            operation = result["operation_id"]
    finally:
        if consumers is not None:
            consumers.skills.stop()
        service.close()
        faults.undo()

    reopened = open_service()
    try:
        if frozen:
            doctor._verify_reopen(reopened, sid, operation)
            with pytest.raises(RuntimeError, match="after reopen"):
                doctor._verify_reopen(reopened, sid, "unrelated")
        else:
            new_store = JsonlSessionStore(tmp_path / "sessions")
            assert consumers is not None
            consumers.bind_recovery(reopened, reopened_sessions=new_store)
            assert consumers.restored_attachment()["sha256"] == consumers.uploads[1].sha256
            assert (
                reliability.verify_reopened(new_store, reopened, sid, operation)[
                    "resolved_observations"
                ]
                == 3
            )
            with pytest.raises(RuntimeError, match="reopened maintenance index"):
                reliability.verify_reopened(new_store, reopened, sid, "unrelated")
        assert observed == [operation]
    finally:
        reopened.close()
