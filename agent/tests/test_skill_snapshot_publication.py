"""Verify publication and cleanup ownership using only temporary Skill packages."""

from __future__ import annotations

import errno
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from agent.command_runtime import CommandRuntime, skill_snapshot
from agent.command_runtime.resource_directory import ResourceDirectory
from agent.command_runtime.tools import ExecCommandTool
from agent.tool_runtime import ToolRunContext
from agent.tool_runtime.control import ToolInvocationCancelled, ToolInvocationControl

from .test_command_runtime import _activation


def _prepare(tmp_path: Path, context: ToolRunContext, **kwargs: Any) -> Any:
    package = tmp_path / "source"
    package.mkdir()
    (package / "entry.py").write_bytes(b"# original")
    return skill_snapshot.prepare_skill_snapshot(
        context,
        _activation(package),
        entry="entry.py",
        execution_root=tmp_path / "skills",
        **kwargs,
    )


def _denial(code: int = 5) -> OSError:
    exc = PermissionError(errno.EACCES, "synthetic access denial")
    exc.winerror = code
    return exc


@pytest.mark.skipif(sys.platform != "win32", reason="Windows publication retry")
@pytest.mark.parametrize("code", [5, 32, 33])
def test_retry_publishes_the_original_complete_snapshot_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    context = ToolRunContext.create("")
    rename = Path.rename
    attempts: list[tuple[Path, Path, int]] = []

    def deny_once(path: Path, target: Path) -> Path:
        attempts.append((path, target, path.lstat().st_ino))
        if len(attempts) == 1:
            raise _denial(code)
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", deny_once)
    snapshot = _prepare(tmp_path, context)
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert snapshot.entry_path.read_bytes() == b"# original"
    assert snapshot.snapshot_root.lstat().st_ino == attempts[0][2]
    context.close_commands()
    assert not list((tmp_path / "skills").iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows publication retry")
@pytest.mark.parametrize(("code", "expected"), [(5, 4), (112, 1)])
def test_persistent_denial_is_bounded_and_non_transient_errors_stop_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, expected: int
) -> None:
    attempts = 0
    context = ToolRunContext.create("")

    def deny(path: Path, target: Path) -> Path:
        nonlocal attempts
        attempts += 1
        raise _denial(code)

    monkeypatch.setattr(Path, "rename", deny)
    with pytest.raises(PermissionError) as denied:
        _prepare(tmp_path, context)
    assert denied.value.winerror == code and attempts == expected
    assert not list((tmp_path / "skills").iterdir())


@pytest.mark.parametrize("replace", ["staging", "parent", "source", "destination"])
def test_publication_does_not_use_or_delete_a_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace: str
) -> None:
    context = ToolRunContext.create("")
    encountered: list[Path] = []
    rename = Path.rename

    def substitute(path: Path, target: Path) -> Path:
        unexpected = {
            "parent": path.parent,
            "source": tmp_path / "source",
            "staging": path,
            "destination": target,
        }[replace]
        encountered.append(unexpected)
        if len(encountered) > 1:
            pytest.fail("a replacement reached the publication step")
        if replace != "destination":
            rename(unexpected, tmp_path / "original")
        unexpected.mkdir()
        (unexpected / "preserve").write_bytes(b"foreign")
        raise _denial()

    monkeypatch.setattr(Path, "rename", substitute)
    with pytest.raises(OSError):
        _prepare(tmp_path, context)
    context.close_commands()
    (preserved,) = encountered
    assert (preserved / "preserve").read_bytes() == b"foreign"


def test_cleanup_does_not_delete_a_reused_snapshot_name(tmp_path: Path) -> None:
    context = ToolRunContext.create("")
    snapshot = _prepare(tmp_path, context)
    root = snapshot.snapshot_root
    root.rename(tmp_path / "old")
    root.mkdir()
    (root / "preserve").write_bytes(b"foreign")
    context.close_commands()
    assert (root / "preserve").read_bytes() == b"foreign"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows publication retry")
