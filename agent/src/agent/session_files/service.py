"""Discover uploads from durable active history, never from compacted model history."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..attachments import AttachmentError, AttachmentRef, AttachmentStore
from ..command_runtime.workspace import (
    MAX_SESSION_WORKSPACE_FILE_BYTES,
    reject_linked_path,
)
from ..session_workspaces.coordination import WorkspaceConflict
from ..session_workspaces.failures import workspace_failure_reason
from ..session_workspaces.manager import WorkspaceManager, WorkspaceUnavailable
from ..session_workspaces.usage import ScanBudget
from ..sessions.reading import session_reader
from ..sessions.store import SessionStore
from .errors import workspace_file_code

if TYPE_CHECKING:
    from ..session_workspaces.recovery import WorkspaceRecoveryService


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


def verified_file(path: Path, ref: AttachmentRef) -> bool:
    if not path.is_file() or path.stat().st_size != ref.size_bytes:
        return False
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        remaining = ref.size_bytes
        while chunk := stream.read(min(1024 * 1024, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                return False
            digest.update(chunk)
    return remaining == 0 and digest.hexdigest() == ref.sha256


@contextmanager
def _input_parent(workspace: Path, parent: Path, *, create: bool) -> Iterator[None]:
    """Hold the verified destination parent throughout a Windows publication."""
    with ExitStack() as stack:
        if os.name == "nt":
            from ..session_workspaces.native import NativeWorkspaceError, pin_relative, pin_root

            try:
                directory = stack.enter_context(pin_root(workspace))
                for name in parent.relative_to(workspace).parts:
                    child = directory.path / name
                    if create:
                        child.mkdir(exist_ok=True)
                    directory = stack.enter_context(pin_relative(directory, name, directory=True))
            except NativeWorkspaceError as exc:
                raise SessionFileError("session_workspace_unsafe_path") from exc
        else:
            reject_linked_path(parent)
            if create:
                parent.mkdir(parents=True, exist_ok=True)
            reject_linked_path(parent)
        yield


@contextmanager
def _single_file(path: Path) -> Iterator[os.stat_result]:
    reject_linked_path(path)
    with ExitStack() as stack:
        if os.name == "nt":
            from ..session_workspaces.native import NativeWorkspaceError, pin_relative, pin_root

            try:
                parent = stack.enter_context(pin_root(path.parent))
                stack.enter_context(pin_relative(parent, path.name, directory=False))
            except NativeWorkspaceError as exc:
                raise SessionFileError("session_workspace_unsafe_path") from exc
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise SessionFileError("session_workspace_unsafe_path")
        yield info


def _verified_copy(path: Path, ref: AttachmentRef, *, set_readonly: bool = True) -> bool:
    try:
        with _single_file(path) as info:
            if not verified_file(path, ref):
                return False
            if info.st_mode & 0o222:
                if not set_readonly:
                    return False
                path.chmod(stat.S_IREAD)
            return True
    except FileNotFoundError:
        return False


def _cached_copy(workspace: Path, path: Path, ref: AttachmentRef) -> bool:
    try:
        with _input_parent(workspace, path.parent, create=False):
            return _verified_copy(path, ref, set_readonly=False)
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
        workspace_recovery: WorkspaceRecoveryService | None = None,
    ) -> None:
        self.sessions = sessions
        self.assets = assets
        self.root = root.absolute()
        if workspace_recovery is not None:
            if (
                workspace_manager is not None
                and workspace_manager is not workspace_recovery.manager
            ):
                raise ValueError("session files and recovery must share one workspace manager")
            workspace_manager = workspace_recovery.manager
        self._workspace_recovery = workspace_recovery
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
            not re.fullmatch(r"[0-9a-f]{64}", ref.asset_id)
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
        with self.assets.open(ref.asset_id) as stream:
            data = stream.read(max_bytes + 1)
        if len(data) != ref.size_bytes or hashlib.sha256(data).hexdigest() != ref.sha256:
            raise SessionFileError("attachment_integrity_failed")
        return data, ref.display_name

    def prepare(self, session_id: str, file_ref: str) -> dict[str, Any]:
        try:
            return self._prepare_copy(session_id, file_ref)
        except (WorkspaceUnavailable, WorkspaceConflict) as exc:
            if isinstance(exc, WorkspaceUnavailable) and self._record_denial(session_id, exc):
                raise SessionFileError("session_workspace_access_denied_recoverable") from exc
            raise SessionFileError(workspace_file_code(workspace_failure_reason(exc))) from exc
        except OSError as exc:
            raise SessionFileError("session_file_io_error") from exc

    def _record_denial(self, session_id: str, exc: WorkspaceUnavailable) -> bool:
        # The scan carries the original binding. Never reassign a denial to a new root.
        failure = exc.usage.failure
        return (
            exc.usage.status == "unknown"
            and failure is not None
            and failure.kind == "access_denied"
            and exc.scope is not None
            and self._workspace_recovery is not None
            and self._workspace_recovery.note_workspace_failure(
                session_id, source="attachment", failure=failure, binding=exc.scope.binding
            )
        )

    def _prepare_copy(self, session_id: str, file_ref: str) -> dict[str, Any]:
        selected = self.file(session_id, file_ref)
        if selected is None:
            raise SessionFileError("session_file_not_found")
        ref = selected.attachment
        if ref.size_bytes > min(self.assets.max_attachment_bytes, MAX_SESSION_WORKSPACE_FILE_BYTES):
            raise SessionFileError("session_file_too_large")
        # Authorize via the session first; global blob metadata is not an ownership grant.
        try:
            source = self.assets.verify(ref.asset_id)
        except AttachmentError as exc:
            raise SessionFileError(exc.code) from exc
        reject_linked_path(source)
        if not verified_file(source, ref):
            raise SessionFileError("attachment_integrity_failed")
        try:
            plan = self.workspace_manager.plan(session_id)
        except PermissionError as exc:
            raise SessionFileError("session_workspace_access_denied") from exc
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
            try:
                with self.workspace_manager.verified_read_scope(plan):
                    if _cached_copy(workspace, destination, ref):
                        return result
            except PermissionError as exc:
                raise SessionFileError("session_workspace_access_denied") from exc

        budget = ScanBudget()
        self.workspace_manager.preflight(
            plan, added_bytes=ref.size_bytes, added_files=1, replacing=destination, budget=budget
        )
        scope = self.workspace_manager.ensure(plan)
        with (
            self.workspace_manager.materialization(
                scope,
                added_bytes=ref.size_bytes,
                added_files=1,
                replacing=destination,
                budget=budget,
            ),
            _input_parent(scope.path, destination.parent, create=True),
        ):
            # A different publisher may have completed this copy after preflight.
            if not _verified_copy(destination, ref):
                self._publish(source, destination, ref)
        return result

    @staticmethod
    def _publish(source: Path, destination: Path, ref: AttachmentRef) -> None:
        temporary: Path | None = None
        staged_identity: os.stat_result | None = None
        try:
            with (
                source.open("rb") as incoming,
                tempfile.NamedTemporaryFile(
                    dir=destination.parent, prefix=".preparing-", delete=False
                ) as outgoing,
            ):
                temporary = Path(outgoing.name)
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
                os.fsync(outgoing.fileno())
            with _single_file(temporary) as current:
                if not os.path.samestat(staged_identity, current):
                    raise SessionFileError("session_workspace_unsafe_path")
                temporary.chmod(stat.S_IREAD)
            prior = None
            try:
                with _single_file(destination) as current:
                    if os.name == "nt" and not current.st_mode & stat.S_IWRITE:
                        prior = current
                        destination.chmod(stat.S_IREAD | stat.S_IWRITE)
            except FileNotFoundError:
                pass
            try:
                os.replace(temporary, destination)
            except OSError:
                if prior is not None:
                    with _single_file(destination) as current:
                        if os.path.samestat(prior, current):
                            destination.chmod(stat.S_IREAD)
                raise
            temporary = None
        finally:
            if temporary is not None and staged_identity is not None:
                try:
                    with _single_file(temporary) as remaining:
                        ours = os.path.samestat(staged_identity, remaining)
                        if ours and os.name == "nt" and not remaining.st_mode & stat.S_IWRITE:
                            temporary.chmod(stat.S_IREAD | stat.S_IWRITE)
                    if ours:
                        temporary.unlink()
                except FileNotFoundError:
                    pass
