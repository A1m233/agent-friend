"""Closed legacy count failures preserve the evidence, never access or retry the directory."""

from __future__ import annotations

import os
from contextlib import closing
from pathlib import Path

import pytest
from agent.command_runtime import CommandRuntime
from agent.session_workspaces import admin_recovery
from agent.session_workspaces.manager import WorkspaceManager

from .test_workspace_count_reconciliation import (
    OfflineService,
    _forbid_inspection,
    _forbid_launch,
    _reopen,
    _settled_legacy_count,
    _setup,
)


@pytest.mark.parametrize(
    "last_error",
    [
        "workspace_maintenance_report_limit",
        "workspace_unsupported_acl",
        "workspace_count_reconciled_access_denied",
    ],
)
def test_two_failed_counts_do_not_gate_new_work_or_grant_admin_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last_error: str
) -> None:
    sid = "test-session"
    original, scope = _setup(tmp_path)
    private = scope.path / "private"
    private.mkdir()
    asset = private / "original"
    asset.write_bytes(b"keep")
    identity = asset.stat()
    first = _settled_legacy_count(
        original,
        scope,
        sid,
        "workspace_maintenance_report_limit",
        "workspace_count_retry_available",
    )
    second = _settled_legacy_count(
        original, scope, sid, last_error, "workspace_count_retry_exhausted"
    )
    receipt = original.store.snapshot(scope.key, scope.binding).receipt
    assert receipt and receipt.attempt == 2 and receipt.last_error == last_error
    _forbid_inspection(scope, monkeypatch)
    monkeypatch.setattr(CommandRuntime, "start_process", _forbid_launch)
    monkeypatch.setattr(OfflineService, "_worker", _forbid_launch)
    monkeypatch.setattr(admin_recovery, "_packaged_root", lambda: tmp_path)
    for key in ("first-boot", "second-boot"):
        manager = WorkspaceManager(original.workspaces_root)
        with (
            closing(_reopen(tmp_path, key)) as runtime,
            closing(OfflineService(manager, runtime)) as service,
        ):
            service._executor.shutdown(wait=True)
            assert service.maintenance_session(first) == sid
            assert service.get("other", second) is None
            prior = service.get(sid, second)
            assert prior and prior["error_code"] == "workspace_count_retry_exhausted"
            assert not prior.get("admin_recovery_available")
            assert service.get(sid, second) == prior
            manager.preflight(scope)
            service.track_process([scope], "new-op", "host")
            service.release_unstarted([scope], "new-op")
            assert manager.plan(sid).existing_binding == scope.binding
            assert os.path.samestat(asset.stat(), identity)
            assert asset.read_bytes() == b"keep"
            assert manager.store.snapshot(scope.key, scope.binding).receipt == receipt
            assert not manager.store.pending_admin_counts()
            assert not (manager.state_directory / "admin-requests").exists()
