"""Coordinate a frozen deletion selection across logical deletion and durable cleanup."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from .deletion_journal import (
    DeleteOperation,
    DeleteTarget,
    DeletionJournal,
    creation_identity,
    file_identity,
)
from .errors import ArchiveSelectionChangedError, SessionNotFoundError

if TYPE_CHECKING:
    from .manager import SessionManager
    from .metadata import SessionMetadata

logger = logging.getLogger(__name__)
CleanupSteps = dict[str, Callable[[str, str], None]]


class DeletionPendingError(RuntimeError):
    """The body has committed but some cleanup still needs confirmation."""


class DeletionRejectedError(ArchiveSelectionChangedError):
    """Terminal selection mismatch. Retrying this identity cannot hard-delete more sessions."""


class SessionDeletions:
    def __init__(self, manager: SessionManager, journal: DeletionJournal) -> None:
        self.manager = manager
        self.journal = journal

    def run(
        self,
        kind: str,
        selection: str,
        *,
        operation_id: str | None = None,
        expected_creation: UUID | None = None,
        reserve: Callable[[str], None] | None = None,
        cleanup: CleanupSteps | None = None,
    ) -> DeleteOperation:
        if (kind == "empty_voice") != (expected_creation is not None) or (
            kind == "empty_voice" and operation_id is None
        ):
            raise ValueError(
                "empty voice cleanup requires the call and original creation identities"
            )
        legacy = operation_id is None
        if operation_id is None:
            operation_id = self.journal.pending_legacy(kind, selection) or str(uuid4())
        operation_id = str(UUID(operation_id))
        steps = self.manager.deletion_cleanup_steps() | (cleanup or {})
        with self.journal.owner(operation_id), ExitStack() as writers:
            operation = self.journal.lookup(operation_id)
            if operation is None:
                summaries = (
                    self.manager.list(archived=True, query=selection)
                    if kind == "archived"
                    else [self.manager.summary(selection)]
                )
                targets = []
                for summary in summaries:
                    state = self.manager.reader.identity(summary.session_id)
                    if state.created_at != summary.created_at:
                        raise ArchiveSelectionChangedError("会话身份已变化，请刷新后重试")
                    targets.append(
                        DeleteTarget(
                            summary.session_id,
                            state.created_at.isoformat(),
                            file_identity(state.source_version),
                            summary.archived_at.isoformat() if summary.archived_at else None,
                        )
                    )
                operation = DeleteOperation(
                    operation_id, kind, selection, tuple(steps), tuple(targets)
                )
                self._check_expected_creation(operation, expected_creation)
                self.journal.save(operation, legacy=legacy)
            elif (operation.kind, operation.selection) != (kind, selection):
                raise ArchiveSelectionChangedError("删除操作标识已绑定到另一组条件")
            else:
                self._check_expected_creation(operation, expected_creation)

            awaiting = [
                target for target in operation.targets if target.phase not in {"done", "rejected"}
            ]
            for target in sorted(awaiting, key=lambda item: item.session_id):
                if reserve is not None:
                    reserve(target.session_id)
            with self._cleanup_batch(operation, steps) as finish:
                # Recover earlier commits before validating later members. A changed
                # remaining target cannot detach responsibility for an earlier deletion.
                original = []
                for target in awaiting:
                    if target.phase == "started":
                        target = self._resolve_started(operation, target)
                    if target.phase == "deleted":
                        finish(target)
                    else:
                        original.append(target)

                if any(target.phase == "rejected" for target in operation.targets):
                    raise DeletionRejectedError("原删除操作已因范围变化终止")
                try:
                    leases = {
                        target.session_id: writers.enter_context(
                            self.manager.deletion_writer(target.session_id)
                        )
                        for target in sorted(original, key=lambda item: item.session_id)
                    }
                    if original:
                        metadata = self.manager.reserve_delete_selection(operation_id, original)
                        for target in original:
                            self._validate(operation, target, metadata)
                    for target in original:
                        sid = target.session_id
                        self.manager._delete_body(sid, operation, target, leases[sid])
                        finish(target)
                except (ArchiveSelectionChangedError, SessionNotFoundError) as exc:
                    self.journal.reject_selection(operation_id)
                    raise DeletionRejectedError("原删除范围已变化，请刷新后重新确认") from exc
                finally:
                    if original:
                        self.journal.release_reservations(operation_id)
            receipt = self.journal.lookup(operation_id)
            assert receipt is not None
            return receipt

    @staticmethod
    def _check_expected_creation(operation: DeleteOperation, expected: UUID | None) -> None:
        if expected is not None:
            (target,) = operation.targets
            if creation_identity(target.session_id, target.created_at, target.file_id) != expected:
                raise ArchiveSelectionChangedError("语音会话的创建身份已变化，保留现有数据")

    def verify_identity(self, target: DeleteTarget) -> None:
        state = self.manager.reader.identity(target.session_id)
        if (state.created_at.isoformat(), file_identity(state.source_version)) != (
            target.created_at,
            target.file_id,
        ):
            raise ArchiveSelectionChangedError("会话已被替换，保留现有数据")

    def _validate(
        self, operation: DeleteOperation, target: DeleteTarget, metadata: dict[str, SessionMetadata]
    ) -> None:
        self.verify_identity(target)
        if operation.kind == "empty_voice":
            with self.manager.reader.snapshot(target.session_id) as read:
                if read.diagnostics.parse_error_count or read.has_dialog_history():
                    raise ArchiveSelectionChangedError("无法确认为空语音会话，保留现有数据")
        if operation.kind == "archived":
            item = metadata.get(target.session_id)
            if (
                item is None
                or item.archived_at is None
                or item.archived_at.isoformat() != target.archived_at
                or (
                    operation.selection
                    and operation.selection
                    not in (
                        item.display_title or self.manager.reader.summary(target.session_id).title
                    ).casefold()
                )
            ):
                raise ArchiveSelectionChangedError("归档列表已变化，请刷新后重试。")

    def _resolve_started(self, operation: DeleteOperation, target: DeleteTarget) -> DeleteTarget:
        sid = target.session_id
        if self.manager.exists(sid):
            self.verify_identity(target)
            self.manager.abort_delete_memory(operation, sid)
            phase = "selected"
        else:
            phase = "deleted"
        self.journal.set_phase(operation.operation_id, sid, phase)
        return replace(target, phase=phase)

    @contextmanager
    def _cleanup_batch(
        self, operation: DeleteOperation, steps: CleanupSteps
    ) -> Iterator[Callable[[DeleteTarget], None]]:
        """Sweep global attachment references once, even on partial success."""
        deferred: list[DeleteTarget] = []

        def finish(target: DeleteTarget) -> None:
            sid = target.session_id
            if self.manager.exists(sid):
                raise ArchiveSelectionChangedError("会话已被替换，保留现有数据")
            completed = list(target.completed)
            try:
                for name in operation.steps:
                    if name not in completed and name != "attachments":
                        steps[name](sid, operation.operation_id)
                        completed.append(name)
                        self.journal.record_steps(operation.operation_id, sid, completed)
                if "attachments" in operation.steps and "attachments" not in completed:
                    deferred.append(replace(target, completed=tuple(completed)))
                else:
                    self._finish(operation.operation_id, sid)
            except Exception as exc:
                raise DeletionPendingError("会话正文已删除，关联清理待确认，请重试原操作") from exc

        try:
            yield finish
        finally:
            if deferred:
                try:
                    steps["attachments"](deferred[0].session_id, operation.operation_id)
                    for target in deferred:
                        self.journal.record_steps(
                            operation.operation_id,
                            target.session_id,
                            [*target.completed, "attachments"],
                        )
                        self._finish(operation.operation_id, target.session_id)
                except Exception as exc:
                    raise DeletionPendingError("会话正文已删除，附件清理待确认") from exc

    def _finish(self, operation_id: str, sid: str) -> None:
        workspace = self.manager.workspace_cleanup_status(sid)
        if workspace["status"] == "unavailable":
            raise DeletionPendingError("工作区处置记录暂不可读")
        self.journal.finish(operation_id, sid, workspace)

    def recover(self, cleanup: CleanupSteps) -> None:
        unfinished = self.journal.unfinished()
        if not unfinished:
            return
        steps = self.manager.deletion_cleanup_steps() | cleanup
        for operation_id in unfinished:
            try:
                with self.journal.owner(operation_id):
                    operation = self.journal.lookup(operation_id)
                    assert operation is not None
                    self.journal.release_reservations(operation_id)
                    with self._cleanup_batch(operation, steps) as finish:
                        for target in operation.targets:
                            try:
                                if target.phase == "started":
                                    target = self._resolve_started(operation, target)
                                if target.phase == "deleted":
                                    finish(target)
                            except Exception:
                                logger.warning(
                                    "session deletion recovery deferred for %s",
                                    target.session_id,
                                    exc_info=True,
                                )
            except Exception:
                logger.warning(
                    "session deletion operation unavailable: %s", operation_id, exc_info=True
                )
