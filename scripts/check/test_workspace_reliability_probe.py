"""Exercise qualification assertions without using a live Windows identity or executable."""

from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService

from agent import JsonlSessionStore, Session

SCRIPTS = Path(__file__).resolve().parents[1]


class _TestRecovery(WorkspaceRecoveryService):
    _tracks_owned_jobs = True

    @property
    def available(self) -> bool:
        return not self._closed and self.manager.state_available


def test_workspace_probe_reopens_with_unrelated_access_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS / "command-runtime"))
    reliability = importlib.import_module("workspace_probe.reliability")
    consumer = importlib.import_module("workspace_probe.consumer")
    sid = "test-recovery"
    store = JsonlSessionStore(tmp_path / "sessions")
    store.create(Session.new("qualification", "default", "offline/fixture", session_id=sid))

    def open_service() -> _TestRecovery:
        return _TestRecovery(WorkspaceManager(tmp_path / "workspaces", tmp_path / "state"), None)

    service = open_service()
    manager = service.manager
    scope = manager.ensure(manager.plan(sid))
    consumers = consumer.Consumers(tmp_path, store, manager, sid)
    try:
        consumers.bind_recovery(service)
        private = scope.path / "private"
        private.mkdir()
        (private / "keep").write_bytes(b"fixture")
        scan = os.scandir
        observed = []

        def denied(path):
            if path in (scope.path, private):
                observed.append(path)
                raise PermissionError("private workspace")
            return scan(path)

        monkeypatch.setattr(os, "scandir", denied)
        report = consumers.available_attachments()
        assert report["cache_reused"] and report["original_image_verified"]
        assert report["new_copy_sha256"] == consumers.uploads[1].sha256
        assert reliability.verify_available(store, service, sid)["countRequests"] == "retired"
        service.close()
        service = open_service()
        new_store = JsonlSessionStore(tmp_path / "sessions")
        consumers.bind_recovery(service, reopened_sessions=new_store)
        assert consumers.verified_attachment()["sha256"] == report["new_copy_sha256"]
        assert reliability.verify_available(new_store, service, sid)["admission"] == "verified"
        with pytest.raises(RuntimeError, match="maintenance state"):
            reliability.verify_available(new_store, service, "wrong-session")
        assert not observed
        assert (private / "keep").read_bytes() == b"fixture"
    finally:
        consumers.skills.stop()
        service.close()


def test_workspace_doctor_binds_read_receipt_and_private_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS / "package"))
    doctor = importlib.import_module("capability_smoke.workspace_maintenance")
    manager = WorkspaceManager(tmp_path / "workspaces", tmp_path / "state")
    scope = manager.ensure(manager.plan("test-recovery"))
    service = _TestRecovery(manager, None)
    operation = "wrec_" + "a" * 32
    try:
        receipt = manager.store.begin_maintenance(
            scope.key, scope.binding, operation, kind="maintenance"
        )
        manager.store.finish_maintenance(
            scope.key, scope.binding, operation, attempt=receipt.attempt, status="verified"
        )
        audit = {
            "capability": "read",
            "status": "verified",
            "worker_execution": "exited",
            "worker_exit_code": 0,
            "worker_process_id": "fixture-worker",
        }
        service._audit(operation, scope, audit)
    finally:
        service.close()
    reopened = _TestRecovery(WorkspaceManager(tmp_path / "workspaces", tmp_path / "state"), None)
    try:
        doctor._verify_reopen(reopened, scope, operation, "fixture-worker")
        with pytest.raises(RuntimeError, match="after reopen"):
            doctor._verify_reopen(reopened, scope, "unrelated", "fixture-worker")
        with pytest.raises(RuntimeError, match="mismatched"):
            doctor._verify_reopen(reopened, scope, operation, "another-worker")
        reopened._audit(operation, scope, audit | {"capability": "count"})
        with pytest.raises(RuntimeError, match="mismatched"):
            doctor._verify_reopen(reopened, scope, operation, "fixture-worker")
    finally:
        reopened.close()
