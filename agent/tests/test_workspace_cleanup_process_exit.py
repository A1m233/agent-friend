"""Exercise deletion recovery after OS handle release, without Python stack unwinding."""

from __future__ import annotations

import multiprocessing
import os
from collections.abc import Callable
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest
from agent.session_workspaces import native, safe_cleanup
from agent.session_workspaces.cleanup_resolution import cleanup_cases
from agent.session_workspaces.coordination import WorkspaceConflict
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.sessions import JsonlSessionStore, Session, SessionManager

_EXIT_AT = {"before_logical": 71, "after_logical": 72, "after_disposition": 73}
_ASSETS = {"first": b"first asset", "second": b"second asset"}


def _spawn(target: Callable[[Path, str], None], root: Path, stage: str, expected: int) -> None:
    child = multiprocessing.get_context("spawn").Process(target=target, args=(root, stage))
    child.start()
    try:
        child.join(60)
        assert child.exitcode == expected, (target.__name__, stage, child.exitcode)
    finally:
        if child.is_alive():
            child.terminate()
            child.join(10)
        child.close()


def _crash(root: Path, stage: str) -> None:
    store = JsonlSessionStore(root / "sessions")
    workspaces = WorkspaceManager(root / "workspaces")
    manager = SessionManager(store, workspace_manager=workspaces)
    delete = store.delete
    dispose = safe_cleanup._dispose

    def logical(sid: str) -> None:
        assert sid == "A"
        if stage == "before_logical":
            os._exit(_EXIT_AT[stage])
        delete(sid)
        if stage == "after_logical":
            os._exit(_EXIT_AT[stage])

    def physical(item: native.PinnedObject) -> None:
        assert stage == "after_disposition" and not item.directory
        dispose(item)
        os._exit(_EXIT_AT[stage])

    with patch.object(store, "delete", logical), patch.object(safe_cleanup, "_dispose", physical):
        manager.delete("A")
    raise AssertionError("the requested crash point was never reached")


def _assets(path: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in path.iterdir()}


def _write_next(workspaces: WorkspaceManager, sid: str) -> None:
    scope = workspaces.ensure(workspaces.plan(sid))
    with workspaces.materialization(scope):
        (scope.path / "next").write_bytes(b"ok")


def _recover(root: Path, stage: str) -> None:
    workspaces = WorkspaceManager(root / "workspaces")
    store = JsonlSessionStore(root / "sessions")
    plan = workspaces.plan("A")
    remaining = _assets(plan.path)
    recovery = WorkspaceRecoveryService(workspaces, None)
    manager = SessionManager(store, workspace_manager=workspaces, workspace_recovery=recovery)
    try:
        with (
            patch.object(store, "delete", side_effect=AssertionError("logical replay")) as logical,
            patch.object(
                workspaces, "_remove_workspace", side_effect=AssertionError("physical replay")
            ) as physical,
        ):
            # Each public status request reconciles the retained intent.
            first = manager.workspace_cleanup_status("A")
            (case,) = cleanup_cases(workspaces)
            assert manager.workspace_cleanup_status("A") == first
            assert cleanup_cases(workspaces) == (case,)
            assert case.session_id == "A" and first["resources_settled"] is True
            assert not workspaces.store.pending_intents()
            if stage == "after_disposition":
                assert first["status"] == "partial" and first["removed_count"] is None
            else:
                assert first["error"] == "session_delete_unconfirmed"
            assert _assets(plan.path) == remaining
            with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
                workspaces.preflight(plan)
            _write_next(workspaces, "B")
            logical.assert_not_called()
            physical.assert_not_called()

        retain = stage == "before_logical"
        action: Literal["retain", "retry_cleanup"] = "retain" if retain else "retry_cleanup"
        assert store.exists("A") == retain
        result = manager.resolve_workspace_cleanup("A", case.case_id, action=action)
        assert result["status"] == ("retained" if retain else "complete")
        assert not result["reconciliation_required"] and not cleanup_cases(workspaces)
        with pytest.raises(WorkspaceConflict, match="workspace_maintenance_changed"):
            manager.resolve_workspace_cleanup("A", case.case_id, action=action)
        if retain:
            _write_next(workspaces, "A")
    finally:
        manager.close()
        recovery.close()


@pytest.mark.parametrize(
    "stage",
    [
        "before_logical",
        "after_logical",
        pytest.param(
            "after_disposition",
            marks=pytest.mark.skipif(os.name != "nt", reason="Win32 disposition"),
        ),
    ],
)
def test_cleanup_survives_abrupt_process_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    workspaces = WorkspaceManager(tmp_path / "workspaces")
    store = JsonlSessionStore(tmp_path / "sessions")
    for sid in ("A", "B"):
        store.create(Session.new(session_id=sid, title=sid, persona="default", model="fixture"))
        scope = workspaces.ensure(workspaces.plan(sid))
        for name, data in _ASSETS.items():
            (scope.path / name).write_bytes(data)
    original = {sid: store.load(sid).events[0].uuid for sid in ("A", "B")}
    path = workspaces.plan("A").path

    _spawn(_crash, tmp_path, stage, _EXIT_AT[stage])
    (intent,) = workspaces.store.pending_intents()
    assert intent.data["session_id"] == "A"
    assert store.exists("A") == (stage == "before_logical")
    expected = _ASSETS.copy()
    if stage == "after_disposition":
        assert intent.data["phase"] == "physical"
        del expected[intent.data["pending"]["path"]]
    else:
        assert intent.data["phase"] == "logical"
    assert _assets(path) == expected
    _spawn(_recover, tmp_path, stage, 0)

    reopened = WorkspaceManager(tmp_path / "workspaces")
    sessions = JsonlSessionStore(tmp_path / "sessions")
    manager = SessionManager(sessions, workspace_manager=reopened)
    try:
        assert not cleanup_cases(reopened) and not reopened.store.pending_intents()
        if stage == "before_logical":
            assert manager.workspace_cleanup_status("A")["status"] == "retained"
            assert sessions.load("A").events[0].uuid == original["A"]
            assert _assets(path) == {**_ASSETS, "next": b"ok"}
            manager.delete("A")  # A new explicit deletion after retention still works.
        assert manager.workspace_cleanup_status("A")["status"] == "complete"
        assert not sessions.exists("A") and not path.exists()
        assert sessions.load("B").events[0].uuid == original["B"]
        assert _assets(reopened.plan("B").path) == {**_ASSETS, "next": b"ok"}
    finally:
        manager.close()
