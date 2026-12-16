"""Discover uploads from durable active history, never from compacted model history."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

from ..attachments import AttachmentError, AttachmentRef, AttachmentStore
from ..command_runtime.workspace import reject_linked_path
from ..session_workspaces.coordination import WorkspaceConflict
from ..session_workspaces.failures import workspace_failure_reason
from ..session_workspaces.manager import WorkspaceManager, WorkspaceUnavailable, _pin_directory
from ..session_workspaces.types import RootBinding
from ..sessions.reading import session_reader
from ..sessions.store import SessionStore
from .errors import workspace_file_code


class SessionFileError(ValueError):
    """Expected, model-visible failure with a stable code."""


@dataclass(frozen=True)
class SessionFile:
    file_ref: str
    source_message_ref: str
    attachment: AttachmentRef
    source: str = "user_upload"

    def metadata(self) -> dict[str, Any]:
        return {
            "file_ref": self.file_ref,
            "source": self.source,
            "source_message_ref": self.source_message_ref,
            **self.attachment.to_dict(),
        }


def safe_filename(ref: AttachmentRef) -> str:
    name = re.sub(r"[^\w.() -]", "_", ref.display_name, flags=re.UNICODE).strip(" .")
    suffix = Path(name).suffix[:12]
    stem = name[: -len(suffix)] if suffix else name
    stem = stem[:40].strip(" .") or "input"
    if re.fullmatch(r"(?i)(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])", stem.split(".")[0]):
        stem = f"_{stem}"
    return stem + suffix


@contextmanager
def _input_parent(
    workspace: Path, binding: RootBinding, parent: Path, *, create: bool
) -> Iterator[int | None]:
    """Hold the destination ancestry. POSIX publications are relative to the open parent."""
    parts = parent.relative_to(workspace).parts
    if len(parts) != 2 or parts[0] != "inputs" or ".." in parts:
        raise SessionFileError("session_workspace_unsafe_path")
    with ExitStack() as stack:
        if os.name == "nt":
            from ..session_workspaces.native import NativeWorkspaceError, pin_relative, pin_root

            try:
                directory = stack.enter_context(pin_root(workspace, expected=binding))
                for name in parts:
                    child = directory.path / name
                    if create:
                        child.mkdir(exist_ok=True)
                    directory = stack.enter_context(pin_relative(directory, name, directory=True))
            except NativeWorkspaceError as exc:
                raise SessionFileError("session_workspace_unsafe_path") from exc
            yield None
            return
        reject_linked_path(parent)
        root = stack.enter_context(_pin_directory(workspace, binding))
        fd = root.fd
        assert fd is not None
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW  # type: ignore[attr-defined]
        for name in parts:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(name, mode=0o700, dir_fd=fd)
            fd = os.open(name, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd
        reject_linked_path(parent)
        if not os.path.samestat(parent.lstat(), os.fstat(fd)):
            raise SessionFileError("session_workspace_changed")


@contextmanager
def _single_file(path: Path, parent_fd: int | None = None) -> Iterator[os.stat_result]:
    if parent_fd is None:
        try:
            reject_linked_path(path)
        except ValueError as exc:
            raise SessionFileError("session_workspace_unsafe_path") from exc
    with ExitStack() as stack:
        if os.name == "nt":
            from ..session_workspaces.native import NativeWorkspaceError, pin_relative, pin_root

            try:
                parent = stack.enter_context(pin_root(path.parent))
                stack.enter_context(pin_relative(parent, path.name, directory=False))
            except NativeWorkspaceError as exc:
                raise SessionFileError("session_workspace_unsafe_path") from exc
        info = path.lstat() if parent_fd is None else os.lstat(path.name, dir_fd=parent_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise SessionFileError("session_workspace_unsafe_path")
        yield info


@contextmanager
def _open_input(path: Path, parent_fd: int | None = None) -> Iterator[BinaryIO]:
    """Read only the observed, single-link object and confirm its name before delivery."""
    with _single_file(path, parent_fd) as info:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path if parent_fd is None else path.name, flags, dir_fd=parent_fd)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(fd)
            if not os.path.samestat(info, opened) or opened.st_nlink != 1:
                raise SessionFileError("session_workspace_unsafe_path")
            yield stream
            with _single_file(path, parent_fd) as current:
                if (
                    not os.path.samestat(opened, current)
                    or current.st_mtime_ns != opened.st_mtime_ns
                    or current.st_size != opened.st_size
                    or (current.st_mode ^ opened.st_mode) & 0o222
                ):
                    raise SessionFileError("session_workspace_changed")


def verified_file(
    path: Path,
    ref: AttachmentRef,
    *,
    parent_fd: int | None = None,
    require_readonly: bool = False,
) -> bool:
    """Verify the open file, without changing access on an existing or unrelated object."""
    try:
        with _open_input(path, parent_fd) as stream:
            info = os.fstat(stream.fileno())
            if info.st_size != ref.size_bytes or (require_readonly and info.st_mode & 0o222):
                return False
            digest = hashlib.sha256()
            remaining = ref.size_bytes
            while chunk := stream.read(min(1024 * 1024, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    return False
                digest.update(chunk)
            return remaining == 0 and digest.hexdigest() == ref.sha256
    except FileNotFoundError:
        return False


def _cached_copy(workspace: Path, binding: RootBinding, path: Path, ref: AttachmentRef) -> bool:
    try:
        with _input_parent(workspace, binding, path.parent, create=False) as parent_fd:
            return verified_file(path, ref, parent_fd=parent_fd, require_readonly=True)
    except FileNotFoundError:
        return False


class SessionFileService:
    def __init__(
        self,
        sessions: SessionStore,
        assets: AttachmentStore,
        root: Path,
        *,
        workspace_manager: WorkspaceManager | None = None,
    ) -> None:
        self.sessions = sessions
        self.assets = assets
        self.root = root.absolute()
        self._workspace_manager = workspace_manager
        if workspace_manager is not None and workspace_manager.workspaces_root != self.root:
            raise ValueError("session files and workspace manager must share one root")

    @property
    def workspace_manager(self) -> WorkspaceManager:
        if self._workspace_manager is None:
            self._workspace_manager = WorkspaceManager(self.root)
        return self._workspace_manager

    @staticmethod
    def _file(row: tuple[str, str, str, object]) -> SessionFile:
        file_ref, message_id, kind, raw = row
        try:
            ref = AttachmentRef.from_dict(raw)  # type: ignore[arg-type]
        except (KeyError, ValueError, TypeError) as exc:
            raise SessionFileError("session_file_reference_invalid") from exc
        if (
            not re.fullmatch(r"file-[0-9a-f]{64}", file_ref)
            or not re.fullmatch(r"[0-9a-f]{64}", ref.asset_id)
            or ref.asset_id != ref.sha256
            or ref.size_bytes < 0
        ):
            raise SessionFileError("session_file_reference_invalid")
        return SessionFile(
            file_ref,
            message_id,
            ref,
            "assistant_generated" if kind == "assistant_message" else "user_upload",
        )

    def page(
        self, session_id: str, *, offset: int = 0, limit: int = 20
    ) -> tuple[list[SessionFile], int]:
        if not session_id:
            raise SessionFileError("session_context_missing")
        with session_reader(self.sessions).snapshot(session_id) as read:
            rows, total = read.attachments(offset=offset, limit=limit, count=True)
            return [self._file(row) for row in rows], int(total or 0)

    def files(self, session_id: str, *, message_id: str | None = None) -> list[SessionFile]:
        if not session_id:
            raise SessionFileError("session_context_missing")
        with session_reader(self.sessions).snapshot(session_id) as read:
            found: list[SessionFile] = []
            offset = 0
            while True:
                rows, _ = read.attachments(message_id=message_id, offset=offset)
                found.extend(self._file(row) for row in rows)
                if len(rows) < 100:
                    return found
                offset += len(rows)

    def recent_images(self, session_id: str, count: int) -> list[SessionFile]:
        with session_reader(self.sessions).snapshot(session_id) as read:
            rows, _ = read.attachments(limit=count, image_only=True, reverse=True)
            return [self._file(row) for row in reversed(rows)]

    def file(self, session_id: str, file_ref: str) -> SessionFile | None:
        with session_reader(self.sessions).snapshot(session_id) as read:
            rows, _ = read.attachments(file_ref=file_ref, limit=1)
            return self._file(rows[0]) if rows else None

    def read_bytes(self, session_id: str, file_ref: str, *, max_bytes: int) -> tuple[bytes, str]:
        """Read a bounded original through an active-session reference, not a workspace path."""
        selected = self.file(session_id, file_ref)
        if selected is None:
            raise SessionFileError("session_file_not_found")
        ref = selected.attachment
        if ref.size_bytes > max_bytes:
            raise SessionFileError("session_file_too_large")
        with _open_input(self.assets.verify(ref.asset_id)) as stream:
            data = stream.read(max_bytes + 1)
        if len(data) != ref.size_bytes or hashlib.sha256(data).hexdigest() != ref.sha256:
            raise SessionFileError("attachment_integrity_failed")
        return data, ref.display_name

    def prepare(self, session_id: str, file_ref: str) -> dict[str, Any]:
        try:
            return self._prepare_copy(session_id, file_ref)
        except (WorkspaceUnavailable, WorkspaceConflict) as exc:
            raise SessionFileError(workspace_file_code(workspace_failure_reason(exc))) from exc
        except PermissionError as exc:
            raise SessionFileError("session_workspace_access_denied") from exc
        except OSError as exc:
            raise SessionFileError("session_file_io_error") from exc

    def _prepare_copy(self, session_id: str, file_ref: str) -> dict[str, Any]:
        selected = self.file(session_id, file_ref)
        if selected is None:
            raise SessionFileError("session_file_not_found")
        ref = selected.attachment
        if ref.size_bytes > self.assets.max_attachment_bytes:
            raise SessionFileError("session_file_too_large")
        # Authorize via the session first; global blob metadata is not an ownership grant.
        try:
            source = self.assets.verify(ref.asset_id)
            if not verified_file(source, ref):
                raise SessionFileError("attachment_integrity_failed")
        except AttachmentError as exc:
            raise SessionFileError(exc.code) from exc
        except PermissionError as exc:
            raise SessionFileError("session_file_io_error") from exc
        plan = self.workspace_manager.plan(session_id)
        workspace = plan.path
        destination = workspace / "inputs" / selected.file_ref / safe_filename(ref)
        result = {
            **selected.metadata(),
            "integrity": "sha256_verified",
            "workspace": str(workspace),
            "relative_path": destination.relative_to(workspace).as_posix(),
            "read_only_copy": True,
            "usage": (
                "普通 exec_command 省略 workdir，在默认会话工作目录使用 relative_path；"
                "Skill 脚本沿用 skill binding，按既有审批把 workspace 加为额外只读根。"
                "按需读取页或片段，修改另存新文件。"
            ),
        }
        if plan.existing_binding is not None:
            with self.workspace_manager.verified_read_scope(plan):
                if _cached_copy(workspace, plan.existing_binding, destination, ref):
                    return result

        self.workspace_manager.preflight(plan)
        scope = self.workspace_manager.ensure(plan)
        with (
            self.workspace_manager.materialization(scope),
            _input_parent(scope.path, scope.binding, destination.parent, create=True) as parent_fd,
        ):
            # A different publisher may have completed this copy after preflight.
            if not verified_file(destination, ref, parent_fd=parent_fd, require_readonly=True):
                self._publish(source, destination, ref, parent_fd)
        return result

    @staticmethod
    def _publish(
        source: Path, destination: Path, ref: AttachmentRef, parent_fd: int | None
    ) -> None:
        temporary = destination.with_name(f".preparing-{uuid4().hex}")
        name = temporary if parent_fd is None else temporary.name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        staged_identity: os.stat_result | None = None
        try:
            with (
                _open_input(source) as incoming,
                os.fdopen(os.open(name, flags, 0o600, dir_fd=parent_fd), "wb") as outgoing,
            ):
                staged_identity = os.fstat(outgoing.fileno())
                digest = hashlib.sha256()
                size = 0
                while chunk := incoming.read(1024 * 1024):
                    size += len(chunk)
                    if size > ref.size_bytes:
                        raise SessionFileError("attachment_integrity_failed")
                    digest.update(chunk)
                    outgoing.write(chunk)
                if size != ref.size_bytes or digest.hexdigest() != ref.sha256:
                    raise SessionFileError("attachment_integrity_failed")
                outgoing.flush()
                if parent_fd is not None:
                    os.fchmod(outgoing.fileno(), stat.S_IREAD)  # type: ignore[attr-defined]
                os.fsync(outgoing.fileno())
            with _single_file(temporary, parent_fd) as current:
                if not os.path.samestat(staged_identity, current):
                    raise SessionFileError("session_workspace_unsafe_path")
                if parent_fd is None:
                    temporary.chmod(stat.S_IREAD)
            prior = None
            try:
                with _single_file(destination, parent_fd) as current:
                    if os.name == "nt" and not current.st_mode & stat.S_IWRITE:
                        prior = current
                        destination.chmod(stat.S_IREAD | stat.S_IWRITE)
            except FileNotFoundError:
                pass
            try:
                if parent_fd is None:
                    os.replace(temporary, destination)
                else:
                    os.replace(name, destination.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except OSError:
                if prior is not None:
                    with _single_file(destination) as current:
                        if os.path.samestat(prior, current):
                            destination.chmod(stat.S_IREAD)
                raise
            with _single_file(destination, parent_fd) as published:
                if not os.path.samestat(staged_identity, published):
                    raise SessionFileError("session_workspace_changed")
            staged_identity = None
        finally:
            if staged_identity is not None:
                try:
                    with _single_file(temporary, parent_fd) as remaining:
                        ours = os.path.samestat(staged_identity, remaining)
                        if ours and os.name == "nt" and not remaining.st_mode & stat.S_IWRITE:
                            temporary.chmod(stat.S_IREAD | stat.S_IWRITE)
                    if ours:
                        os.unlink(name, dir_fd=parent_fd)
                except FileNotFoundError:
                    pass
