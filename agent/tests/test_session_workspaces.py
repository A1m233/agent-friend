from __future__ import annotations

import multiprocessing
import os
from collections.abc import Iterator
from contextlib import AbstractContextManager
from multiprocessing.synchronize import Event
from pathlib import Path

import pytest
from agent.session_workspaces.coordination import WorkspaceConflict, WorkspaceStore
from agent.session_workspaces.types import RootBinding
from agent.session_workspaces.usage import scan_usage

BINDING = RootBinding(123, "01" * 16)
REPLACEMENT = RootBinding(123, "02" * 16)


def test_usage_counts_replacement_and_preserves_all_three_quota_boundaries(tmp_path: Path) -> None:
    old = tmp_path / "old"
    old.write_bytes(b"12345")
    (tmp_path / "other").write_bytes(b"123")
    within = scan_usage(tmp_path, replacing=old, added_bytes=4, added_files=1, max_bytes=7)
    assert (within.status, within.files, within.bytes) == ("compliant", 2, 7)
    assert scan_usage(tmp_path, max_bytes=7).status == "exceeded"
    assert scan_usage(tmp_path, max_files=1).status == "exceeded"
    assert scan_usage(tmp_path, max_file_bytes=4).status == "exceeded"


def test_exceeded_usage_requires_complete_scan_and_retains_partial_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "oversized").write_bytes(b"12345")
    nested = tmp_path / "private"
    nested.mkdir()
    (nested / "more").write_bytes(b"12")
    usage = scan_usage(tmp_path, max_file_bytes=4)
    assert (usage.status, usage.limit_exceeded, usage.files, usage.bytes) == (
        "exceeded",
        True,
        2,
        7,
    )
    bounded = scan_usage(tmp_path, max_file_bytes=4, max_entries=2)
    assert bounded.status == "unknown" and bounded.limit_exceeded
    assert bounded.failure and bounded.failure.kind == "scan_limit"

    original = os.scandir

    def denied(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        if path == nested:
            raise PermissionError(13, "fixture cannot enumerate this directory")
        return original(path)

    monkeypatch.setattr(os, "scandir", denied)
    incomplete = scan_usage(tmp_path, max_file_bytes=4)
    assert (incomplete.status, incomplete.limit_exceeded, incomplete.files, incomplete.bytes) == (
        "unknown",
        True,
        1,
        5,
    )
    assert incomplete.failure and incomplete.failure.kind == "access_denied"
    assert incomplete.failure.relative_path == "private"


def test_inaccessible_descendant_is_unknown_and_reports_only_relative_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub = tmp_path / "private"
    sub.mkdir()
    original = os.scandir

    def denied(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        if path == sub:
            raise PermissionError(13, "blocked", str(sub))
        return original(path)

    monkeypatch.setattr(os, "scandir", denied)
    result = scan_usage(tmp_path)
    assert result.status == "unknown"
    assert result.failure is not None
    assert (result.failure.kind, result.failure.relative_path, result.failure.errno) == (
        "access_denied",
        "private",
        13,
    )


def test_changed_directory_and_scan_limit_have_distinct_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub = tmp_path / "working"
    sub.mkdir()
    (sub / "data").touch()
    bounded = scan_usage(tmp_path, max_entries=1)
    assert bounded.failure and bounded.failure.kind == "scan_limit"
    original = os.scandir

    def changed(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        if path == sub:
            (sub / "data").unlink()
            sub.rmdir()
        return original(path)

    monkeypatch.setattr(os, "scandir", changed)
    interrupted = scan_usage(tmp_path)
    assert interrupted.status == "unknown"
    assert interrupted.failure and interrupted.failure.kind == "changed"


def test_usage_rejects_hard_link_even_when_replacing(tmp_path: Path) -> None:
    root = tmp_path / "session"
    root.mkdir()
    original = tmp_path / "original"
    original.write_bytes(b"protected")
    link = root / "replace"
    try:
        os.link(original, link)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    result = scan_usage(root, replacing=link, added_bytes=1, added_files=1)
    assert result.status == "unknown"
    assert result.failure and result.failure.kind == "unsafe_path"
    assert original.read_bytes() == b"protected"


def test_usage_rejects_directory_link_at_or_below_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    foreign = tmp_path / "other"
    foreign.mkdir()
    link = root / "link"
    try:
        link.symlink_to(foreign, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    for examined in (root, link):
        result = scan_usage(examined)
        assert result.status == "unknown"
        assert result.failure and result.failure.kind == "unsafe_path"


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


def test_admission_checks_scope_before_scan_and_does_not_record_failed_scan(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path / "state")
    calls = []

    def denied() -> None:
        calls.append("checked")
        raise PermissionError("denied")

    with pytest.raises(PermissionError):
        store.begin_use("s", BINDING, "p", domain="host", roots=["."], check=denied)
    assert calls == ["checked"] and not store.snapshot("s", BINDING).uses
    store.begin_maintenance("s", BINDING, "repair", kind="maintenance")
    with pytest.raises(WorkspaceConflict, match="workspace_maintenance_pending"):
        store.begin_use("s", BINDING, "p", domain="host", roots=["."], check=denied)
    assert calls == ["checked"]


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
