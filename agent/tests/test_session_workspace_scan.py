"""Regression checks for bounded, complete workspace accounting."""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from agent.session_workspaces import usage
from agent.session_workspaces.manager import WorkspaceManager, WorkspaceUnavailable


def _with(info: os.stat_result, **changes: int) -> os.stat_result:
    fields = {
        name: getattr(info, name, 0)
        for name in (
            "st_dev",
            "st_ino",
            "st_mode",
            "st_nlink",
            "st_size",
            "st_mtime_ns",
            "st_file_attributes",
        )
    }
    fields.update(changes)
    return cast(os.stat_result, SimpleNamespace(**fields))


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("transition", [2, 3], ids=["before_walk", "final_check"])
def test_directory_allocation_changes_do_not_require_a_second_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool, transition: int
) -> None:
    child = tmp_path / "child"
    child.mkdir()
    (child / "data").write_bytes(b"abc")
    target = child if nested else tmp_path
    lstat = Path.lstat
    reads = 0

    def allocation(path: Path) -> os.stat_result:
        nonlocal reads
        info = lstat(path)
        if path != target:
            return info
        reads += 1
        return _with(info, st_size=4096 if reads >= transition else 0)

    monkeypatch.setattr(Path, "lstat", allocation)
    # Four transition points x 25 observations each.
    for _ in range(25):
        reads = 0
        result = usage.scan_usage(tmp_path, max_bytes=3)
        assert (result.status, result.files, result.bytes) == ("compliant", 1, 3)
        assert reads == 3


def test_healthy_workspaces_are_stable_across_one_hundred_complete_scans(tmp_path: Path) -> None:
    for count in range(1, 11):
        root = tmp_path / str(count)
        child = root / "child"
        child.mkdir(parents=True)
        for index in range(count):
            (child / str(index)).write_bytes(b"abc")
        for _ in range(10):
            result = usage.scan_usage(root)
            assert (result.status, result.files, result.bytes) == ("compliant", count, count * 3)


def test_scan_depth_budget_is_distinct_from_quota(tmp_path: Path) -> None:
    nested = tmp_path / "child" / "grandchild"
    nested.mkdir(parents=True)
    (nested / "data").write_bytes(b"abc")
    result = usage.scan_usage(tmp_path, max_depth=1)
    assert result.status == "unknown" and result.failure and result.failure.kind == "scan_limit"
    assert not result.limit_exceeded
    assert usage.scan_usage(tmp_path, max_depth=2, max_bytes=2).status == "exceeded"


@pytest.mark.parametrize("kind", ["file_size", "file_time", "directory_time"])
def test_continuous_mutation_never_passes_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    data = tmp_path / "data"
    data.write_bytes(b"abc")
    target = tmp_path if kind == "directory_time" else data
    lstat = Path.lstat
    reads = 0

    def mutate(path: Path) -> os.stat_result:
        nonlocal reads
        info = lstat(path)
        if path != target:
            return info
        reads += 1
        if kind == "file_size":
            return _with(info, st_size=info.st_size + reads)
        return _with(info, st_mtime_ns=info.st_mtime_ns + reads)

    monkeypatch.setattr(Path, "lstat", mutate)
    result = usage.scan_usage(tmp_path)
    assert result.status == "unknown" and result.failure and result.failure.kind == "changed"
    assert reads == 6


def test_file_growth_is_recounted_even_when_mtime_is_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    data.write_bytes(b"a")
    old = tmp_path / "replaced"
    old.write_bytes(b"not counted")
    lstat = Path.lstat
    reads = 0

    def grow(path: Path) -> os.stat_result:
        nonlocal reads
        if path == data:
            reads += 1
            if reads == 2:
                original = lstat(data)
                data.write_bytes(b"abc")
                os.utime(data, ns=(original.st_atime_ns, original.st_mtime_ns))
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", grow)
    result = usage.scan_usage(tmp_path, added_files=1, added_bytes=2, replacing=old, max_bytes=4)
    assert (result.status, result.files, result.bytes) == ("exceeded", 2, 5)
    assert reads == 4


@pytest.mark.parametrize("when", ["before_walk", "between_attempts"])
def test_replaced_root_is_never_accepted_as_the_retry_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    original = root / "data"
    original.write_bytes(b"abc")
    lstat = Path.lstat
    reads = 0

    def swap(path: Path) -> os.stat_result:
        nonlocal reads
        if path == root:
            reads += 1
            if reads == 2 and when == "between_attempts":
                info = lstat(path)
                return _with(info, st_mtime_ns=info.st_mtime_ns + 1)
            if reads == (2 if when == "before_walk" else 3):
                root.rename(tmp_path / "previous")
                root.mkdir()
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", swap)
    result = usage.scan_usage(root)
    assert result.status == "unknown" and result.failure and result.failure.kind == "changed"
    assert (tmp_path / "previous" / "data").read_bytes() == b"abc"