def test_cancellation_while_publication_is_blocked_never_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = ToolRunContext.create("")
    control = ToolInvocationControl()
    attempts = 0

    def cancel(path: Path, target: Path) -> Path:
        nonlocal attempts
        attempts += 1
        control.cancel("user stopped")
        raise _denial()

    monkeypatch.setattr(Path, "rename", cancel)
    with pytest.raises(ToolInvocationCancelled):
        _prepare(tmp_path, context, check_cancelled=control.check_cancelled)
    assert attempts == 1 and not list((tmp_path / "skills").iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows publication retry")
def test_elapsed_publication_window_prevents_dispatch_after_a_late_wakeup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0
    clock = SimpleNamespace(now=0.0)

    def stall(seconds: float) -> None:
        assert 0 < seconds <= 0.020
        clock.now += 0.360

    def deny(path: Path, target: Path) -> Path:
        nonlocal attempts
        attempts += 1
        raise _denial()

    monkeypatch.setattr(
        skill_snapshot, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=stall)
    )
    monkeypatch.setattr(Path, "rename", deny)
    with pytest.raises(PermissionError):
        _prepare(tmp_path, ToolRunContext.create(""))
    assert attempts == 1


@pytest.mark.parametrize("replacement", ["none", "run", "temp", "skills", "snapshot"])
def test_run_cleanup_keeps_unknown_objects_and_removes_owned_resources(
    tmp_path: Path, replacement: str, caplog: pytest.LogCaptureFixture
) -> None:
    context = ToolRunContext.create("")
    runtime = cast(CommandRuntime, SimpleNamespace(execution_root=tmp_path / "execution"))
    tool = ExecCommandTool(runtime, None, session_workspaces_root=tmp_path / "workspaces")
    temp = tool._run_temp(context, "run")
    (temp / "owned").write_bytes(b"owned")
    run = temp.parent
    package = tmp_path / "source"
    package.mkdir()
    (package / "entry.py").write_bytes(b"# snapshot")
    snapshot = skill_snapshot.prepare_skill_snapshot(
        context, _activation(package), entry="entry.py", execution_root=run / "skills"
    )
    if replacement == "none":
        context.close_commands()
        assert not run.exists()
        return
    changed = {
        "run": run,
        "temp": temp,
        "skills": run / "skills",
        "snapshot": snapshot.snapshot_root,
    }[replacement]
    changed.rename(tmp_path / "moved")
    changed.mkdir()
    (changed / "preserve").write_bytes(b"foreign")
    context.close_commands(reason="cancelled")
    assert (changed / "preserve").read_bytes() == b"foreign"
    assert "command_resource_cleanup_incomplete" in caplog.text
    assert str(changed) not in caplog.text


@pytest.mark.skipif(
    os.name != "posix" or not shutil.rmtree.avoids_symlink_attacks,
    reason="requires native POSIX directory descriptors and fd-based rmtree",
)
@pytest.mark.parametrize("when", ["before_open", "after_identity_check", "before_final_rmdir"])
def test_posix_cleanup_keeps_a_substituted_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    when: str,
) -> None:
    path = tmp_path / "temp"
    path.mkdir()
    (path / "owned").write_bytes(b"owned")
    original = path.stat()
    resource = ResourceDirectory.capture(path)
    moved = tmp_path / "moved"
    swapped = False

    def substitute() -> None:
        nonlocal swapped
        swapped = True
        path.rename(moved)
        path.mkdir()
        if when != "before_final_rmdir":
            (path / "nested").mkdir()
            (path / "nested" / "preserve").write_bytes(b"foreign")

    real_open, real_stat, real_fstat, real_unlink = os.open, os.stat, os.fstat, os.unlink

    def open_at(name: Any, *args: Any, **kwargs: Any) -> int:
        if when == "before_open" and not swapped and name == "temp" and "dir_fd" in kwargs:
            substitute()
        return real_open(name, *args, **kwargs)

    def observe(info: os.stat_result) -> os.stat_result:
        if when == "after_identity_check" and not swapped and os.path.samestat(info, original):
            substitute()
        return info

    def stat_at(*args: Any, **kwargs: Any) -> os.stat_result:
        return observe(real_stat(*args, **kwargs))

    def fstat(fd: int) -> os.stat_result:
        return observe(real_fstat(fd))

    def unlink(name: Any, *args: Any, **kwargs: Any) -> None:
        real_unlink(name, *args, **kwargs)
        if when == "before_final_rmdir" and not swapped and name == "owned":
            substitute()

    # Exercise real rename/open/unlink semantics. The hooks only coordinate
    # the competing writer at the chosen boundary, including the old stat gate.
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", open_at)
        patch.setattr(os, "stat", stat_at)
        patch.setattr(os, "fstat", fstat)
        patch.setattr(os, "unlink", unlink)
        resource.cleanup()
    assert swapped and path.is_dir() and moved.is_dir()
    if when != "before_final_rmdir":
        assert (path / "nested" / "preserve").read_bytes() == b"foreign"
        assert (moved / "owned").read_bytes() == b"owned"
    assert "command_resource_cleanup_incomplete" in caplog.text
