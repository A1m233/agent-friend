"""Interrupted Windows workspace cleanup, with real handles and persisted receipts."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent.session_workspaces import intent_reconciliation, native, safe_cleanup
from agent.session_workspaces.cleanup_resolution import cleanup_cases, resolve_cleanup
from agent.session_workspaces.coordination import WorkspaceConflict
from agent.session_workspaces.intent_reconciliation import _originals_in_parent
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.session_workspaces.types import relative_location

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows handle disposition")


class Interrupted(BaseException):
    pass


def test_deleted_or_renamed_object_after_4096_siblings(tmp_path: Path) -> None:
    with native.pin_root(tmp_path) as parent:
        original = tmp_path / "original"
        original.touch()
        with native.pin_relative(parent, original.name, directory=False) as item:
            binding = item.binding
        for i in range(4097):
            (tmp_path / f"file-{i:05}").touch()
        renamed = tmp_path / "zz-renamed"
        original.rename(renamed)
        assert _originals_in_parent(tmp_path, {binding}, parent.binding)
        renamed.unlink()
        assert not _originals_in_parent(tmp_path, {binding}, parent.binding)


def test_restart_after_disposition_searches_all_siblings_without_deleting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    scope = manager.ensure(manager.plan("A"))
    for i in range(4098):
        (scope.path / f"file-{i:05}").touch()

    def interrupted(node: safe_cleanup._Node) -> None:
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(safe_cleanup, "_confirm_removed", interrupted)
        with (
            pytest.raises(Interrupted),
            manager.deleting_session("A", session_exists=lambda: False),
        ):
            pass

    (intent,) = manager.store.pending_intents(scope.key)
    pending = intent.data["pending"]
    assert pending["version"] == 2 and pending["path"] == "siblings-v2:"
    assert pending["parent_path"] == "." and len(pending["children"]) == 64
    assert not (scope.path / pending["children"][0]["name"]).exists()
    assert len(list(scope.path.iterdir())) == 4097
    reopened = WorkspaceManager(manager.workspaces_root)
    service = WorkspaceRecoveryService(reopened, None)
    try:
        service.reconcile_cleanup("A")
        service.reconcile_cleanup("A")
    finally:
        service.close()
    assert not reopened.store.pending_intents(scope.key)
    (case,) = cleanup_cases(reopened)
    assert case.can_retry_cleanup and not case.can_retain
    assert len(list(scope.path.iterdir())) == 4097
    result = resolve_cleanup(
        reopened, case.case_id, action="retry_cleanup", session_exists=lambda _: False
    )
    assert result["status"] == "complete" and result["removed_count"] is None
    assert not scope.path.exists() and not cleanup_cases(reopened)


def test_partial_batch_retries_only_on_explicit_request_for_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    scope = manager.ensure(manager.plan("A"))
    for i in range(9):
        (scope.path / str(i)).touch()
    monkeypatch.setattr(safe_cleanup, "MAX_ENTRIES", 3)
    dispose = safe_cleanup._dispose
    calls = 0

    def fail_next_batch(item: native.PinnedObject) -> None:
        nonlocal calls
        calls += 1
        if calls == 5:
            raise PermissionError("interrupted")
        dispose(item)

    with monkeypatch.context() as patch:
        patch.setattr(safe_cleanup, "_dispose", fail_next_batch)
        with manager.deleting_session("A", session_exists=lambda: False):
            pass

    reopened = WorkspaceManager(manager.workspaces_root)
    status = reopened.store.cleanup_status(scope.key)
    assert status and status["status"] == "partial" and status["removed_count"] == 4
    (case,) = cleanup_cases(reopened)
    assert case.can_retry_cleanup and len(list(scope.path.iterdir())) == 5
    with pytest.raises(WorkspaceConflict, match="session_changed"):
        resolve_cleanup(
            reopened, case.case_id, action="retry_cleanup", session_exists=lambda _: True
        )
    assert len(list(scope.path.iterdir())) == 5
    result = resolve_cleanup(
        reopened, case.case_id, action="retry_cleanup", session_exists=lambda _: False
    )
    assert result["status"] == "complete" and result["removed_count"] == 10
    assert not scope.path.exists() and not cleanup_cases(reopened)


@pytest.mark.parametrize(
    "fault",
    [
        "renamed",
        "replaced",
        "parent",
        "escape",
        "duplicate",
        "truncated",
        "unknown_version",
        "timeout",
        "none",
    ],
)
def test_reconciliation_requires_every_member_of_the_pending_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    scope = manager.ensure(manager.plan("A"))
    folder = scope.path / "artifacts"
    folder.mkdir()
    for i in range(70):
        (folder / str(i)).touch()
    outside = tmp_path / "retained"
    outside.write_bytes(b"retained")
    calls = 0
    confirm = safe_cleanup._confirm_removed

    def interrupt_group(node: safe_cleanup._Node) -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise Interrupted
        confirm(node)

    with monkeypatch.context() as patch:
        patch.setattr(safe_cleanup, "_confirm_removed", interrupt_group)
        with (
            pytest.raises(Interrupted),
            manager.deleting_session("A", session_exists=lambda: False),
        ):
            pass

    (intent,) = manager.store.pending_intents(scope.key)
    pending = intent.data["pending"]
    assert pending["parent_path"] == "artifacts"
    # Legacy readers validate the envelope and refuse to interpret the marker
    # as a relative path. They cannot settle a group as just its first child.
    with pytest.raises(ValueError):
        relative_location(pending["path"])
    children = pending["children"]
    last = folder / children[-1]["name"]
    if fault == "renamed":
        last.rename(folder / "renamed")
    elif fault == "replaced":
        last.rename(tmp_path / "original")
        last.write_bytes(b"new")
    elif fault == "parent":
        pending["parent_path"] = "."
    elif fault == "escape":
        children[-1]["name"] = "../retained"
    elif fault == "duplicate":
        children[-1] = children[0]
    elif fault == "truncated":
        children.pop()
    elif fault == "unknown_version":
        pending["version"] = 3
    manager.store.update_intent(scope.key, intent.operation_id, intent.attempt, pending=pending)
    remaining = set(folder.iterdir())
    reopened = WorkspaceManager(manager.workspaces_root)
    service = WorkspaceRecoveryService(reopened, None)
    try:
        if fault == "timeout":
            ticks = iter((0, 6))
            monkeypatch.setattr(
                intent_reconciliation, "time", SimpleNamespace(monotonic=lambda: next(ticks, 6))
            )
        service.reconcile_cleanup("A")
        (case,) = cleanup_cases(reopened)
        assert case.can_retry_cleanup is (fault == "none")
        if fault != "none":
            assert reopened.store.pending_intents(scope.key) == (intent,)
            with pytest.raises(WorkspaceConflict, match="workspace_cleanup_unverified"):
                resolve_cleanup(
                    reopened, case.case_id, action="retry_cleanup", session_exists=lambda _: False
                )
        assert set(folder.iterdir()) == remaining and outside.read_bytes() == b"retained"
    finally:
        service.close()


def test_escaped_names_split_into_smaller_durable_groups_before_disposition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces")
    scope = manager.ensure(manager.plan("A"))
    for i in range(65):
        (scope.path / (str(i) + "项目" * 10)).touch()
    monkeypatch.setattr("agent.session_workspaces.manager.MAX_INTENT_BYTES", 4096)
    dispose = safe_cleanup._dispose
    offsets: set[int] = set()

    def verify_receipt(item: native.PinnedObject) -> None:
        (intent,) = manager.store.pending_intents(scope.key)
        assert len(json.dumps(intent.data)) <= 4096
        pending = intent.data["pending"]
        if "children" in pending:
            offsets.add(intent.data["removed_count"])
            assert item.path.name in {row["name"] for row in pending["children"]}
        dispose(item)

    monkeypatch.setattr(safe_cleanup, "_dispose", verify_receipt)
    with manager.deleting_session("A", session_exists=lambda: False):
        pass
    assert len(offsets) > 1
    status = manager.store.cleanup_status(scope.key)
    assert status and status["status"] == "complete" and status["removed_count"] == 66
    assert not scope.path.exists()
