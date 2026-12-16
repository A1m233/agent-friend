"""Physical reclamation tests use only a newly bound test-session directory."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from agent.session_workspaces import native, safe_cleanup
from agent.session_workspaces.types import RootBinding

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows handle disposition")


def _workspace(tmp_path: Path) -> tuple[Path, RootBinding]:
    root = tmp_path / "command-workspaces" / ("session-" + "e" * 64)
    root.mkdir(parents=True)
    with native.pin_root(root) as item:
        return root, item.binding


def test_readonly_copy_is_removed_only_inside_the_bound_session(tmp_path: Path) -> None:
    root, binding = _workspace(tmp_path)
    source = tmp_path / "original"
    source.write_bytes(b"original asset")
    destination = root / "inputs" / "ref" / "copy"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(source.read_bytes())
    destination.chmod(stat.S_IREAD)
    result = safe_cleanup.remove_workspace(root, binding)
    assert result.failure is None
    assert result.status == "complete" and result.removed_count == 4
    assert [obj.relative_path for obj in result.removed] == [
        "inputs/ref/copy",
        "inputs/ref",
        "inputs",
        ".",
    ]
    assert result.removed[-1].binding == binding and result.pending is None
    assert not root.exists() and source.read_bytes() == b"original asset"
    assert safe_cleanup.remove_workspace(root, binding).status == "absent"


def test_root_replacement_preserved(tmp_path: Path) -> None:
    root, original = _workspace(tmp_path)
    moved = root.with_name("old")
    root.rename(moved)
    root.mkdir()
    (root / "replacement").touch()
    result = safe_cleanup.remove_workspace(root, original)
    assert result.status == "failed" and result.removed_count == 0
    assert result.failure and result.failure.code == "workspace_object_changed"
    assert (root / "replacement").exists() and moved.is_dir()


def test_root_cannot_inherit_a_new_parent_after_logical_deletion(tmp_path: Path) -> None:
    root, binding = _workspace(tmp_path)
    (root / "keep").touch()
    with native.pin_root(root.parent) as parent:
        original = parent.binding
    old = tmp_path / "old"
    root.parent.rename(old)
    root.parent.mkdir()
    (old / root.name).rename(root)
    result = safe_cleanup.remove_workspace(root, binding, expected_parent=original)
    assert result.status == "failed" and result.removed_count == 0
    assert result.failure and result.failure.code == "workspace_object_changed"
    assert (root / "keep").is_file()


def test_entire_tree_validated_before_removing_safe_siblings(tmp_path: Path) -> None:
    root, binding = _workspace(tmp_path)
    (root / "normal").touch()
    (root / "dir").mkdir()
    outside = tmp_path / "other_asset"
    outside.write_bytes(b"unchanged")
    os.link(outside, root / "dir" / "linked")
    result = safe_cleanup.remove_workspace(root, binding)
    assert result.status == "failed" and result.removed_count == 0 and result.pending is None
    assert result.failure and result.failure.relative_path == "dir/linked"
    assert result.failure.code == "workspace_unsafe_object"
    assert (root / "normal").exists() and outside.read_bytes() == b"unchanged"


def test_existing_file_handle_blocks_cleanup_before_removal(tmp_path: Path) -> None:
    root, binding = _workspace(tmp_path)
    locked = root / "locked"
    locked.write_bytes(b"in use")
    (root / "spare").touch()
    with locked.open("rb"):
        result = safe_cleanup.remove_workspace(root, binding)
    assert result.status == "failed" and result.removed_count == 0
    assert result.failure and result.failure.winerror == 32
    assert (root / "spare").exists() and locked.read_bytes() == b"in use"


@pytest.mark.parametrize("denied", ["RD", "S"])
def test_deletion_does_not_require_reading_file_content(tmp_path: Path, denied: str) -> None:
    root, binding = _workspace(tmp_path)
    subject = root / "metadata-only"
    subject.write_bytes(b"not needed for cleanup")
    sid = native.current_identity().sid
    # A file only needs DELETE and attributes for reclamation. Neither content
    # reads nor the directory enumerator's SYNCHRONIZE access is required.
    subprocess.run(
        [
            str(Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe"),
            str(subject),
            "/deny",
            f"*{sid}:({denied})",
        ],
        capture_output=True,
        check=True,
        timeout=5,
    )
    with pytest.raises(PermissionError):
        subject.read_bytes()
    assert safe_cleanup.remove_workspace(root, binding).status == "complete"


def test_repeated_private_directory_count_and_cleanup(tmp_path: Path) -> None:
    actor = native.current_identity()
    if actor.elevated:
        pytest.skip("ordinary user required")
    retained = tmp_path / "outside"
    retained.write_bytes(b"retained")
    for _ in range(32):
        root, binding = _workspace(tmp_path)
        private = root / "private"
        private.mkdir(mode=0o700)
        (private / "body.bin").write_bytes(b"fixture")
        with native.pin_root(root, expected=binding) as parent:
            with native.pin_relative(parent, "private", directory=True, access="maintain") as item:
                for changed in (True, False):
                    assert (
                        native.grant_host_access(
                            item,
                            expected=item.binding,
                            original_actor_sid=actor.sid,
                            host_sid=actor.sid,
                            capability="count",
                        )
                        is changed
                    )
            with native.pin_relative(parent, "private", directory=True, access="list") as item:
                rows = list(native.directory_entries(item, lambda: None))
                assert [(name, directory) for name, directory, _ in rows] == [("body.bin", False)]
        result = safe_cleanup.remove_workspace(root, binding)
        assert result.status == "complete" and result.removed_count == 3
        assert result.pending is None and result.failure is None and not root.exists()
    assert retained.read_bytes() == b"retained"


def test_directory_link_refused_without_touching_its_target(tmp_path: Path) -> None:
    root, binding = _workspace(tmp_path)
    outside = tmp_path / "other"
    outside.mkdir()
    (outside / "retained").touch()
    (root / "sibling").touch()
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except OSError as error:
        if error.winerror == 1314:
            pytest.skip("OS disabled unprivileged symlink creation")
        raise
    result = safe_cleanup.remove_workspace(root, binding)
    assert result.status == "failed" and result.removed_count == 0
    assert result.failure and result.failure.code == "workspace_unsafe_object"
    assert (root / "sibling").exists() and (root / "link").is_symlink()
    assert (outside / "retained").exists()


def test_partial_removal_can_resume_against_original_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, binding = _workspace(tmp_path)
    for name in ("first", "second", "third"):
        (root / name).touch()
    calls = 0
    dispose = safe_cleanup._dispose

    def interrupted(item: native.PinnedObject) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise PermissionError("injected interruption")
        dispose(item)

    with monkeypatch.context() as patch:
        patch.setattr(safe_cleanup, "_dispose", interrupted)
        result = safe_cleanup.remove_workspace(root, binding)
    assert result.status == "partial" and result.removed_count == 1
    assert result.failure and result.failure.relative_path != "."
    assert not (root / result.removed[0].relative_path).exists()
    assert root.is_dir() and len(list(root.iterdir())) == 2
    retry = safe_cleanup.remove_workspace(root, binding)
    assert retry.status == "complete" and retry.removed_count == 3


def test_command_resource_preflight_budget_cannot_delete_first_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "temp"
    root.mkdir()
    with native.pin_root(root) as item, native.pin_root(tmp_path) as parent:
        binding, parent_binding = item.binding, parent.binding
    (root / "a").touch()
    (root / "b").touch()
    monkeypatch.setattr(safe_cleanup, "MAX_ENTRIES", 2)
    result = safe_cleanup.remove_command_resource(root, binding, parent=parent_binding)
    assert result.status == "failed" and result.removed_count == 0
    assert result.failure and result.failure.code == "workspace_cleanup_limit"
    assert sorted(p.name for p in root.iterdir()) == ["a", "b"]


def test_large_workspace_reclaims_all_batches_and_pins_parent_until_done(tmp_path: Path) -> None:
    root, binding = _workspace(tmp_path)
    nested = root / "nested"
    nested.mkdir()
    for index in range(4096):
        (nested / str(index)).touch()
    (root / "another").mkdir()
    (root / "another" / "file").touch()
    observed: list[str] = []

    def record_pending(pending: dict[str, object], removed: int) -> bool:
        assert removed == len(observed)
        if removed == 0:
            with pytest.raises(OSError):
                root.rename(tmp_path / "moved")
        if pending.get("version") == 2:
            children = pending["children"]
            assert isinstance(children, list) and len(children) <= 64
            parent = Path(str(pending["parent_path"]))
            observed.extend((parent / row["name"]).as_posix() for row in children)
        else:
            observed.append(str(pending["path"]))
        return True

    result = safe_cleanup.remove_workspace(root, binding, record_pending=record_pending)
    assert result.status == "complete" and result.removed_count == 4100
    assert len(set(observed)) == 4100 and observed[-1] == "."
    assert observed.index("nested") > max(
        i for i, name in enumerate(observed) if name.startswith("nested/")
    )
    assert observed.index("another") > observed.index("another/file")
    assert not root.exists()
