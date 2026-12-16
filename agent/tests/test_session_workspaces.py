from __future__ import annotations

import multiprocessing
from collections.abc import Iterator
from multiprocessing.synchronize import Event
from pathlib import Path

import pytest
from agent.session_workspaces.coordination import WorkspaceConflict, WorkspaceStore
from agent.session_workspaces.types import RootBinding

BINDING = RootBinding(123, "01" * 16)
REPLACEMENT = RootBinding(123, "02" * 16)


def test_unknown_resource_blocks_maintenance_after_reopen_but_other_session_is_independent(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "host"
    first = WorkspaceStore(directory)
    first.begin_use("s", BINDING, "p", domain="host", roots=["out/images", "inputs"])
    first.finish_use("s", BINDING, "p", resource_state="unverified")
    second = WorkspaceStore(directory)
    assert second.snapshot("s", BINDING).uses[0].roots == ("inputs", "out/images")
    with pytest.raises(WorkspaceConflict, match="workspace_in_use"):
        second.begin_maintenance("s", BINDING, "m", kind="maintenance")
    second.begin_maintenance("other", REPLACEMENT, "independent", kind="maintenance")
    with pytest.raises(WorkspaceConflict, match="workspace_root_changed"):
        second.begin_maintenance("s", REPLACEMENT, "m", kind="cleanup")
    first.finish_use("s", BINDING, "p", resource_state="closed")
    second.begin_maintenance("s", BINDING, "m", kind="maintenance")
    with pytest.raises(WorkspaceConflict, match="workspace_maintenance_pending"):
        first.begin_use("s", BINDING, "new", domain="sandbox", roots=["."])


def test_partial_cleanup_is_durable_and_late_completion_cannot_settle_new_attempt(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "state"
    store = WorkspaceStore(directory)
    receipt = store.begin_maintenance("user-session", BINDING, "delete", kind="cleanup")
    reopened = WorkspaceStore(directory)
    (pending,) = reopened.pending_cleanups()
    assert pending.session_id == "user-session" and pending.binding == BINDING
    assert pending.receipt == receipt
    with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
        reopened.begin_maintenance("user-session", BINDING, "delete", kind="cleanup")
    store.finish_maintenance(
        "user-session",
        BINDING,
        "delete",
        attempt=receipt.attempt,
        status="partial",
        error="access_denied",
    )
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
        reopened.begin_use("user-session", BINDING, "p", domain="host", roots=["."])
    retry = reopened.begin_maintenance("user-session", BINDING, "delete", kind="cleanup")
    assert retry.first_error == "access_denied"
    with pytest.raises(WorkspaceConflict, match="workspace_maintenance_changed"):
        store.finish_maintenance(
            "user-session", BINDING, "delete", attempt=receipt.attempt, status="verified"
        )
    reopened.finish_maintenance(
        "user-session", BINDING, "delete", attempt=retry.attempt, status="verified"
    )
    assert not store.pending_cleanups()
    with pytest.raises(WorkspaceConflict, match="workspace_cleanup_recorded"):
        store.begin_maintenance("user-session", BINDING, "again", kind="cleanup")


def hold_publication(directory: Path, ready: Event, release: Event) -> None:
    with WorkspaceStore(directory).materialization("shared", BINDING):
        ready.set()
        if not release.wait(60):
            raise TimeoutError("parent did not release the workspace publication")


@pytest.fixture
def publisher(tmp_path: Path) -> Iterator[WorkspaceStore]:
    directory = tmp_path / "state"
    ctx = multiprocessing.get_context("spawn")
    store = WorkspaceStore(directory, timeout_seconds=0.15)
    ready = ctx.Event()
    release = ctx.Event()
    process = ctx.Process(target=hold_publication, args=(directory, ready, release))
    process.start()
    try:
        assert ready.wait(60), f"workspace writer did not start (exit={process.exitcode})"
        yield store
    finally:
        release.set()
        process.join(15)
        if process.is_alive():
            process.terminate()
            process.join(5)
        assert process.exitcode == 0


def test_publication_excludes_same_root_maintenance_across_processes(
    publisher: WorkspaceStore,
) -> None:
    with pytest.raises(WorkspaceConflict, match="workspace_busy"):
        publisher.begin_maintenance("shared", BINDING, "cleanup", kind="cleanup")
    publisher.begin_use("other", REPLACEMENT, "p", domain="host", roots=["."])


@pytest.mark.parametrize(
    "bad_root", ["../other", "C:/Users/foo", "/home/foo", "a/../../b", ".. /a", "NUL"]
)
def test_registry_does_not_persist_out_of_scope_roots(tmp_path: Path, bad_root: str) -> None:
    store = WorkspaceStore(tmp_path / "state")
    with pytest.raises(ValueError, match="workspace-relative"):
        store.begin_use("s", BINDING, "write", domain="sandbox", roots=[bad_root])
    assert not store.snapshot("s", BINDING).uses


def test_maintenance_prevents_writer_registration_and_preserves_original_use(
    tmp_path: Path,
) -> None:
    store = WorkspaceStore(tmp_path / "state")
    store.begin_use("s", BINDING, "p", domain="host", roots=["."])
    with pytest.raises(WorkspaceConflict, match="workspace_use_already_registered"):
        store.begin_use("s", BINDING, "p", domain="host", roots=["other"])
    assert store.snapshot("s", BINDING).uses[0].roots == (".",)
    store.finish_use("s", BINDING, "p", resource_state="closed")
    store.begin_maintenance("s", BINDING, "repair", kind="maintenance")
    with pytest.raises(WorkspaceConflict, match="workspace_maintenance_pending"):
        store.begin_use("s", BINDING, "p", domain="host", roots=["."])
    assert not store.snapshot("s", BINDING).uses


def test_unbounded_host_admission_and_maintenance_are_mutually_exclusive(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    state = tmp_path / "state"
    host = WorkspaceStore(state)
    maintenance = WorkspaceStore(state)
    ready = Barrier(2, timeout=10)

    def admit(domain: str) -> str:
        ready.wait()
        try:
            if domain == "host":
                host.begin_host_use("p")
            else:
                maintenance.begin_maintenance("s", BINDING, "fix", kind="maintenance")
        except WorkspaceConflict as exc:
            return exc.code
        return domain

    with ThreadPoolExecutor(max_workers=2) as workers:
        observed = set(workers.map(admit, ("host", "repair")))
    assert observed in (
        {"host", "workspace_unbounded_host_in_use"},
        {"repair", "workspace_maintenance_in_progress"},
    )


def test_unbounded_unknown_survives_restart_and_only_blocks_exclusive_maintenance(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    store = WorkspaceStore(state)
    store.begin_host_use("unrestricted")
    store.finish_host_use("unrestricted", resource_state="unverified")
    peer = WorkspaceStore(state)
    (record,) = peer.unbounded_host_uses()
    assert (record.operation_id, record.resource_state) == ("unrestricted", "unverified")
    peer.begin_use("independent", BINDING, "scoped", domain="sandbox", roots=["."])
    with pytest.raises(WorkspaceConflict, match="workspace_unbounded_host_in_use"):
        peer.begin_absent_cleanup("empty", "del", lambda: None)
    with pytest.raises(WorkspaceConflict, match="workspace_unbounded_host_in_use"):
        peer.begin_maintenance("other", REPLACEMENT, "fix", kind="maintenance")
    peer.finish_host_use("unrestricted", resource_state="closed")
    peer.begin_absent_cleanup("empty", "del", lambda: None)
    with pytest.raises(WorkspaceConflict, match="workspace_maintenance_in_progress"):
        store.begin_host_use("later")
    peer.finish_absent_cleanup("empty", "del", outcome="absent")
    store.begin_host_use("later")
    store.finish_host_use("later", resource_state="not_created")
    assert not peer.unbounded_host_uses()
