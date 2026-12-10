"""Capture command-owned temporary directories before publishing or retiring them."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from ..session_workspaces import native, safe_cleanup
from ..session_workspaces.types import RootBinding

logger = logging.getLogger(__name__)


def _posix_directory(info: os.stat_result) -> RootBinding:
    if not stat.S_ISDIR(info.st_mode):
        raise OSError("command_resource_not_directory")
    return RootBinding(info.st_dev, info.st_ino.to_bytes(16, "little").hex())


@dataclass(frozen=True)
class ResourceDirectory:
    path: Path
    parent: RootBinding
    binding: RootBinding

    @classmethod
    def capture(cls, path: Path) -> ResourceDirectory:
        path = path.absolute()
        if sys.platform == "win32":
            try:
                with (
                    native.pin_root(path.parent) as parent,
                    native.pin_relative(parent, path.name, directory=True) as directory,
                ):
                    return cls(path, parent.binding, directory.binding)
            except native.NativeWorkspaceError as exc:
                raise OSError("command_resource_unsafe") from exc
        return cls(path, _posix_directory(path.parent.lstat()), _posix_directory(path.lstat()))

    def verify(self) -> None:
        if self.capture(self.path) != self:
            raise OSError("command_resource_changed")

    def cleanup(self) -> None:
        """Do not hide the original command failure if a resource cannot be removed."""
        try:
            if sys.platform == "win32":
                result = safe_cleanup.remove_command_resource(
                    self.path, self.binding, parent=self.parent
                )
                if result.status in {"complete", "absent"}:
                    return
                reason = result.failure.code if result.failure else "unconfirmed"
            else:
                self._cleanup_posix()
                return
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            reason = "unverified"
        logger.warning("command_resource_cleanup_incomplete reason=%s", reason)

    def _cleanup_posix(self) -> None:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY  # type: ignore[attr-defined]
        parent = os.open(self.path.parent, flags)
        try:
            name = self.path.name
            if _posix_directory(os.fstat(parent)) != self.parent:
                raise OSError("command_resource_changed")

            def verify_name() -> None:
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if _posix_directory(current) != self.binding:
                    raise OSError("command_resource_changed")

            root = os.open(name, flags, dir_fd=parent)
            try:
                if _posix_directory(os.fstat(root)) != self.binding:
                    raise OSError("command_resource_changed")
                if name != "skills" and not name.startswith("run-"):
                    if not shutil.rmtree.avoids_symlink_attacks:
                        raise OSError("command_resource_cleanup_unsupported")
                    verify_name()
                    # Recursing by the root's name would let rmtree open a
                    # replacement after the ownership check above.
                    with os.scandir(root) as children:
                        entries = [(e.name, e.is_dir(follow_symlinks=False)) for e in children]
                    for child, is_directory in entries:
                        if is_directory:
                            shutil.rmtree(child, dir_fd=root)
                        else:
                            os.unlink(child, dir_fd=root)
                # POSIX rmdir still takes a name. Recheck immediately before
                # removing it. An empty replacement can race this last step.
                verify_name()
                os.rmdir(name, dir_fd=parent)
            finally:
                os.close(root)
        finally:
            os.close(parent)