@pytest.mark.parametrize("target_kind", ["parent", "root", "directory", "file"])
def test_reparse_attribute_is_rechecked_before_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_kind: str
) -> None:
    root = tmp_path / "root"
    child = root / "child"
    child.mkdir(parents=True)
    data = child / "data"
    data.touch()
    target = {"parent": tmp_path, "root": root, "directory": child, "file": data}[target_kind]
    lstat = Path.lstat
    reads = 0

    def redirect(path: Path) -> os.stat_result:
        nonlocal reads
        info = lstat(path)
        if path == target:
            reads += 1
            if reads == (1 if target_kind == "parent" else 2):
                return _with(info, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return info

    monkeypatch.setattr(Path, "lstat", redirect)
    result = usage.scan_usage(root)
    assert result.status == "unknown" and result.failure and result.failure.kind == "unsafe_path"


@pytest.mark.parametrize("code,reason", [(errno.EACCES, "access_denied"), (errno.EIO, "io_error")])
def test_non_transient_errors_are_not_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, reason: str
) -> None:
    data = tmp_path / "data"
    data.touch()
    lstat = Path.lstat
    reads = 0

    def fail(path: Path) -> os.stat_result:
        nonlocal reads
        if path == data:
            reads += 1
            raise OSError(code, "injected failure")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", fail)
    result = usage.scan_usage(tmp_path)
    assert result.status == "unknown" and result.failure and result.failure.kind == reason
    assert reads == 1


def test_attempts_share_one_deadline_and_reject_late_final_observations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    data.touch()
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(usage, "time", SimpleNamespace(monotonic=lambda: clock.now))
    lstat = Path.lstat
    reads = 0

    def slow(path: Path) -> os.stat_result:
        nonlocal reads
        info = lstat(path)
        if path == data:
            reads += 1
            if reads % 2 == 0:
                clock.now += 6
                if reads == 2:
                    return _with(info, st_size=1)
        return info

    monkeypatch.setattr(Path, "lstat", slow)
    result = usage.scan_usage(tmp_path, timeout_seconds=10)
    assert result.status == "unknown" and result.failure and result.failure.kind == "scan_limit"
    assert reads == 4


def test_shared_budget_spans_plan_materialization_and_registration_but_not_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = WorkspaceManager(tmp_path / "workspaces", tmp_path / "state")
    scope = manager.ensure(manager.plan("session"))
    data = scope.path / "existing"
    data.touch()
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(usage, "time", SimpleNamespace(monotonic=lambda: clock.now))
    lstat = Path.lstat
    reads = 0

    def slow(path: Path) -> os.stat_result:
        nonlocal reads
        if path == data:
            reads += 1
            clock.now += 1
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", slow)
    budget = usage.ScanBudget(timeout_seconds=8)
    assert manager.preflight(manager.plan("session"), budget=budget).status == "compliant"
    clock.now += 120
    with manager.materialization(scope, budget=budget):
        pass
    assert manager.preflight(scope, budget=budget).status == "compliant"
    with pytest.raises(WorkspaceUnavailable) as blocked:
        manager.use(scope, "process", "sandbox", ["."], budget=budget)
    assert blocked.value.scope == scope
    assert blocked.value.usage.failure and blocked.value.usage.failure.kind == "scan_limit"
    assert not manager.store.snapshot(scope.key, scope.binding).uses
    assert reads == 8
    result = manager.inspect(scope, budget=budget)
    assert result.failure and result.failure.kind == "scan_limit"
    assert reads == 8
    assert manager.preflight(scope).status == "compliant"


def test_local_timeout_cannot_take_a_larger_operations_entire_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(usage, "time", SimpleNamespace(monotonic=lambda: clock.now))
    lstat = Path.lstat

    def slow(path: Path) -> os.stat_result:
        if path == tmp_path:
            clock.now += 1
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", slow)
    budget = usage.ScanBudget(timeout_seconds=10)
    short = usage.scan_usage(tmp_path, timeout_seconds=1, budget=budget)
    assert short.failure and short.failure.kind == "scan_limit"
    assert usage.scan_usage(tmp_path, budget=budget).status == "compliant"
