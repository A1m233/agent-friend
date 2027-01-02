"""会话持久化层。

:class:`SessionStore` 定义抽象协议；:class:`JsonlSessionStore` 是本期默认
JSONL append-only 实现。

详见 docs/requirements/002-engine-session-management/design.md §4.3。
"""

from __future__ import annotations

import base64
import errno
import io
import os
import sqlite3
import stat
from collections import OrderedDict
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
from itertools import chain
from pathlib import Path
from threading import Lock
from time import monotonic, perf_counter, sleep
from typing import TYPE_CHECKING, Any, BinaryIO, Protocol, TextIO, cast

import portalocker
from portalocker.exceptions import AlreadyLocked, LockException

from llm_providers import (
    ModelRuntimeConfig,
    default_model_runtime_config,
    validate_model_runtime_config,
)

from ..file_fingerprint import file_fingerprint
from ..message_exposure import content_version
from . import edit_journal
from .business_index import BusinessIndex, admission
from .business_index.builds import BuildTail, BusinessBuilds
from .business_index.cancellation import sticky_cancellation
from .business_index.reads import is_index_busy, is_index_corrupt, retry_index_read
from .changes import SessionChangeBroker
from .checkpoint_positions import CheckpointPositions
from .cold_history import AppendProjection, ColdHistory, needs_row_digest
from .context_publication import committed_context_events
from .deletion_journal import DeletionJournal, creation_identity, file_identity
from .errors import (
    HistoryRecoveryError,
    SessionCorruptError,
    SessionHistoryChanged,
    SessionIndexBusyError,
    SessionNotFoundError,
    SessionPersistError,
    SessionPublicationBusyError,
    SessionWriterConflictError,
)
from .events import ROLLOUT_EVENT_TYPES, Event
from .execution_cache import ExecutionSnapshotCache, SourceDigestTracker, SourceHasher
from .execution_cache.revision import Revision, revision
from .file_observation import observe_session_file
from .message_access import MessagePage
from .query import (
    CancelCheck,
    SessionActivity,
    SessionHistoryPage,
    SessionQueryCache,
    SessionQuerySnapshot,
    SourceVersion,
    check_cancel,
    list_session_activity,
    load_business_session,
    load_session,
    query_session,
)
from .query_observation import (
    SessionQueryObservation,
    observe_query_maintenance_deferred,
    observe_query_maintenance_failure,
    observe_session_query,
)
from .read_views import HistoryWindow, read_configuration, read_window
from .read_views.activity import ActivityTimes, latest_timestamp
from .read_views.configuration import ConfigurationCache
from .read_views.journal import read_assistant_messages_by_id
from .read_views.lines import reverse_lines
from .recall import RecallBuilder, SessionRecallSnapshot, query_session_recall
from .recall.index import RecallIndex
from .recovery_scan import RecoveryChecks, RecoverySource
from .rollout_encoding import RolloutDecoder
from .rollout_integrity import valid_context_binding
from .session import Session
from .store_types import SessionLoadDiagnostics, SessionReadState, version_of

if TYPE_CHECKING:
    from .navigation.service import SessionDirectory
    from .reading import SessionReader

_LOCK_TIMEOUT_SECONDS = 10.0
"""Maximum wait for a session file lock; timeout alone does not identify its owner."""

_RECEIPT_PUBLICATION_WAIT = 0.15


@dataclass(frozen=True, slots=True)
class _JournalAppend:
    before: SourceVersion
    after: SourceVersion
    encoded: list[bytes]
    clean_boundary: bool
    can_project: bool


@dataclass
class _JournalGaps:
    """Only the first valid row after a malformed run can fence that gap."""

    has_commit: bool = False
    pending: bool = False
    count: int = 0
    malformed_bytes: int = 0
    last_line: int | None = None
    failure: str | None = None

    def broken(self, lineno: int, size: int) -> None:
        self.count += 1
        self.malformed_bytes += size
        self.last_line = lineno
        self.pending = True
        if not self.has_commit:
            self.failure = "在任何 rollout commit 之前损坏，无法安全恢复"

    def parsed(self, event: Event) -> None:
        if self.pending:
            if self.failure is None and (
                event.type != "rollout_segment"
                or event.payload.get("starts_after_corruption") is not True
            ):
                self.failure = "committed chain 中间损坏，且没有恢复 segment"
            self.pending = False
        if event.type == "rollout_commit":
            self.has_commit = True

    def finish(self, path: Path) -> SessionLoadDiagnostics:
        # Keep validation at EOF. Readers may stop early or be preempted, and
        # only a fully consumed stream is allowed to publish diagnostics.
        if self.failure is not None:
            raise SessionCorruptError(f"会话文件 {path} {self.failure}")
        return SessionLoadDiagnostics(
            parse_error_count=self.count,
            malformed_bytes=self.malformed_bytes,
            last_error_line=self.last_line,
            unhandled_tail_corruption=self.pending,
        )


class SessionWriterLease(Protocol):
    """Lifetime ownership for one writable resident session."""

    def release(self) -> None:
        """Release the OS writer lease. Safe to call repeatedly."""


class _NullWriterLease:
    def release(self) -> None:
        return None


class _PortalockerWriterLease:
    def __init__(
        self,
        lock: portalocker.Lock,
        handle: object,
        validate: Callable[[], None],
        on_release: Callable[[], None],
    ) -> None:
        self._lock = lock
        self._handle = handle
        self._validate = validate
        self._on_release = on_release

    def check_open(self) -> None:
        if self._handle is None:
            raise SessionWriterConflictError("session writer lease 已释放")

    def validate(self) -> None:
        self.check_open()
        self._validate()

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            self._lock.release()
        finally:
            self._handle = None
            self._on_release()


_WINDOWS_RESERVED_FILENAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
"""Windows reserved device names, case-insensitive and extension-insensitive."""

_WINDOWS_FORBIDDEN_FILENAME_CHARS = set('<>:"/\\|?*')
"""Characters that cannot appear in a Windows filename component."""

_ENCODED_SESSION_FILENAME_PREFIX = "sid_"
"""Prefix for session ids that need a portable filename encoding."""


@dataclass(frozen=True)
class SessionSummary:
    """``list()`` 返回的轻量摘要。

    基于首行 ``session_meta`` 与从文件尾部找到的最后一条 user/assistant
    message 构造。反向扫描会在命中最近消息后立即停止，不完整加载 Session。

    Attributes:
        session_id: 会话 id。
        title: ``session_meta.payload.initial_title``。**不会显示"当前可变状态"**
            （如当前 persona / 消息数）——这些是事件流派生属性，要显示就得读全文件。
        created_at: 来自首行事件 ``ts``。
        updated_at: 最后一条 user/assistant message 的时间；没有消息时回退
            ``created_at``。控制事件不会改变会话列表活跃时间。
        persona: ``initial_persona``（不展示"当前"，详见 design §1.2）。
    model: ``initial_model``。
        archived_at: 会话管理 metadata 中的归档时间。``None`` 表示未归档。
    """

    session_id: str
    title: str
    created_at: datetime
    updated_at: datetime
    persona: str
    model: str
    reasoning_preset: str | None = None
    archived_at: datetime | None = None
    approval_mode: str = "per_request"
    approval_mode_version: int = 0
    origin_kind: str | None = None
    origin_id: str | None = None
    origin_occurrence_id: str | None = None


NavigationProjection = Callable[[SessionSummary], SessionSummary | None]


def recovery_sources(store: SessionStore, cancel_check: CancelCheck) -> Iterator[RecoverySource]:
    discover = getattr(store, "recovery_sources", None)
    if callable(discover):
        yield from cast(Iterator[RecoverySource], discover(cancel_check))
        return
    for row in navigation_summaries(store):
        check_cancel(cancel_check)
        yield RecoverySource(row.session_id, row.created_at)


def navigation_summaries(
    store: SessionStore, project: NavigationProjection | None = None
) -> list[SessionSummary]:
    """Identity, title and activity only. The head model is not current configuration."""
    optimized = getattr(store, "project_navigation", None)
    if project is not None and optimized is not None:
        return cast(list[SessionSummary], optimized(project))
    method = getattr(store, "list_navigation", store.list)
    rows = cast(list[SessionSummary], method())
    return rows if project is None else [row for item in rows if (row := project(item)) is not None]


class SessionStore(Protocol):
    """会话持久化协议。

    实现方负责具体存储介质（jsonl 文件 / sqlite / 远程对象存储 / ...）。
    所有方法的失败都用 :class:`SessionError` 子类抛出，**不直接暴露 OSError**。
    """

    def create(self, session: Session) -> None:
        """新建会话，写入首行 ``session_meta`` 事件。

        Args:
            session: 已用 :meth:`Session.new` 构造好的实例（events 至少含
                首行 ``session_meta``）。

        Raises:
            SessionPersistError: 文件已存在（不允许覆盖）或 IO 失败。
        """

    def append_event(self, session_id: str, event: Event) -> None:
        """追加一条事件。

        Raises:
            SessionNotFoundError: 目标文件不存在。
            SessionPersistError: IO 失败。
        """

    def exists(self, session_id: str) -> bool:
        """Check file/session presence without loading or validating its history.

        Only absence returns false. Inability to inspect persistence raises
        SessionPersistError. Success does not establish readable/recoverable history.
        """

    def load(self, session_id: str) -> Session:
        """完整加载会话。

        Raises:
            SessionNotFoundError: 目标文件不存在。
            SessionCorruptError: 首行非 ``session_meta`` 或某行损坏。
        """

    def list(self) -> list[SessionSummary]:
        """列出所有会话摘要，按 ``updated_at`` 倒序。

        实现要求：读取每个文件首行，并从文件尾部反向查找最后一条会话消息；
        不完整构造 Session。首行损坏的文件**跳过**（不抛异常、不入结果）。
        """

    def delete(self, session_id: str) -> None:
        """删除会话（hard delete）。

        Raises:
            SessionNotFoundError: 目标文件不存在。
            SessionPersistError: IO 失败。
        """

    def latest(self) -> SessionSummary | None:
        """最近活跃会话的摘要；无会话则 ``None``。"""


def _assistant_versions(events: Iterable[Event]) -> dict[str, str]:
    return {
        event.uuid: content_version(str(event.payload.get("content", "")))
        for event in events
        if not event.payload.get("partial")
    }


@lru_cache(maxsize=32)
def _legacy_assistant_versions(
    path: Path, version: SourceVersion, message_ids: frozenset[str]
) -> dict[str, str]:
    # Repeated observations of the same viewport retain only IDs and hashes.
    return _assistant_versions(read_assistant_messages_by_id(path, version, message_ids))


class JsonlSessionStore:
    """JSONL append-only 实现。

    文件布局：``{base_dir}/{portable_filename(session_id)}.jsonl``，每行一个
    :class:`Event` 的 JSON 序列化结果。文件第一行**必须**是 ``session_meta`` 事件。
    安全的历史 ``session_id`` 仍沿用 raw 文件名；包含 ``:`` 等跨平台非法文件名
    字符的 id 会编码成稳定文件名。

    每次 ``create`` / ``append_event`` **重新 open/close 文件**（不持有句柄）。
    写操作通过 :mod:`portalocker` 取 OS advisory exclusive 锁，多进程并发写
    同一会话文件时排队进入；锁超时（``_LOCK_TIMEOUT_SECONDS``）抛
    :class:`SessionPersistError`。

    详见 docs/requirements/006-agent-bridge/design.md §4.5 / R-4.3.2，以及
    docs/requirements/002-engine-session-management/design.md §4.3。
    """

    def __init__(
        self,
        base_dir: Path | str,
        *,
        query_cache_entries: int = 64,
        query_cache_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        """
        Args:
            base_dir: 会话文件根目录；不存在会自动创建。
        """
        from .reading import SessionReader

        self.reader = SessionReader(self)
        self._base_dir = Path(base_dir)
        self._query_cache = SessionQueryCache(
            max_entries=query_cache_entries, max_bytes=query_cache_bytes
        )
        self._business_index = BusinessIndex(self._base_dir, path_for_session=self._existing_path)
        self._recall_index = RecallIndex(
            self._base_dir,
            resolve_source=self._existing_path,
            business_path=self._business_index.path,
        )
        self._business_builds = BusinessBuilds()
        self._source_digests = SourceDigestTracker()
        self._configuration = ConfigurationCache(self._base_dir)
        self._activity_times = ActivityTimes(self._base_dir)
        self._recovery_checks = RecoveryChecks(self._base_dir)
        self.directory: SessionDirectory | None = None
        self._execution_cache = ExecutionSnapshotCache(self._base_dir, self._source_digests)
        self._checkpoints = CheckpointPositions(self._base_dir)
        from .business_index.receipt_execution import ReceiptExecution

        self._receipt_execution = ReceiptExecution()
        self._summary_cache: OrderedDict[Path, tuple[SourceVersion, SessionSummary]] = OrderedDict()
        self._activity_cache: OrderedDict[Path, tuple[SourceVersion, SessionActivity]] = (
            OrderedDict()
        )
        self._navigation_heads: dict[Path, tuple[list[int], SessionSummary]] = {}
        self._summary_lock = Lock()
        # Each lease also remembers whether its current tail has been checked.
        self._writer_versions: dict[str, tuple[SourceVersion, bool]] = {}
        self._append_projection: AppendProjection | None = None
        self._uncertain_writes: dict[str, tuple[SourceVersion, str | None]] = {}
        try:
            self._base_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise SessionPersistError(f"创建 base_dir 失败: {self._base_dir}: {e}") from e

    @property
    def base_dir(self) -> Path:
        """会话文件根目录（只读视图）。"""
        return self._base_dir

    def cancel_receipt_execution(self) -> None:
        self._receipt_execution.cancel()

    def trim_query_cache(self, budget: int) -> int:
        return self._query_cache.trim(budget)

    def discard_query_cache(self, session_id: str) -> None:
        self._query_cache.discard(session_id)

    def _path(self, session_id: str) -> Path:
        return self._base_dir / f"{_session_filename_stem(session_id)}.jsonl"

    def _writer_lease_path(self, session_id: str) -> Path:
        return self._base_dir / f".{_session_filename_stem(session_id)}.writer.lock"

    def _candidate_paths(self, session_id: str) -> list[Path]:
        return _candidate_session_paths(self._base_dir, session_id)

    def _existing_path(self, session_id: str) -> Path | None:
        for path in self._candidate_paths(session_id):
            try:
                if path.exists():
                    return path
            except OSError:
                continue
        return None

    def exists(self, session_id: str) -> bool:
        try:
            base = self._base_dir.resolve()
            for path in self._candidate_paths(session_id):
                if not path.resolve().is_relative_to(base):
                    raise SessionPersistError("会话文件路径超出受管目录")
                try:
                    info = path.stat()
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode):
                    raise SessionPersistError("会话文件不是普通文件")
                return True
        except (OSError, RuntimeError) as exc:
            raise SessionPersistError("检查会话文件属性失败") from exc
        return False

    @contextmanager
    def _create_lock(self, path: Path, session_id: str) -> Iterator[BinaryIO]:
        # Keep an absent session stable while its prior workspace is being cleaned up.
        with self.maintenance_guard(session_id):
            if DeletionJournal(self._base_dir).blocks_creation(session_id):
                raise SessionWriterConflictError("原会话尚在清理，暂时不能重建")
            existing = self._existing_path(session_id)
            if existing is not None:
                raise SessionPersistError(f"会话文件已存在，不允许覆盖: {existing}")
            with portalocker.Lock(path, "wb", timeout=_LOCK_TIMEOUT_SECONDS) as handle:
                yield cast(BinaryIO, handle)

    def create(self, session: Session) -> None:
        path = self._path(session.session_id)
        if not session.events or session.events[0].type != "session_meta":
            raise SessionPersistError(
                "Session 必须以 session_meta 事件开头（请用 Session.new 构造）"
            )
        if self.directory is not None:
            self.directory.before_write(session.session_id)
        digest = sha256()
        try:
            with (
                observe_session_file("create", session.session_id) as observation,
                observation.locked(self._create_lock(path, session.session_id)) as f,
            ):
                binary = cast(BinaryIO, f)
                has_context = False
                for ev in session.events:
                    has_context |= ev.type in {"compaction", "tool_context_edit"}
                    data = ev.to_jsonl().encode("utf-8") + b"\n"
                    observation.byte_count += binary.write(data)
                    digest.update(data)
                binary.flush()
                os.fsync(binary.fileno())
                created_version = self._handle_version(binary, path)
                initial_check = (
                    self._recovery_checks.observe(binary) if len(session.events) == 1 else None
                )
                if initial_check is not None:
                    initial_check.include(session.events[0])
                session.creation_identity = str(
                    creation_identity(
                        session.session_id,
                        session.created_at.isoformat(),
                        file_identity(created_version),
                    )
                )
                try:
                    self._configuration.publish(session, created_version)
                    # An imported journal can end mid-candidate. Bootstrap those
                    # indexes through the ordinary verified stream on first read.
                    if not has_context:
                        state = SessionReadState(
                            source_version=created_version, event_count=len(session.events)
                        )
                        self._business_index.rebuild_stream(
                            session.session_id, created_version, session.events, state, lambda: True
                        )

                except Exception as exc:
                    observe_query_maintenance_failure(session.session_id, exc)
        except LockException as e:
            raise SessionPersistError(
                f"获取会话文件写锁超时 ({_LOCK_TIMEOUT_SECONDS}s): {path}: {e}"
            ) from e
        except OSError as e:
            raise SessionPersistError(f"写入会话文件失败: {path}: {e}") from e
        try:
            self._recovery_checks.complete(
                session.session_id, path, initial_check, written=True, publish=False
            )
            self._source_digests.accept(session.session_id, created_version, digest)
        except Exception as exc:
            observe_query_maintenance_failure(session.session_id, exc)
        if self.directory is not None:
            self.directory.committed(session.session_id)

    def append_event(self, session_id: str, event: Event) -> None:
        self.append_events(session_id, [event])

    def append_events(self, session_id: str, events: list[Event]) -> None:
        if not events:
            return
        self._append_events(session_id, events)

    def append_prepared_event(
        self, session_id: str, event: Event, expected: SourceVersion
    ) -> tuple[SourceVersion, str] | None:
        """Carry forward only the revision extended by this successful fsync."""
        before, after = self._append_events(session_id, [event])
        if before != expected:
            return None
        digest = self._source_digests.digest(session_id, after)
        if digest is None:
            try:
                digest = self._journal_revision(self._path(session_id), after).token
            except Exception as exc:
                # The append is already durable. Only invalidate the preparation.
                observe_query_maintenance_failure(session_id, exc)
        return (after, digest) if digest is not None else None

    @contextmanager
    def maintenance_guard(self, session_id: str) -> Iterator[None]:
        """Serialize file replacement with appends, including the open/rename gap."""
        path = self._base_dir / f"{_session_filename_stem(session_id)}.maintenance.lock"
        with portalocker.Lock(path, "a+b", timeout=_LOCK_TIMEOUT_SECONDS):
            # Complete the original operation before append, replacement or deletion.
            edit_journal.recover_if_needed(self._path(session_id), timeout=_LOCK_TIMEOUT_SECONDS)
            yield

    @contextmanager
    def _append_lock(self, path: Path, session_id: str) -> Iterator[BinaryIO]:
        with self.maintenance_guard(session_id):
            if self._existing_path(session_id) != path:
                raise SessionNotFoundError(f"会话不存在: {session_id}")
            with portalocker.Lock(path, "a+b", timeout=_LOCK_TIMEOUT_SECONDS) as handle:
                yield cast(BinaryIO, handle)

    @staticmethod
    def _validate_append_tail(binary: BinaryIO) -> None:
        """An ordinary append must not strand a torn record inside the journal."""
        end = binary.seek(0, os.SEEK_END)
        last = next(reverse_lines(binary, end), None)
        if last is not None:
            try:
                Event.from_jsonl(last[1].decode("utf-8"))
            except (UnicodeDecodeError, SessionCorruptError) as exc:
                raise SessionCorruptError("会话尾部需要恢复，暂时不能追加事件") from exc

    def confirm_journal_version(self, session_id: str, version: SourceVersion) -> None:
        """A positive lookup can see flushed bytes even if the writer's fsync failed."""
        path = self._existing_path(session_id)
        if path is None or self._source_version(path) != version:
            raise ValueError("history_changed")
        if self._writer_versions.get(session_id) == (version, True):
            return  # This owner already synced this exact file version.
        try:
            with self._append_lock(path, session_id) as handle:
                if self._handle_version(handle, path) != version:
                    raise ValueError("history_changed")
                os.fsync(handle.fileno())
        except SessionNotFoundError as exc:
            raise ValueError("history_changed") from exc
        except (LockException, OSError) as exc:
            raise SessionPersistError("无法确认会话写入已同步") from exc

    def edit_base_version(self, session_id: str) -> SourceVersion:
        version = self.reader.version(session_id)
        self._validate_writer_version(session_id, version)
        return version

    def edit_published(self, session_id: str, operation_id: str) -> bool:
        """Resolve a prepared edit from the journal under its owner's lease."""
        with self.reader.snapshot(session_id) as read:
            marker = read.event(operation_id, active=False)
            return marker is not None and marker.type == "turn_rewrite"

    def has_unconfirmed_write(self, session_id: str) -> bool:
        failed = self._uncertain_writes.get(session_id)
        if failed is None:
            return False
        version, expected = failed
        source = self._existing_path(session_id)
        if source is None:
            return False
        current = self._source_version(source)
        if current == version:
            return True
        if expected is None or version[:2] != current[:2]:
            return False
        # Only an interrupted edit can legitimately grow after the failed write.
        # Recovery must match the complete candidate, not just its byte count.
        actual, digest = self._hash_source(source, None)
        return actual == current and digest.hexdigest() == expected

    def _note_write_failure(
        self,
        session_id: str,
        path: Path,
        binary: BinaryIO,
        before: SourceVersion,
        chunks: list[bytes],
        is_edit: bool,
    ) -> None:
        # Newly visible rows are not a confirmed append after a failed flush.
        # This holds across lease release and subsequent process restarts.
        # Invalidation runs under the same maintenance guard as publication.
        try:
            self._source_digests.discard(session_id)
            self._execution_cache.receipts.discard(session_id)
            self._receipt_execution.cancel(session_id)
            self._checkpoints.invalidate(session_id)
        except OSError as exc:
            observe_query_maintenance_failure(session_id, exc)
        if session_id not in self._writer_versions:
            return
        with suppress(OSError):
            binary.flush()
        with suppress(OSError):
            actual = self._handle_version(binary, path)
            pending = is_edit and edit_journal.pending_path(path).exists()
            if pending or actual != before:
                self._uncertain_writes[session_id] = (actual, None)
                if pending:
                    # Only this exceptional path re-hashes the original prefix.
                    digest = sha256()
                    binary.seek(0)
                    for chunk in self._read_snapshot_bytes(binary, before[2], None):
                        digest.update(chunk)
                    for chunk in chunks:
                        digest.update(chunk)
                    self._uncertain_writes[session_id] = (actual, digest.hexdigest())

    def _append_events(
        self, session_id: str, events: list[Event]
    ) -> tuple[SourceVersion, SourceVersion]:
        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        directory = self.directory
        update_list = directory is not None and directory.affects_activity(events)
        if update_list and directory is not None:
            directory.before_write(session_id)
        with self._business_builds.publishing(session_id):
            written = self._append_and_project(path, session_id, events, update_list)
        # Wake receipt readers immediately after the business publication
        # attempt. Neither recall nor cold-history maintenance owns that fact.
        before, after = written.before, written.after
        if written.clean_boundary and written.can_project:
            try:
                self._recall_index.advance(
                    session_id,
                    before,
                    after,
                    events,
                    is_current=lambda: self._source_version(path) == after,
                    last=written.encoded[-1],
                )
            except AlreadyLocked:
                observe_query_maintenance_deferred(session_id, projection_kind="recall")
            except Exception as exc:
                # The old persisted version remains distinguishable from `after`.
                observe_query_maintenance_failure(session_id, exc)
        if self._append_projection is not None:
            try:
                self._append_projection.record(
                    session_id,
                    ColdHistory(path, after),
                    before[2] + int(not written.clean_boundary),
                    events,
                    written.encoded,
                )
            except Exception as exc:
                # A projection failure must never retry an already durable write.
                observe_query_maintenance_failure(session_id, exc)
        if update_list and directory is not None:
            directory.committed(session_id)
        return before, after

    def _append_and_project(
        self, path: Path, session_id: str, events: list[Event], update_list: bool
    ) -> _JournalAppend:
        directory = self.directory
        try:
            # Encode before the OS lock; preserve missing-session/error semantics.
            encoded = [(item.to_jsonl().encode("utf-8") + b"\n") for item in events]
            context_rows = [e for e in events if e.type in {"compaction", "tool_context_edit"}]
            # A valid newline is a storage boundary, not proof of publication.
            # On an isolated row or a legacy batch, let the reader verify its
            # segment instead of advancing any cached business view directly.
            can_project = not context_rows or valid_context_binding(events[-1], context_rows)
            replacement = events[0].payload.get("replacement_user_uuid")
            is_edit = events[0].type == "turn_rewrite" and replacement is not None
            if is_edit and not any(
                e.type == "user_message" and e.uuid == replacement for e in events[1:]
            ):
                raise SessionPersistError("编辑缺少对应的新输入")
            with (
                observe_session_file("append", session_id) as observation,
                observation.locked(self._append_lock(path, session_id)) as f,
            ):
                binary = cast(BinaryIO, f)
                with observation.phase("boundary"):
                    before = self._handle_version(binary, path)
                    activity_token = None
                    if directory is not None and not update_list:
                        with suppress(OSError):
                            activity_token = file_fingerprint(binary)
                    self._validate_writer_version(session_id, before)
                    known_clean = self._writer_versions.get(session_id) == (before, True)
                    recovery_check = self._recovery_checks.before_append(session_id, binary)
                    recovery = (
                        events[0].type == "rollout_segment"
                        and events[0].payload.get("starts_after_corruption") is True
                    )
                    if not known_clean and not recovery:
                        self._validate_append_tail(binary)
                    binary.seek(0, os.SEEK_END)
                    clean_boundary = True
                    if binary.tell():
                        binary.seek(-1, os.SEEK_END)
                        if binary.read(1) != b"\n":
                            clean_boundary = False
                    binary.seek(0, os.SEEK_END)
                    chunks = encoded if clean_boundary else [b"\n", *encoded]
                try:
                    intent = None
                    if is_edit:
                        intent = edit_journal.publish(
                            path,
                            binary,
                            session_id=session_id,
                            operation=events[0].uuid,
                            size=before[2],
                            verified_digest=self._source_digests.digest(session_id, before),
                            chunks=chunks,
                        )
                    with observation.phase("write_flush"):
                        for data in chunks:
                            observation.byte_count += binary.write(data)
                        binary.flush()
                    with observation.phase("fsync"):
                        os.fsync(binary.fileno())
                        if intent is not None:
                            edit_journal.complete(intent)
                except OSError:
                    self._note_write_failure(session_id, path, binary, before, chunks, is_edit)
                    raise
                with observation.phase("version"):
                    after = self._handle_version(binary, path)
                    if recovery_check is not None:
                        if clean_boundary and can_project and not recovery:
                            recovery_check.appended(binary, events, encoded)
                        else:
                            recovery_check = None
                    try:
                        self._configuration.advance(session_id, before, after, events)
                        if clean_boundary:
                            self._activity_times.advance(
                                session_id,
                                before,
                                after,
                                events,
                                previous_fingerprint=activity_token,
                                fingerprint=file_fingerprint(binary)
                                if directory is not None
                                else None,
                            )
                    except Exception as exc:
                        observe_query_maintenance_failure(session_id, exc)
                    if session_id in self._writer_versions:
                        self._writer_versions[session_id] = (after, True)
                    # Capture durable bytes before another local append can overtake them.
                    try:
                        self._source_digests.advance(
                            session_id,
                            before,
                            after,
                            encoded,
                            clean_boundary=clean_boundary,
                        )
                        self._execution_cache.receipts.record(
                            session_id,
                            before,
                            after,
                            encoded[0]
                            if clean_boundary
                            and session_id in self._writer_versions
                            and len(events) == 1
                            and events[0].type == "user_input_received"
                            and events[0].meta.get("request_fingerprint")
                            else None,
                        )
                        self._checkpoints.appended(session_id, before, after, events, encoded)
                        self._business_builds.appended(
                            session_id,
                            before,
                            after,
                            events,
                            encoded,
                            clean_boundary and can_project,
                        )
                    except Exception as exc:
                        self._source_digests.discard(session_id)
                        observe_query_maintenance_failure(session_id, exc)
        except LockException as e:
            self._source_digests.discard(session_id)
            raise SessionPersistError(
                f"获取会话文件写锁超时 ({_LOCK_TIMEOUT_SECONDS}s): {session_id}: {e}"
            ) from e
        except OSError as e:
            self._source_digests.discard(session_id)
            raise SessionPersistError(f"追加事件失败: {path}: {e}") from e
        try:
            self._recovery_checks.complete(
                session_id,
                path,
                recovery_check,
                written=True,
                publish=events[-1].payload.get("source") != "startup_reconciliation",
            )
            self._advance_read_caches(
                path, session_id, before, after, events, clean_boundary and can_project
            )
        except Exception as exc:
            # Persistence already succeeded. A disposable projection must never
            # report a failed append (which could make its caller append twice).
            self._query_cache.discard(session_id)
            with self._summary_lock:
                self._summary_cache.pop(path, None)
                self._activity_cache.pop(path, None)
            observe_query_maintenance_failure(session_id, exc)
        if clean_boundary and can_project:
            try:
                self._business_index.advance(
                    session_id,
                    before,
                    after,
                    events,
                    is_current=lambda: self._source_version(path) == after,
                    encoded=encoded,
                )
            except AlreadyLocked:
                observe_query_maintenance_deferred(session_id, projection_kind="business")
            except Exception as exc:
                observe_query_maintenance_failure(session_id, exc)
        return _JournalAppend(before, after, encoded, clean_boundary, can_project)

    def _advance_read_caches(
        self,
        path: Path,
        session_id: str,
        before: SourceVersion,
        after: SourceVersion,
        events: list[Event],
        clean_boundary: bool,
    ) -> None:
        # Never hold the file lock while updating an in-process projection.
        cached = self._query_cache.get(session_id, before)
        invalidates = any(
            e.type
            in {
                "turn_rewrite",
                "persona_change",
                "model_change",
                "model_config_change",
                "channel_change",
            }
            for e in events
        )
        if (
            clean_boundary
            and not invalidates
            and cached is not None
            and not cached.load_diagnostics.parse_error_count
        ):
            updated = cached.appended(events, after)
            self._query_cache.put(updated, is_current=lambda: self._source_version(path) == after)
        else:
            self._query_cache.discard(session_id)
        rewrite_changes_config = self._business_index.rewrite_changes_config(
            session_id, before, events
        )
        with self._summary_lock:
            if rewrite_changes_config:
                self._summary_cache.pop(path, None)
            summary_entry = self._summary_cache.get(path)
            if clean_boundary and summary_entry is not None and summary_entry[0] == before:
                summary = summary_entry[1]
                for event in events:
                    if event.type in {"user_message", "user_input_received", "assistant_message"}:
                        summary = replace(summary, updated_at=event.ts)
                    config = self._event_model_config(event)
                    if config is not None:
                        summary = replace(
                            summary, model=config.model_id, reasoning_preset=config.reasoning_preset
                        )
                if self._source_version(path) == after:
                    self._summary_cache[path] = (after, summary)
            activity_entry = self._activity_cache.get(path)
            if clean_boundary and activity_entry is not None and activity_entry[0] == before:
                activity = activity_entry[1]
                for event in events:
                    if event.type in {"user_message", "user_input_received", "assistant_message"}:
                        activity = replace(activity, updated_at=event.ts)
                if self._source_version(path) == after:
                    self._activity_cache[path] = (after, activity)

    def acquire_writer_lease(self, session_id: str) -> SessionWriterLease:
        if self._existing_path(session_id) is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        path = self._writer_lease_path(session_id)
        lock = portalocker.Lock(
            path,
            "a",
            encoding="utf-8",
            timeout=0.0,
            flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
        )
        try:
            handle = lock.acquire()
        except LockException as exc:
            raise SessionWriterConflictError(
                f"session 已由另一个 Bridge 持有写入 lease: {session_id}"
            ) from exc
        try:
            source = self._existing_path(session_id)
            if source is None:
                raise SessionNotFoundError(f"会话不存在: {session_id}")
            self._writer_versions[session_id] = (self._source_version(source), False)
        except BaseException:
            lock.release()
            raise

        def validate() -> None:
            try:
                actual = self._source_version(source)
            except SessionNotFoundError as exc:
                # This is an invalid resident writer, not an absent cold session
                # that an execution adapter may safely auto-create.
                raise SessionWriterConflictError("驻留会话文件已删除，不能自动重建") from exc
            self._validate_writer_version(session_id, actual)

        def released() -> None:
            self._writer_versions.pop(session_id, None)
            self._uncertain_writes.pop(session_id, None)

        return _PortalockerWriterLease(lock, handle, validate, released)

    def _validate_writer_version(self, session_id: str, actual: SourceVersion) -> None:
        if session_id in self._uncertain_writes:
            raise SessionWriterConflictError("本地写入尚未确认，请重新打开会话")
        expected = self._writer_versions.get(session_id)
        if expected is not None and expected[0] != actual:
            raise SessionWriterConflictError(
                f"驻留会话文件已被外部修改，拒绝继续使用旧运行态: {session_id}"
            )

    def delete_writer_lease(self, session_id: str) -> None:
        path = self._writer_lease_path(session_id)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise SessionPersistError(f"删除 session writer lease 失败: {path}: {exc}") from exc

    def load(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        records, diagnostics, version, _count = self._read_records(
            session_id, cancel_check=cancel_check
        )
        session = Session.from_events([event for _, event in records])
        session.load_diagnostics = diagnostics
        session.loaded_source_version = version
        return session

    def can_reuse_loaded(self, session: Session) -> bool:
        path = self._existing_path(session.session_id)
        return (
            session.loaded_source_version is not None
            and path is not None
            and session.loaded_source_version == self._source_version(path)
        )

    def load_verified_business(
        self, session_id: str, *, cancel_check: CancelCheck = None
    ) -> Session:
        return self.load_business(session_id, cancel_check=cancel_check, verify_source=True)

    def load_business(
        self, session_id: str, *, cancel_check: CancelCheck = None, verify_source: bool = False
    ) -> Session:
        # Maintenance (including orphan recovery) must not build a persistent
        # chat index for every unopened session. Read only the business journal.
        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        if not verify_source:
            try:
                indexed = self._business_index.read_existing(
                    session_id, self._source_version(path), cancel_check
                )
                if indexed is not None and self.can_reuse_loaded(indexed):
                    return indexed
            except (OSError, sqlite3.Error, SessionCorruptError, ValueError):
                check_cancel(cancel_check)
        records, diagnostics, version, _ = self._read_records(
            session_id, query_only=True, cancel_check=cancel_check
        )
        session = Session.from_events([event for _, event in records])
        session.load_diagnostics = diagnostics
        session.loaded_source_version = version
        return session

    def load_execution(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        from .execution_loading import load_execution_session

        session = self.read_checkpoint(session_id, cancel_check=cancel_check)
        if session is not None:
            return session
        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        version = self._source_version(path)
        self._execution_cache.note_checkpoint_miss(session_id)
        if (
            not self._checkpoints.path(session_id).exists()
            and self.legacy_execution_path(session_id).is_file()
        ):
            cached = self._execution_cache.try_load(
                session_id,
                source_version=version,
                read_source=lambda: self._hash_source(path, cancel_check),
                read_revision=lambda end: self._snapshot_revision(path, cancel_check, end),
                history=ColdHistory(path, version),
                is_current=lambda: self._source_version(path) == version,
                cancel_check=cancel_check,
            )
            if cached is not None:
                # Legacy references can locate old values. They must not be
                # their own evidence during independent journal verification.
                try:
                    self._business_index.attach_existing(cached, version, path, cancel_check)
                except HistoryRecoveryError as exc:
                    check_cancel(cancel_check)
                    self._execution_cache.note_checkpoint_miss(session_id)
                    observe_query_maintenance_failure(session_id, exc)
                else:
                    self.bind_execution_projection(cached)
                    return cached
        state = SessionReadState()

        def read(current: SessionReadState) -> Iterator[Event]:
            nonlocal state
            state = current
            return self._iter_with_recall(session_id, current, cancel_check=cancel_check)

        shared = self._receipt_execution.take(
            session_id, path, version, self._execution_cache.receipts, cancel_check
        )
        if shared is None:
            session = load_execution_session(
                read,
                cancel_check=cancel_check,
                source_path=path,
            )
        else:
            session, state = shared
        self.bind_execution_projection(session)
        restored = session.restored_rollout
        if (
            state.checkpoint_end
            and state.source_version == version
            and not state.diagnostics.parse_error_count
            and restored
            and restored.commit
            and restored.disposition
            not in {"corrupt_committed_history", "incompatible_rollout_schema"}
        ):
            try:
                with self._read_lock(path, cancel_check) as source:
                    if self._handle_version(source, path) == version:
                        base = revision(source, version, state.checkpoint_end)
                        self._checkpoints.store(
                            session_id,
                            version,
                            state.checkpoint_start,
                            state.checkpoint_end,
                            base,
                            state.checkpoint_parent,
                        )
                        self._checkpoints.restored(
                            session_id,
                            version,
                            state.checkpoint_end,
                            state.checkpoint_row,
                            state.last_commit,
                        )
            except (OSError, ValueError, LockException) as exc:
                check_cancel(cancel_check)
                observe_query_maintenance_failure(session_id, exc)
        return session

    def read_checkpoint(
        self, session_id: str, *, cancel_check: CancelCheck = None
    ) -> Session | None:
        """Recover only from the current journal, never from a legacy snapshot."""
        from .checkpoint_reader import load_checkpoint

        started = perf_counter()
        cancel_check = sticky_cancellation(cancel_check)
        check_cancel(cancel_check)
        path = self._existing_path(session_id)
        if path is None:
            return None
        version = self._source_version(path)
        marker = self._checkpoints.read(session_id, version)
        if marker is None:
            return None
        start, end = marker.start, marker.end
        try:
            with self._read_lock(path, cancel_check) as source:
                if self._handle_version(source, path) != version:
                    return None
                prefix = revision(source, version, end)
                if prefix.anchor != marker.anchor:
                    return None
                current = prefix if end == version[2] else revision(source, version, version[2])
            business = self._business_index
            session = business.read_execution(session_id, version, cancel_check, source_path=path)
            if session is None:
                advanced = business.catch_up(session_id, version, path, cancel_check)
                if not advanced and not admission.requested(session_id):
                    advanced = self._history_version(session_id, cancel_check) == version
                if advanced:
                    session = business.read_execution(
                        session_id, version, cancel_check, source_path=path
                    )
            if session is None or session.session_id != session_id:
                return None
            location = business.segment_location(session_id, version, cancel_check)
            if location is not None and location.offset != start:
                location = None
            result = load_checkpoint(
                session=session,
                path=path,
                version=version,
                cancel_check=cancel_check,
                offset=start if location is not None else None,
                location=location,
                max_offset=end,
                proven_parent=marker.parent if location is not None else None,
            )
            if (
                result is None
                or result.commit_end != end
                or result.offset != start
                or self._source_version(path) != version
            ):
                return None
        except (
            OSError,
            sqlite3.Error,
            LockException,
            SessionCorruptError,
            SessionPersistError,
            TypeError,
            KeyError,
            IndexError,
            OverflowError,
            ValueError,
            SessionHistoryChanged,
            SessionIndexBusyError,
        ) as exc:
            check_cancel(cancel_check)
            observe_query_maintenance_failure(session_id, exc)
            return None
        session.restored_rollout = result.restored
        session.execution_snapshot_digest = current.token
        self._checkpoints.restored(session_id, version, end, result.tail_rows, result.last_commit)
        self._execution_cache.note_checkpoint_hit(
            session_id,
            read_bytes=result.read_bytes
            + prefix.bytes_read
            + (current.bytes_read if current is not prefix else 0),
            tail_bytes=result.tail_bytes,
            tail_rows=result.tail_rows,
            elapsed_ms=(perf_counter() - started) * 1000,
        )
        self.bind_execution_projection(session)
        return session

    def session_head(self, session_id: str) -> Session:
        """Immutable identity/origin only; no summary enumeration or history read."""
        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        with path.open("r", encoding="utf-8") as source:
            return Session.from_events([Event.from_jsonl(source.readline())])

    def composer_session(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        """Configuration only. Never load history, rebuild an index or restore execution."""
        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        version = self._source_version(path)
        cached = self._configuration.read(session_id, version)
        if cached is not None:
            return cached
        session = read_configuration(path, version, cancel_check)
        if self._source_version(path) != version:
            raise ValueError("History changed; reload the session configuration")
        try:
            self._configuration.publish(session, version)
        except OSError as exc:
            observe_query_maintenance_failure(session_id, exc)
        return session

    def assistant_message_versions(self, session_id: str, message_ids: set[str]) -> dict[str, str]:
        path = self._existing_path(session_id)
        if not message_ids or path is None:
            return {}
        for _ in range(2):
            version = self._source_version(path)
            try:
                indexed = self._business_index.assistant_messages_by_id(
                    session_id, version, message_ids
                )
            except (OSError, sqlite3.Error, SessionCorruptError):
                indexed = None
            versions = (
                _assistant_versions(indexed.values())
                if indexed is not None
                else _legacy_assistant_versions(path, version, frozenset(message_ids))
            )
            if self._source_version(path) == version:
                return dict(versions)
        # A subsequent heartbeat can validate against the new journal.
        return {}

    def history_window(
        self,
        session_id: str,
        *,
        turn_limit: int,
        before: str | None = None,
        history_epoch: str | None = None,
        anchor_event_uuid: str | None = None,
        cancel_check: CancelCheck = None,
    ) -> HistoryWindow:
        """Lazy display reader. Absence of a derived index never triggers a full rebuild."""
        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        version = self._source_version(path)
        if anchor_event_uuid is not None:
            window = read_window(
                path,
                version,
                turn_limit=turn_limit,
                anchor_event_uuid=anchor_event_uuid,
                history_epoch=history_epoch,
                cancel_check=cancel_check,
            )
            if self._source_version(path) != version:
                raise ValueError("History changed; reload the latest page")
            return window
        # Use existing compatible indexes, but do not wait behind maintenance.
        if not (before and before.startswith("tail-")):
            try:
                page = self._business_index.page_nowait(
                    session_id,
                    version,
                    turn_limit=turn_limit,
                    before=before,
                    history_epoch=history_epoch,
                    cancel_check=cancel_check,
                )
            except (OSError, sqlite3.Error, LockException):
                page = None
            if page is not None:
                with path.open("r", encoding="utf-8") as source:
                    head = Session.from_events([Event.from_jsonl(source.readline())])
                if self._source_version(path) != version:
                    raise ValueError("History changed; reload the latest page")
                return HistoryWindow(
                    session_id,
                    page.active_events,
                    page.history_cursor,
                    page.history_epoch,
                    page.recovery,
                    head.origin_kind == "inner_world",
                )
            if before is not None:
                raise ValueError("History changed; reload the latest page")
        try:
            cached = self._business_index.tail_nowait(
                session_id,
                version,
                turn_limit=turn_limit,
                before=before,
                history_epoch=history_epoch,
                cancel_check=cancel_check,
            )
        except (OSError, sqlite3.Error):
            cached = None

        if isinstance(cached, HistoryWindow):
            if self._source_version(path) != version:
                raise ValueError("History changed; reload the latest page")
            with path.open("rb") as handle:
                token = file_fingerprint(handle)
            if token is not None and (
                cached.source_fingerprint is None or tuple(token) == cached.source_fingerprint
            ):
                return cached
            cached = None
        result = read_window(
            path,
            version,
            turn_limit=turn_limit,
            before=before,
            history_epoch=history_epoch,
            cancel_check=cancel_check,
            checkpoint=cached,
        )

        if result.source_fingerprint is None:
            if self._source_version(path) != version:
                raise ValueError("History changed; reload the latest page")
            return result
        token = list(result.source_fingerprint)
        with path.open("rb") as pinned:

            def still_current() -> bool:
                return self._source_version(path) == version and file_fingerprint(pinned) == token

            try:
                self._business_index.remember_tail(result, before, still_current, cancel_check)
            except (OSError, sqlite3.Error, LockException) as exc:
                observe_query_maintenance_failure(session_id, exc)
            if not still_current():
                raise ValueError("History changed; reload the latest page")
        return result

    def _journal_revision(self, path: Path, expected: SourceVersion) -> Revision:
        with self._read_lock(path, None) as source:
            actual = self._handle_version(source, path)
            if actual != expected:
                raise ValueError("history_changed")
            return revision(source, actual, actual[2])

    @contextmanager
    def _snapshot_revision(
        self, path: Path, cancel_check: CancelCheck, end: int
    ) -> Iterator[tuple[Revision, Revision, Iterator[bytes]]]:
        with self._read_lock(path, cancel_check) as locked:
            version = self._handle_version(locked, path)
            base = revision(locked, version, end)
            current = base if end == version[2] else revision(locked, version, version[2])
            descriptor = os.dup(locked.fileno())
        with os.fdopen(descriptor, "rb") as source:
            check_cancel(cancel_check)
            source.seek(end)
            chunks = self._read_snapshot_bytes(source, version[2] - end, cancel_check)
            yield base, current, self._snapshot_lines(chunks)
        check_cancel(cancel_check)

    def _hash_source(
        self, path: Path, cancel_check: CancelCheck
    ) -> tuple[SourceVersion, SourceHasher]:
        with self._read_lock(path, cancel_check) as locked:
            version = self._handle_version(locked, path)
            descriptor = os.dup(locked.fileno())
        digest = sha256()
        with os.fdopen(descriptor, "rb") as source:
            for chunk in self._read_snapshot_bytes(source, version[2], cancel_check):
                digest.update(chunk)
        check_cancel(cancel_check)
        return version, digest

    def legacy_execution_path(self, session_id: str) -> Path:
        return self._execution_cache.path(session_id)

    def checkpoint_growth(self, session_id: str) -> tuple[int, int] | None:
        path = self._existing_path(session_id)
        if path is None:
            return None
        return self._checkpoints.growth(session_id, self._source_version(path))

    def confirm_checkpoint(self, session_id: str, commit_id: str) -> None:
        """After fsync, remember only a byte range and its source evidence."""
        path = self._existing_path(session_id)
        if path is None:
            return
        version = self._source_version(path)
        boundary = self._checkpoints.confirmed(session_id, version, commit_id)
        if boundary is not None:
            start, parent = boundary
            base = self._journal_revision(path, version)
            self._checkpoints.store(session_id, version, start, version[2], base, parent)

    def execution_cache_observation(self, session_id: str) -> Any:
        return self._execution_cache.observation(session_id)

    def revalidate_execution_snapshot(
        self, session: Session, *, cancel_check: CancelCheck = None
    ) -> bool:
        expected = getattr(session, "execution_snapshot_digest", None)
        if expected is None:
            return True
        path = self._existing_path(session.session_id)
        if path is None:
            return False
        started = perf_counter()
        if expected.startswith("edges-v1:"):
            read_bytes = 0
            try:
                with self._read_lock(path, cancel_check) as source:
                    version = self._handle_version(source, path)
                    current = revision(source, version, version[2])
                    read_bytes = current.bytes_read
                    valid = (
                        version == session.loaded_source_version
                        and current.token == expected
                        and self._source_version(path) == version
                    )
            except (OSError, ValueError):
                check_cancel(cancel_check)
                valid = False
            if not valid:
                self._source_digests.discard(session.session_id)
            self._execution_cache.note_lease_verification(
                session.session_id,
                (perf_counter() - started) * 1000,
                read_bytes,
                valid,
            )
            return valid
        version, digest = self._hash_source(path, cancel_check)
        valid = (
            version == session.loaded_source_version
            and digest.hexdigest() == expected
            and self._source_version(path) == version
        )
        if valid:
            self._source_digests.accept(session.session_id, version, digest)
        else:
            self._source_digests.discard(session.session_id)
        self._execution_cache.note_lease_verification(
            session.session_id,
            (perf_counter() - started) * 1000,
            version[2],
            valid,
        )
        return valid

    def bind_execution_projection(self, session: Session) -> None:
        session_id = session.session_id

        def journal() -> Iterator[Event]:
            state = SessionReadState()
            yield from self.iter_events(session_id, state)
            path = self._existing_path(session_id)
            if path is None or self._source_version(path) != state.source_version:
                raise SessionPersistError("会话在历史前缀读取期间发生变化")
            assert state.source_version is not None
            self._validate_writer_version(session_id, state.source_version)

        session.journal_reader = journal
        if self._append_projection is None:
            self._append_projection = AppendProjection()
        projection = self._append_projection
        session.project_append = lambda event: projection.take(session_id, event)
        session.events[:] = [
            event for event in session.events if event.type not in ROLLOUT_EVENT_TYPES
        ]

    def cancellable_load(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        return self.load(session_id, cancel_check=cancel_check)

    @staticmethod
    def _version(info: os.stat_result) -> SourceVersion:
        return version_of(info)

    def _source_version(self, path: Path) -> SourceVersion:
        try:
            # A size captured halfway through an edit is not a valid snapshot.
            # Bracket the intent check with two stats, including the race where
            # the writer removed the intent just after the first stat.
            before = self._version(path.stat())
            edit_journal.recover_if_needed(path, timeout=_LOCK_TIMEOUT_SECONDS)
            if self._version(path.stat()) == before:
                return before
            with self._read_lock(path, None) as handle:
                return self._handle_version(handle, path)
        except FileNotFoundError as exc:
            raise SessionNotFoundError("会话文件已删除") from exc
        except OSError as exc:
            raise SessionPersistError("读取会话文件属性失败") from exc

    def _handle_version(self, handle: BinaryIO, path: Path) -> SourceVersion:
        try:
            return self._version(os.fstat(handle.fileno()))
        except io.UnsupportedOperation:
            # File-like test adapters have no OS descriptor.
            return self._source_version(path)

    @contextmanager
    def _read_lock(self, path: Path, cancel_check: CancelCheck) -> Iterator[BinaryIO]:
        edit_journal.recover_if_needed(path, timeout=_LOCK_TIMEOUT_SECONDS)
        with self._shared_file(path, cancel_check) as handle:
            if edit_journal.pending_path(path).exists():
                # A writer exited between recovery and acquiring the shared lock.
                # Never upgrade a reader lock in-place or expose the torn edit.
                raise SessionPersistError("会话编辑尚未完成，请重试")
            yield handle

    @contextmanager
    def _shared_file(self, path: Path, cancel_check: CancelCheck) -> Iterator[BinaryIO]:
        if cancel_check is None:
            with portalocker.Lock(
                path,
                "rb",
                flags=portalocker.LOCK_SH | portalocker.LOCK_NB,
                timeout=_LOCK_TIMEOUT_SECONDS,
            ) as handle:
                yield cast(BinaryIO, handle)
            return
        # Short acquisition attempts let cancellation interrupt a contended writer.
        deadline = monotonic() + _LOCK_TIMEOUT_SECONDS
        lock = portalocker.Lock(
            path,
            "rb",
            flags=portalocker.LOCK_SH | portalocker.LOCK_NB,
            timeout=0.05,
            check_interval=0.01,
        )
        while True:
            check_cancel(cancel_check)
            try:
                handle = lock.acquire()
                break
            except LockException:
                if monotonic() >= deadline:
                    raise
        try:
            check_cancel(cancel_check)
            yield cast(BinaryIO, handle)
        finally:
            lock.release()

    def _read_records(
        self,
        session_id: str,
        *,
        query_only: bool = False,
        cancel_check: CancelCheck = None,
    ) -> tuple[list[tuple[int, Event]], SessionLoadDiagnostics, SourceVersion, int]:
        state = SessionReadState()
        records = [
            (index, event)
            for index, event in enumerate(
                self.iter_events(
                    session_id,
                    state,
                    cancel_check=cancel_check,
                    materialize_rollout=not query_only,
                )
            )
            if not query_only or event.type not in ROLLOUT_EVENT_TYPES
        ]
        assert state.source_version is not None
        # Explicit full-history callers (e.g. CLI open) bind and validate this
        # projection without first calling load_execution. Retain its budget,
        # but do not certify an unvalidated prefix for a later fast read.
        if not query_only and state.checkpoint_end and not state.diagnostics.parse_error_count:
            self._checkpoints.restored(
                session_id, state.source_version, state.checkpoint_end, state.checkpoint_row
            )
        return records, state.diagnostics, state.source_version, state.event_count

    def iter_events(
        self,
        session_id: str,
        state: SessionReadState,
        *,
        cancel_check: CancelCheck = None,
        materialize_rollout: bool = True,
        receipt_tail: BuildTail | None = None,
    ) -> Iterator[Event]:
        """Expose the committed projection, retaining raw offsets for receipt indexing."""
        source = self._iter_journal(
            session_id,
            state,
            cancel_check=cancel_check,
            materialize_rollout=materialize_rollout,
            receipt_tail=receipt_tail,
        )
        if receipt_tail is not None:
            # This index records physical offsets and identities only. It must
            # include abandoned rows too and never serves context to execution.
            yield from source
            return
        if materialize_rollout and admission.requested(session_id):
            source = self._business_index.prime_receipts(
                session_id,
                source,
                state,
                is_current=lambda: self.reader.version(session_id) == state.source_version,
                cancel_check=cancel_check,
            )
        count = 0
        try:
            for event in committed_context_events(source):
                count += 1
                yield event
        finally:
            source.close()
        state.event_count = count

    def _iter_journal(
        self,
        session_id: str,
        state: SessionReadState,
        *,
        cancel_check: CancelCheck = None,
        materialize_rollout: bool = True,
        receipt_tail: BuildTail | None = None,
    ) -> Generator[Event]:
        """Read all physical rows, including unpublished data needed for maintenance."""
        cancel_check = sticky_cancellation(cancel_check)
        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        gaps = _JournalGaps()
        event_count = 0
        pending_window: tuple[str, int] | None = None
        decoder = RolloutDecoder()
        digest = sha256()
        try:
            with (
                observe_session_file("load", session_id) as observation,
                ExitStack() as snapshot_handles,
            ):
                chunks: Iterable[bytes]
                snapshot: BinaryIO | None = None
                with observation.locked(self._read_lock(path, cancel_check)) as f:
                    binary = cast(BinaryIO, f)
                    version = self._handle_version(binary, path)
                    state.source_version = version
                    recovery_check = self._recovery_checks.observe(binary)
                    try:
                        descriptor = os.dup(binary.fileno())
                    except io.UnsupportedOperation:
                        # Adapters without a descriptor need an owned snapshot
                        # while locked. Real files stream a pinned prefix.
                        chunks = list(self._read_snapshot_bytes(binary, version[2], cancel_check))
                    else:
                        try:
                            snapshot = os.fdopen(descriptor, "rb")
                        except BaseException:
                            os.close(descriptor)
                            raise
                        snapshot_handles.enter_context(snapshot)
                if snapshot is not None:
                    chunks = self._read_snapshot_bytes(snapshot, version[2], cancel_check)
                if receipt_tail is not None:
                    chunks = chain(
                        chunks, self._business_builds.receipt_chunks(receipt_tail, state)
                    )
                # Read and parse incrementally outside the file lock. Keep the
                # descriptor alive through the last parsed record.
                with observation.parsing(), observation.phase("stream_read_parse"):
                    offset = 0
                    for lineno, line in enumerate(self._snapshot_lines(chunks), start=1):
                        check_cancel(cancel_check)
                        state.record_offset = offset
                        state.record_size = len(line)
                        state.record_sha256 = None
                        offset += len(line)
                        digest.update(line)
                        observation.byte_count += len(line)
                        if not line.strip():
                            continue
                        try:
                            event = Event.from_jsonl(line.decode("utf-8"))
                        except (UnicodeDecodeError, SessionCorruptError):
                            gaps.broken(lineno, len(line))
                            continue
                        event = decoder.decode(event, materialize=materialize_rollout)
                        if needs_row_digest(event.type, len(line)):
                            state.record_sha256 = sha256(line).hexdigest()
                        gaps.parsed(event)
                        if event_count == 0:
                            Session.from_events([event])
                        if recovery_check is not None:
                            recovery_check.include(event)
                        event_count += 1
                        if state.checkpoint_end:
                            state.checkpoint_row += 1
                        if event.type == "rollout_segment":
                            pending_window = (
                                (event.uuid, state.record_offset)
                                if event.meta.get("independent_window") is True
                                else None
                            )
                        if event.type == "rollout_commit":
                            if (
                                pending_window
                                and event.meta.get("independent_window") is True
                                and pending_window[0] == event.payload.get("segment_id")
                            ):
                                state.checkpoint_start = pending_window[1]
                                state.checkpoint_end = offset
                                state.checkpoint_parent = state.last_commit
                                state.checkpoint_row = 0
                            state.last_commit = (state.record_offset, event.uuid)
                            pending_window = None
                        yield event
                    diagnostics = gaps.finish(path)
                    if not event_count:
                        Session.from_events([])
        except LockException as e:
            check_cancel(cancel_check)
            raise SessionPersistError(
                f"获取会话文件读锁超时 ({_LOCK_TIMEOUT_SECONDS}s): {path}: {e}"
            ) from e
        except OSError as e:
            check_cancel(cancel_check)
            raise SessionPersistError(f"读取会话文件失败: {path}: {e}") from e
        check_cancel(cancel_check)
        state.diagnostics = diagnostics
        state.event_count = event_count
        state.physical_event_count = event_count
        if self._source_version(path) == state.source_version:
            # A receipt builder may have appended rows to its stream after
            # taking the snapshot. The original token only proves that prefix.
            if not diagnostics.parse_error_count and offset == version[2]:
                self._recovery_checks.complete(session_id, path, recovery_check)
            self._source_digests.accept(session_id, state.source_version, digest)

    @staticmethod
    def _read_snapshot_bytes(
        binary: BinaryIO, length: int, cancel_check: CancelCheck
    ) -> Iterator[bytes]:
        remaining = length
        offset = binary.tell() if os.name == "nt" and length else 0
        delays = iter((0.01, 0.02, 0.04, 0.08))
        while remaining:
            check_cancel(cancel_check)
            try:
                chunk = binary.read(min(1024 * 1024, remaining))
            except PermissionError as exc:
                # On Windows, a concurrent receipt fsync can briefly lock the
                # pinned bytes after we released the shared lock. Rewind only
                # the failed chunk on this handle, never reopen by path.
                if os.name != "nt" or exc.errno != errno.EACCES:
                    raise
                check_cancel(cancel_check)
                delay = next(delays, None)
                if delay is None:
                    raise
                sleep(delay)
                check_cancel(cancel_check)
                binary.seek(offset)
                continue
            if not chunk:
                raise SessionPersistError("会话快照在读取完成前被截断")
            yield chunk
            offset += len(chunk)
            remaining -= len(chunk)

    @staticmethod
    def _snapshot_lines(chunks: Iterable[bytes]) -> Iterator[bytes]:
        """Preserve splitlines semantics, including CRLF across chunk boundaries."""
        # A single tool result can span many chunks. Join its parts just once
        # instead of copying and scanning the entire unfinished row each time.
        pending: list[bytes] = []
        for chunk in chunks:
            if not chunk:
                continue
            lines = chunk.splitlines(keepends=True)
            if pending:
                if pending[-1].endswith(b"\r") and not chunk.startswith(b"\n"):
                    yield b"".join(pending)
                elif len(lines) == 1 and not chunk.endswith(b"\n"):
                    pending.append(chunk)
                    continue
                else:
                    pending.append(lines[0])
                    lines[0] = b"".join(pending)
                pending.clear()
            if lines and (not lines[-1].endswith(b"\n")):
                pending.append(lines.pop())
            yield from lines
        if pending:
            yield b"".join(pending)

    def query(self, session_id: str, *, cancel_check: CancelCheck = None) -> SessionQuerySnapshot:
        with observe_session_query(session_id) as observation:
            return self._query_snapshot(session_id, sticky_cancellation(cancel_check), observation)

    def _iter_with_recall(
        self,
        session_id: str,
        state: SessionReadState,
        *,
        cancel_check: CancelCheck = None,
        business_tail: BuildTail | None = None,
    ) -> Generator[Event]:
        """Share the committed stream and its offsets with execution or full history reads."""
        from .execution_loading import close_iterator

        cancel_check = sticky_cancellation(cancel_check)
        source = self.iter_events(
            session_id, state, cancel_check=cancel_check, materialize_rollout=business_tail is None
        )
        with close_iterator(source):
            yield from self._prime_projections(
                session_id, source, state, cancel_check, business_tail=business_tail
            )

    def _prime_projections(
        self,
        session_id: str,
        source: Iterator[Event],
        state: SessionReadState,
        cancel_check: CancelCheck,
        *,
        business_tail: BuildTail | None = None,
    ) -> Iterator[Event]:
        from .business_index import execution_stage
        from .execution_loading import close_iterator

        def current() -> bool:
            return self.reader.version(session_id) == state.source_version

        records: Iterator[Event] = source
        if business_tail is not None:
            records = chain(source, self._business_builds.stream_catch_up(business_tail, state))
        elif not admission.requested(session_id):
            records = execution_stage.prime(
                self._business_index, session_id, source, state, current, cancel_check
            )
        with close_iterator(records):
            if not self.reader.prepare_automatic_recall:
                yield from records
                return
            yield from self._recall_index.prime(
                session_id, records, state, is_current=current, cancel_check=cancel_check
            )

    def query_recall(
        self,
        session_id: str,
        *,
        cancel_check: CancelCheck = None,
        position_ids: set[str] | None = None,
    ) -> SessionRecallSnapshot:
        with observe_session_query(session_id, projection_kind="recall") as observation:
            check_cancel(cancel_check)
            path = self._existing_path(session_id)
            if path is None:
                raise SessionNotFoundError(f"会话不存在: {session_id}")
            cancellation_errors: list[BaseException] = []

            def projection_cancel() -> None:
                try:
                    check_cancel(cancel_check)
                except BaseException as exc:
                    cancellation_errors.append(exc)
                    raise

            def read() -> SessionRecallSnapshot | None:
                try:
                    return self._recall_index.read(
                        session_id,
                        self._source_version(path),
                        projection_cancel,
                        **({"position_ids": position_ids} if position_ids is not None else {}),
                    )
                except (sqlite3.Error, OSError, LockException) as exc:
                    if cancellation_errors:
                        raise cancellation_errors[0] from None
                    check_cancel(cancel_check)
                    observe_query_maintenance_failure(session_id, exc)
                    return None

            cached = read()
            if cached is not None:
                observation.action = "hit"
                return cached
            with self._query_cache.building(session_id, cancel_check, observation=observation):
                cached = read()
                if cached is not None:
                    observation.action = "coalesced"
                    return cached
                observation.action = "rebuilt"
                # A current business projection already has the committed order,
                # including inactive IDs. Never *build* it just to answer recall.
                try:
                    projected = self._recall_index.read_business(
                        session_id, self._source_version(path), projection_cancel
                    )
                except (
                    sqlite3.Error,
                    OSError,
                    LockException,
                    SessionCorruptError,
                    ValueError,
                ) as exc:
                    if cancellation_errors:
                        raise cancellation_errors[0] from None
                    check_cancel(cancel_check)
                    observe_query_maintenance_failure(session_id, exc)
                    projected = None
                if projected is None:
                    builder = RecallBuilder()
                    state = SessionReadState()
                    for position, event in enumerate(
                        self.iter_events(
                            session_id, state, cancel_check=cancel_check, materialize_rollout=False
                        )
                    ):
                        builder.add(position, event)
                    snapshot = builder.snapshot(
                        count=state.event_count,
                        version=state.source_version,
                        diagnostics=state.diagnostics,
                    )
                    inactive = builder.inactive
                else:
                    snapshot, inactive = projected
                if snapshot.session_id != session_id:
                    raise SessionCorruptError("session recall identity mismatch")
                check_cancel(cancel_check)
                try:
                    observation.published = self._recall_index.publish(
                        snapshot,
                        inactive,
                        is_current=lambda: self._source_version(path) == snapshot.source_version,
                        cancel_check=projection_cancel,
                    )
                    observation.publish_reason = (
                        "stored" if observation.published else "source_changed"
                    )
                except (sqlite3.Error, OSError, LockException) as exc:
                    if cancellation_errors:
                        raise cancellation_errors[0] from None
                    check_cancel(cancel_check)
                    observation.published = False
                    observe_query_maintenance_failure(session_id, exc)
                if position_ids is not None:
                    selected_ids = position_ids | {event.uuid for event in snapshot.events}
                    snapshot = replace(
                        snapshot,
                        raw_event_indices={
                            uid: pos
                            for uid, pos in snapshot.raw_event_indices.items()
                            if uid in selected_ids
                        },
                    )
                return snapshot

    def diagnostic_stream(
        self, session_id: str, *, turn_limit: int | None, cancel_check: CancelCheck = None
    ) -> Iterator[dict[str, Any]]:
        from .diagnostic_export import stream_prefix

        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        with self._read_lock(path, cancel_check) as locked:
            version = self._handle_version(locked, path)
            descriptor = os.dup(locked.fileno())
        with os.fdopen(descriptor, "rb") as snapshot:
            for record in stream_prefix(snapshot, version[2], turn_limit, cancel_check):
                if record["kind"] == "coverage":
                    record["session_id"] = session_id
                yield record

    def diagnostic_export(
        self, session_id: str, *, turn_limit: int | None, cancel_check: CancelCheck = None
    ) -> dict[str, object]:
        events = []
        result: dict[str, object] = {}
        for record in self.diagnostic_stream(
            session_id, turn_limit=turn_limit, cancel_check=cancel_check
        ):
            if record["kind"] == "event":
                events.append(record["event"])
            elif record["kind"] == "coverage":
                result = {key: value for key, value in record.items() if key != "kind"}
        return {**result, "events": events}

    def _query_snapshot(
        self,
        session_id: str,
        cancel_check: CancelCheck,
        observation: SessionQueryObservation,
    ) -> SessionQuerySnapshot:
        check_cancel(cancel_check)
        path = self._existing_path(session_id)
        if path is None:
            observation.miss_reason = "missing"
            self._query_cache.discard(session_id)
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        cached = self._query_cache.get(
            session_id, self._source_version(path), observation=observation
        )
        if cached is not None:
            observation.action = "hit"
            observation.cache_source = "memory"
            check_cancel(cancel_check)
            return cached
        observation.action = "waiting"
        with self._query_cache.building(session_id, cancel_check, observation=observation):
            cached = self._query_cache.get(
                session_id, self._source_version(path), observation=observation
            )
            if cached is not None:
                observation.action = "coalesced"
                observation.cache_source = "memory"
                check_cancel(cancel_check)
                return cached
            # Full snapshots remain an explicit compatibility/maintenance read.
            # Bootstrap is shared with point/range reads and never stages a
            # second complete projection in memory before publishing the index.
            version = self._history_version(session_id, cancel_check, observation)
            disk = self._business_index.read(session_id, version, cancel_check)
            if disk is None:
                raise ValueError("history_changed")
            if observation.cache_source is None:
                observation.action = "hit"
                observation.cache_source = "persistent"
            self._query_cache.put(
                disk,
                is_current=lambda: self._source_version(path) == version,
                observation=observation,
            )
            return disk

    def discard_business_index(self, session_id: str) -> None:
        """Discard disposable data only; never change the authoritative journal."""
        self._query_cache.discard(session_id)
        self._business_index.delete(session_id)

    def _history_version(
        self,
        session_id: str,
        cancel_check: CancelCheck,
        observation: SessionQueryObservation | None = None,
        *,
        inputs_only: bool = False,
    ) -> SourceVersion:
        try:
            if observation is not None:
                return self._ensure_history_version(session_id, cancel_check, observation)
            with observe_session_query(session_id) as own:
                own.action = "hit"
                own.cache_source = "persistent"
                return self._ensure_history_version(
                    session_id, cancel_check, own, inputs_only=inputs_only
                )
        except AlreadyLocked as exc:
            check_cancel(cancel_check)
            raise SessionIndexBusyError("会话索引正在维护，请重试") from exc
        except sqlite3.Error as exc:
            check_cancel(cancel_check)
            if is_index_busy(exc):
                # A genuine miss can contend during the write-side bootstrap.
                # Leave its transaction rolled back and allow the caller to retry.
                raise SessionIndexBusyError("会话索引暂时繁忙，请重试") from exc
            raise SessionPersistError("会话索引暂不可用，请重试") from exc

    def _receipt_event_at(
        self, session_id: str, version: SourceVersion, offset: int, size: int
    ) -> Event:
        path = self._existing_path(session_id)
        if path is None or self._source_version(path) != version:
            raise SessionHistoryChanged()
        try:
            with self._read_lock(path, None) as handle:
                if self._handle_version(handle, path) != version:
                    raise SessionHistoryChanged()
                if offset < 0 or size <= 0 or offset + size > version[2]:
                    raise SessionCorruptError("invalid receipt position")
                handle.seek(offset)
                data = handle.read(size)
                if len(data) != size:
                    raise SessionHistoryChanged()
                return Event.from_jsonl(data.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise SessionCorruptError("invalid receipt encoding") from exc
        except (OSError, LockException) as exc:
            raise SessionPersistError("会话收件记录暂不可读") from exc

    def _rebuild_receipts(
        self,
        sid: str,
        path: Path,
        version: SourceVersion,
        state: SessionReadState,
        tail: BuildTail,
        cancel_check: CancelCheck,
    ) -> bool:
        """Use the physical read to prepare execution only when no fast path exists."""
        shared = None
        if (
            admission.is_submitting(sid)
            and self._checkpoints.read(sid, version) is None
            and not self.legacy_execution_path(sid).is_file()
        ):
            shared = self._receipt_execution.begin(
                sid,
                path,
                version,
                lambda events, progress, check: self._prime_projections(
                    sid, events, progress, check
                ),
            )

        def physical() -> Iterator[Event]:
            for event in self.iter_events(
                sid, state, cancel_check=cancel_check, materialize_rollout=False, receipt_tail=tail
            ):
                if shared is not None:
                    shared.offer(event, state)
                yield event

        sealed = False
        try:
            published = self._business_index.rebuild_receipts(
                sid,
                physical(),
                state,
                lambda: self._source_version(path) == state.source_version,
                cancel_check,
            )
            if shared is not None and published and state.source_version == version:
                try:
                    shared.seal(state, self._journal_revision(path, version).anchor)
                    sealed = True
                except (OSError, SessionPersistError, ValueError, LockException) as exc:
                    check_cancel(cancel_check)
                    observe_query_maintenance_failure(sid, exc)
            return published
        finally:
            if shared is not None and not sealed:
                shared.discard()

    def _ensure_history_version(
        self,
        session_id: str,
        cancel_check: CancelCheck,
        observation: SessionQueryObservation,
        *,
        inputs_only: bool = False,
    ) -> SourceVersion:
        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        version = self._source_version(path)
        checked_prefix: SourceVersion | None = None
        try:
            if self._business_index.matches(
                session_id, version, cancel_check, inputs_only=inputs_only
            ):
                return version
            # A transiently busy writer may have left a *verified* prefix.
            # Complete that prefix before staging another initial scan.
            if not inputs_only or self._business_builds.pending_publication(session_id) is None:
                if self._business_index.catch_up(session_id, version, path, cancel_check):
                    return version
                checked_prefix = version
        except sqlite3.Error as exc:
            check_cancel(cancel_check)
            if not is_index_corrupt(exc):
                raise
            observe_query_maintenance_failure(session_id, exc)
            self.discard_business_index(session_id)
        # Coalesce a same-process receipt lookup with its first validation, not
        # with an export. Other processes still have the bounded lock budget.
        if inputs_only:
            return self._receipt_version(
                session_id, path, cancel_check, observation, checked_prefix
            )
        # An ordinary point/page miss may bootstrap one session, but must not
        # allocate a full SessionQuerySnapshot or expand historical rollout.
        with self._business_index.building(session_id, cancel_check):
            version = self._source_version(path)
            if self._business_index.matches(session_id, version, cancel_check, upgrade=True):
                return version
            if self._checkpoints.read(session_id, version) is not None:
                from .business_index import receipt_reuse

                if receipt_reuse.rebuild(
                    self._business_index,
                    session_id,
                    path,
                    version,
                    cancel_check,
                    self._read_snapshot_bytes,
                ):
                    observation.action = "rebuilt"
                    observation.cache_source = "persistent"
                    observation.published = True
                    observation.publish_reason = "stored"
                    return version
            state = SessionReadState()
            with self._business_builds.capture(session_id) as tail:
                observation.action = "rebuilt"
                observation.cache_source = "journal"
                observation.published = self._business_index.rebuild_stream(
                    session_id,
                    version,
                    self._iter_with_recall(
                        session_id, state, cancel_check=cancel_check, business_tail=tail
                    ),
                    state,
                    lambda: self._source_version(path) == state.source_version,
                    cancel_check,
                )
                observation.publish_reason = "stored" if observation.published else "source_changed"
                if not observation.published:
                    raise SessionHistoryChanged()
            assert state.source_version is not None
            return state.source_version

    def _receipt_version(
        self,
        session_id: str,
        path: Path,
        cancel_check: CancelCheck,
        observation: SessionQueryObservation,
        checked_prefix: SourceVersion | None,
    ) -> SourceVersion:
        deadline = None
        while True:
            with self._query_cache.building(session_id, cancel_check, inputs_only=True):
                version = self._source_version(path)
                if self._business_index.matches(
                    session_id, version, cancel_check, inputs_only=True
                ):
                    return version
                with self._business_index.building(session_id, cancel_check):
                    version = self._source_version(path)
                    # A local writer can already have flushed this version but
                    # not yet advanced the index. Sample before the last probe
                    # so an intervening publication cannot be missed.
                    pending = self._business_builds.pending_publication(session_id)
                    if self._business_index.matches(
                        session_id, version, cancel_check, upgrade=True, inputs_only=True
                    ):
                        return version
                    if pending is None:
                        # Nonblocking publication may have skipped a busy index.
                        # A verified prefix can still cover just the missing suffix.
                        if checked_prefix != version and self._business_index.catch_up(
                            session_id, version, path, cancel_check
                        ):
                            return version
                        state = SessionReadState()
                        observation.action = "rebuilt"
                        observation.cache_source = "journal"
                        with self._business_builds.capture(
                            session_id, receipt_version=version
                        ) as tail:
                            observation.published = self._rebuild_receipts(
                                session_id, path, version, state, tail, cancel_check
                            )
                        if not observation.published:
                            raise SessionHistoryChanged()
                        assert state.source_version is not None
                        return state.source_version
            if deadline is None:
                deadline = monotonic() + _RECEIPT_PUBLICATION_WAIT
            try:
                self._business_builds.wait_for_publication(pending, deadline, cancel_check)
            except SessionPublicationBusyError:
                # The signal covers overlapping appends. A different writer
                # may still be active after this version was already published.
                check_cancel(cancel_check)
                version = self._source_version(path)
                if self._business_index.matches(
                    session_id, version, cancel_check, inputs_only=True
                ):
                    return version
                raise
            checked_prefix = None

    def query_page(
        self,
        session_id: str,
        *,
        turn_limit: int,
        before: str | None = None,
        history_epoch: str | None = None,
        cancel_check: CancelCheck = None,
    ) -> SessionHistoryPage:
        cancel_check = sticky_cancellation(cancel_check)
        return self._read_index_page(
            session_id,
            cancel_check,
            lambda version: self._business_index.page(
                session_id,
                version,
                turn_limit=turn_limit,
                before=before,
                history_epoch=history_epoch,
                cancel_check=cancel_check,
            ),
            changed="History changed; reload the latest page",
        )

    def query_messages(self, session_id: str, **kwargs: Any) -> MessagePage:
        """Read/count messages through the disposable index, without loading all bodies."""
        cancel_check = sticky_cancellation(kwargs.pop("cancel_check", None))
        return self._read_index_page(
            session_id,
            cancel_check,
            lambda version: self._business_index.message_page(
                session_id, version, cancel_check=cancel_check, **kwargs
            ),
            changed="history_changed",
        )

    def _read_index_page[T](
        self,
        session_id: str,
        cancel_check: CancelCheck,
        read: Callable[[SourceVersion], T],
        *,
        changed: str,
    ) -> T:
        version = self._history_version(session_id, cancel_check)
        try:
            result = retry_index_read(lambda: read(version), cancel_check)
        except (sqlite3.Error, SessionCorruptError) as exc:
            check_cancel(cancel_check)
            if isinstance(exc, sqlite3.Error) and not is_index_corrupt(exc):
                raise
            observe_query_maintenance_failure(session_id, exc)
            self.discard_business_index(session_id)
            version = self._history_version(session_id, cancel_check)
            result = retry_index_read(lambda: read(version), cancel_check)
        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        if self._source_version(path) != version:
            raise ValueError(changed)
        return result

    def list_navigation(self) -> list[SessionSummary]:
        return self._list_summaries(navigation=True)

    def recovery_sources(self, cancel_check: CancelCheck) -> Iterator[RecoverySource]:
        if self.directory is not None and self.directory.started:
            return self.directory.recovery_sources(cancel_check)
        return self.discover_sources(cancel_check)

    def discover_sources(
        self,
        cancel_check: CancelCheck,
        observe: Callable[[Path, Session, list[int] | None, BinaryIO], None] | None = None,
        *,
        cold_inventory: bool = False,
    ) -> Iterator[RecoverySource]:
        return self._recovery_checks.sources(
            self._existing_path, cancel_check, observe=observe, cold_inventory=cold_inventory
        )

    def project_navigation(self, project: NavigationProjection) -> list[SessionSummary]:
        return self._list_summaries(navigation=True, project=project)

    def _list_summaries(
        self, *, navigation: bool, project: NavigationProjection | None = None
    ) -> list[SessionSummary]:
        summaries: list[SessionSummary] = []
        try:
            files = sorted(self._base_dir.glob("*.jsonl"))
        except OSError as e:
            raise SessionPersistError(f"列出 base_dir 失败: {self._base_dir}: {e}") from e

        if navigation:
            with self._summary_lock:
                for removed in self._navigation_heads.keys() - files:
                    del self._navigation_heads[removed]
        for path in files:
            summary = (
                self._navigation_summary(path, project) if navigation else self._read_summary(path)
            )
            if summary is not None:
                summaries.append(summary)

        summaries.sort(key=lambda s: s.updated_at, reverse=True)
        return summaries

    def list(self) -> list[SessionSummary]:
        return self._list_summaries(navigation=False)

    def delete(self, session_id: str) -> None:
        with self.maintenance_guard(session_id):
            self._delete(session_id)

    def _delete(self, session_id: str) -> None:
        path = self._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        if self.directory is not None:
            self.directory.before_write(session_id)
        try:
            path.unlink()
            self._query_cache.discard(session_id)
            with self._summary_lock:
                self._summary_cache.pop(path, None)
                self._activity_cache.pop(path, None)
                self._navigation_heads.pop(path, None)
        except OSError as e:
            raise SessionPersistError(f"删除会话文件失败: {path}: {e}") from e
        self._source_digests.discard(session_id)
        self._delete_projections(session_id, strict=False)
        if self.directory is not None:
            self.directory.committed(session_id)

    def retry_deleted_projections(self, session_id: str) -> None:
        with self.maintenance_guard(session_id):
            if self.exists(session_id):
                raise SessionWriterConflictError("会话已存在，拒绝清理旧索引")
            self._source_digests.discard(session_id)
            self._query_cache.discard(session_id)
            self._delete_projections(session_id, strict=True)

    def _delete_projections(self, session_id: str, *, strict: bool) -> None:
        self._receipt_execution.cancel(session_id)
        for projection in (
            self._recall_index,
            self._business_index,
            self._execution_cache,
            self._checkpoints,
            self._configuration,
            self._activity_times,
            self._recovery_checks,
        ):
            try:
                projection.delete(session_id)
            except Exception as exc:
                observe_query_maintenance_failure(session_id, exc)
                if strict:
                    raise

    def latest(self) -> SessionSummary | None:
        summaries = self.list()
        return summaries[0] if summaries else None

    def _read_summary(self, path: Path) -> SessionSummary | None:
        try:
            version = self._source_version(path)
        except (SessionNotFoundError, SessionPersistError):
            return None
        with self._summary_lock:
            cached = self._summary_cache.get(path)
            if cached is not None and cached[0] == version:
                self._summary_cache.move_to_end(path)
                return cached[1]
        summary = self._read_uncached_summary(path)
        if summary is not None:
            with self._summary_lock:
                try:
                    current = self._source_version(path)
                except (SessionNotFoundError, SessionPersistError):
                    return None
                if current == version:
                    self._summary_cache[path] = (version, summary)
                    while len(self._summary_cache) > 512:
                        self._summary_cache.popitem(last=False)
        return summary

    def list_activity(
        self,
        *,
        session_ids: Iterable[str] | None = None,
        exclude_session_ids: Iterable[str] = (),
        cancel_check: CancelCheck = None,
    ) -> tuple[SessionActivity, ...]:
        selected = set(session_ids) if session_ids is not None else None
        excluded = set(exclude_session_ids)
        excluded_paths = {path for sid in excluded for path in self._candidate_paths(sid)}
        try:
            if selected is None:
                paths = sorted(self._base_dir.glob("*.jsonl"))
            else:
                paths = []
                for sid in sorted(selected - excluded):
                    check_cancel(cancel_check)
                    path = self._existing_path(sid)
                    if path is not None:
                        paths.append(path)
            result: list[SessionActivity] = []
            for path in paths:
                check_cancel(cancel_check)
                if path in excluded_paths:
                    continue
                try:
                    version = self._source_version(path)
                except (SessionNotFoundError, SessionPersistError):
                    continue
                with self._summary_lock:
                    cached = self._activity_cache.get(path)
                if cached is not None and cached[0] == version:
                    activity = cached[1]
                else:
                    try:
                        with path.open("r", encoding="utf-8") as handle:
                            head = Event.from_jsonl(handle.readline())
                    except (OSError, UnicodeDecodeError, SessionCorruptError):
                        continue
                    if head.type != "session_meta" or any(
                        not isinstance(head.payload.get(key), str)
                        for key in ("initial_title", "initial_persona", "initial_model")
                    ):
                        continue
                    if head.uuid in excluded or (
                        selected is not None and head.uuid not in selected
                    ):
                        continue
                    activity = SessionActivity(
                        head.uuid,
                        head.ts,
                        self._last_conversation_event_at(
                            path, sid=head.uuid, fallback=head.ts, cancel_check=cancel_check
                        ),
                        head.payload.get("origin_kind"),
                    )
                    with self._summary_lock:
                        try:
                            current = self._source_version(path)
                        except (SessionNotFoundError, SessionPersistError):
                            continue
                        if current == version:
                            self._activity_cache[path] = (version, activity)
                            while len(self._activity_cache) > 512:
                                self._activity_cache.popitem(last=False)
                if activity.session_id not in excluded and (
                    selected is None or activity.session_id in selected
                ):
                    result.append(activity)
            check_cancel(cancel_check)
            return tuple(sorted(result, key=lambda item: item.updated_at, reverse=True))
        except OSError as exc:
            raise SessionPersistError("枚举会话活动失败") from exc

    @staticmethod
    def _decode_summary_head(first_line: str) -> tuple[SessionSummary | None, str | None]:
        if not first_line.strip():
            return None, None
        try:
            head = Event.from_jsonl(first_line)
        except SessionCorruptError:
            return None, None
        return JsonlSessionStore.summary_from_head(head)

    @staticmethod
    def summary_from_head(head: Event) -> tuple[SessionSummary | None, str | None]:
        if head.type != "session_meta":
            return None, None
        payload = head.payload
        title = payload.get("initial_title")
        persona = payload.get("initial_persona")
        model = payload.get("initial_model")
        if not isinstance(title, str) or not isinstance(persona, str) or not isinstance(model, str):
            return None, None
        initial_preset = payload.get("initial_reasoning_preset")
        row = SessionSummary(
            session_id=head.uuid,
            title=title,
            created_at=head.ts,
            updated_at=head.ts,
            persona=persona,
            model=model,
            origin_kind=(
                str(payload["origin_kind"]) if isinstance(payload.get("origin_kind"), str) else None
            ),
            origin_id=(
                str(payload["origin_id"]) if isinstance(payload.get("origin_id"), str) else None
            ),
            origin_occurrence_id=(
                str(payload["origin_occurrence_id"])
                if isinstance(payload.get("origin_occurrence_id"), str)
                else None
            ),
        )
        return row, initial_preset if isinstance(initial_preset, str) else None

    def _read_uncached_summary(self, path: Path) -> SessionSummary | None:
        try:
            with path.open("r", encoding="utf-8") as source:
                row, preset = self._decode_summary_head(source.readline())
        except OSError:
            return None
        if row is None:
            return None
        updated_at = self._last_conversation_event_at(
            path, sid=row.session_id, fallback=row.created_at
        )
        config = self._latest_model_runtime_config(
            path, initial_model=row.model, initial_reasoning_preset=preset
        )
        return replace(
            row,
            updated_at=updated_at,
            model=config.model_id,
            reasoning_preset=config.reasoning_preset,
        )

    def _navigation_summary(
        self, path: Path, project: NavigationProjection | None
    ) -> SessionSummary | None:
        try:
            with path.open("r", encoding="utf-8") as source:
                token = file_fingerprint(source)
                with self._summary_lock:
                    previous = self._navigation_heads.get(path)
                if token is not None and previous is not None and token == previous[0]:
                    header = previous[1]
                else:
                    first_line = source.readline()
                    decoded, _ = self._decode_summary_head(first_line)
                    if decoded is None:
                        return None
                    header = decoded
                    if (
                        token is not None
                        and token == file_fingerprint(source)
                        and len(first_line) <= 4096
                    ):
                        with self._summary_lock:
                            if previous is not None or len(self._navigation_heads) < 2048:
                                self._navigation_heads[path] = token, header
                row = project(header) if project is not None else header
                if row is None:
                    return None
                updated_at = self._last_conversation_event_at(
                    path,
                    sid=row.session_id,
                    fallback=row.created_at,
                    # Maintenance also enumerates unfiltered navigation summaries. Its
                    # existing activity records remain usable without upgrading hidden rows.
                    navigation_source=source if project is not None else None,
                )
                return replace(row, updated_at=updated_at)
        except OSError:
            return None

    def _last_conversation_event_at(
        self,
        path: Path,
        *,
        sid: str,
        fallback: datetime,
        cancel_check: CancelCheck = None,
        navigation_source: TextIO | BinaryIO | None = None,
        require_verified: bool = False,
        cache_result: bool = True,
    ) -> datetime:
        """Return the newest raw user/assistant timestamp without loading the session.

        JSONL is scanned backwards in chunks and stops at the first conversational
        event. A concurrently appended partial line or an older corrupt line is
        ignored for summary projection; full ``load()`` remains strict.
        """
        try:
            version = self._source_version(path)
            token = file_fingerprint(navigation_source) if navigation_source is not None else None
            size = version[2]
            current = True
            if navigation_source is not None:
                opened = self._version(os.fstat(navigation_source.fileno()))
                size = opened[2]
                current = opened == version and token is not None
            if current:
                cached = self._activity_times.read(sid, version, fingerprint=token)
                if cached is not None:
                    return cached
            stamp = (
                latest_timestamp(path, fallback, cancel_check, size, opened=navigation_source)
                if size
                else fallback
            )
            if (
                cache_result
                and current
                and self._source_version(path) == version
                and (navigation_source is None or file_fingerprint(navigation_source) == token)
            ):
                with suppress(OSError):
                    self._activity_times.publish(sid, version, stamp, fingerprint=token)
            return stamp
        except OSError:
            if require_verified:
                raise
            return fallback

    @staticmethod
    def _event_model_config(event: Event) -> ModelRuntimeConfig | None:
        if event.type == "model_config_change":
            target = event.payload.get("to")
            if not isinstance(target, dict):
                return None
            model, preset = target.get("model"), target.get("reasoningPreset")
            if not isinstance(model, str) or not isinstance(preset, str):
                return None
            try:
                return validate_model_runtime_config(ModelRuntimeConfig(model, preset))
            except ValueError:
                try:
                    return default_model_runtime_config(model)
                except ValueError:
                    return None
        if event.type == "model_change":
            target = event.payload.get("to")
            if isinstance(target, str):
                try:
                    return default_model_runtime_config(target)
                except ValueError:
                    return None
        return None

    def _latest_model_runtime_config(
        self,
        path: Path,
        *,
        initial_model: str,
        initial_reasoning_preset: str | None,
    ) -> ModelRuntimeConfig:
        """Project the newest atomic model config without loading the full session."""
        try:
            initial_default = default_model_runtime_config(initial_model)
        except ValueError:
            initial_default = ModelRuntimeConfig(initial_model, "none")
        initial = ModelRuntimeConfig(
            initial_model,
            initial_reasoning_preset or initial_default.reasoning_preset,
        )
        try:
            initial = validate_model_runtime_config(initial)
        except ValueError:
            initial = initial_default

        try:
            with path.open("r", encoding="utf-8") as source:
                session_id = Event.from_jsonl(source.readline()).uuid
            # Sidebar refreshes must share the small configuration projection.
            # Parsing every old business event here can starve unrelated reads.
            return self.composer_session(session_id).current_model_config
        except (OSError, ValueError, SessionCorruptError, SessionNotFoundError):
            return initial


class NullSessionStore:
    """无副作用 :class:`SessionStore` 实现，用于"会话只在内存中存在"的场景。

    所有写方法都是 no-op；查询方法返回"空"语义：

    - :meth:`create` / :meth:`append_event` / :meth:`delete` 直接返回，不抛异常
    - :meth:`load` 抛 :class:`SessionNotFoundError`（没有任何文件可加载）
    - :meth:`list` 返回空列表；:meth:`latest` 返回 ``None``

    典型场景：``agent-bridge`` 实现 OpenAI ChatCompletion **默认无状态**语义时，
    客户端每次发送完整 messages 历史，bridge 进程内为这一次请求构造 in-memory
    :class:`Session` + :class:`Conversation` 跑一轮、丢弃。bridge 不应在磁盘上
    留下任何 jsonl 文件 —— 注入本 store 即可让 :class:`Conversation` 的所有
    ``append_event`` 调用无副作用，同时保持 :class:`Conversation` 自身的代码
    路径完全不变（不需要 ``if self._store is None`` 守卫）。

    详见 docs/requirements/006-agent-bridge/design.md §4.4（SessionBridge 双语义）
    与 §5.2 N-1 决策。

    Note:
        本实现满足 :class:`SessionStore` Protocol 的全部方法签名，因此可作为
        :class:`SessionManager` / :class:`Conversation` 的 ``store`` 参数直接注入，
        无需任何额外适配。
    """

    def create(self, session: Session) -> None:
        return None

    def append_event(self, session_id: str, event: Event) -> None:
        return None

    def append_events(self, session_id: str, events: list[Event]) -> None:
        return None

    def acquire_writer_lease(self, session_id: str) -> SessionWriterLease:
        return _NullWriterLease()

    def delete_writer_lease(self, session_id: str) -> None:
        return None

    def exists(self, session_id: str) -> bool:
        return False

    def load(self, session_id: str) -> Session:
        raise SessionNotFoundError(f"NullSessionStore 不持有任何会话；无法加载 {session_id!r}")

    def list(self) -> list[SessionSummary]:
        return []

    def delete(self, session_id: str) -> None:
        return None

    def latest(self) -> SessionSummary | None:
        return None


class NotifyingSessionStore:
    """Persistent store decorator that invalidates after successful mutations."""

    def __init__(self, inner: SessionStore, broker: SessionChangeBroker) -> None:
        self._inner = inner
        self._broker = broker

    @property
    def reader(self) -> SessionReader:
        from .reading import session_reader

        return session_reader(self._inner)

    @property
    def base_dir(self) -> Path | None:
        return getattr(self._inner, "base_dir", None)

    def cancel_receipt_execution(self) -> None:
        cancel = getattr(self._inner, "cancel_receipt_execution", None)
        if callable(cancel):
            cancel()

    def trim_query_cache(self, budget: int) -> int:
        trim = getattr(self._inner, "trim_query_cache", None)
        return int(trim(budget)) if callable(trim) else 0

    def has_unconfirmed_write(self, session_id: str) -> bool:
        check = getattr(self._inner, "has_unconfirmed_write", None)
        return bool(check and check(session_id))

    def retry_deleted_projections(self, session_id: str) -> None:
        cleanup = getattr(self._inner, "retry_deleted_projections", None)
        if callable(cleanup):
            cleanup(session_id)

    def edit_base_version(self, session_id: str) -> SourceVersion | None:
        version = getattr(self._inner, "edit_base_version", None)
        return version(session_id) if callable(version) else None

    def edit_published(self, session_id: str, operation_id: str) -> bool:
        published = getattr(self._inner, "edit_published", None)
        if not callable(published):
            raise SessionPersistError("当前存储无法确认编辑结果")
        return bool(published(session_id, operation_id))

    @property
    def inner(self) -> SessionStore:
        return self._inner

    def confirm_journal_version(self, session_id: str, version: SourceVersion) -> None:
        from .input_receipts import confirm_journal_version

        confirm_journal_version(self._inner, session_id, version)

    def create(self, session: Session) -> None:
        self._inner.create(session)
        self._broker.record_change(session.session_id, change_kind="created")

    def append_event(self, session_id: str, event: Event) -> None:
        self._inner.append_event(session_id, event)
        self._broker.record_change(session_id, change_kind="content")

    def append_prepared_event(
        self, session_id: str, event: Event, expected: SourceVersion
    ) -> tuple[SourceVersion, str] | None:
        append = getattr(self._inner, "append_prepared_event", None)
        if not callable(append):
            self.append_event(session_id, event)
            return None
        version = cast(tuple[SourceVersion, str] | None, append(session_id, event, expected))
        self._broker.record_change(session_id, change_kind="content")
        return version

    def append_events(self, session_id: str, events: list[Event]) -> None:
        append_session_events(self._inner, session_id, events)
        if events:
            self._broker.record_change(session_id, change_kind="content")

    def acquire_writer_lease(self, session_id: str) -> SessionWriterLease:
        return acquire_session_writer_lease(self._inner, session_id)

    def delete_writer_lease(self, session_id: str) -> None:
        delete_session_writer_lease(self._inner, session_id)

    def exists(self, session_id: str) -> bool:
        return self._inner.exists(session_id)

    def load(self, session_id: str) -> Session:
        return self._inner.load(session_id)

    def iter_events(
        self,
        session_id: str,
        state: SessionReadState,
        *,
        cancel_check: CancelCheck = None,
        materialize_rollout: bool = True,
    ) -> Iterator[Event]:
        reader = getattr(self._inner, "iter_events", None)
        if not callable(reader):
            raise NotImplementedError("store does not support direct event evidence")
        yield from reader(
            session_id, state, cancel_check=cancel_check, materialize_rollout=materialize_rollout
        )

    def session_head(self, session_id: str) -> Session:
        method = getattr(self._inner, "session_head", None)
        if callable(method):
            return cast(Session, method(session_id))
        raise NotImplementedError("store does not support session identity reads")

    def composer_session(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        method = getattr(self._inner, "composer_session", None)
        if callable(method):
            return cast(Session, method(session_id, cancel_check=cancel_check))
        raise NotImplementedError("store does not support configuration reads")

    def history_window(self, session_id: str, **kwargs: Any) -> HistoryWindow:
        method = getattr(self._inner, "history_window", None)
        if not callable(method):
            raise ValueError("lazy history reader unavailable")
        return cast(HistoryWindow, method(session_id, **kwargs))

    def query_messages(self, session_id: str, **kwargs: Any) -> MessagePage:
        query = getattr(self._inner, "query_messages", None)
        if not callable(query):
            raise ValueError("message index unavailable")
        return cast(MessagePage, query(session_id, **kwargs))

    def cancellable_load(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        return load_session(self._inner, session_id, cancel_check=cancel_check)

    def load_business(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        return load_business_session(self._inner, session_id, cancel_check=cancel_check)

    def load_verified_business(
        self, session_id: str, *, cancel_check: CancelCheck = None
    ) -> Session:
        return load_business_session(
            self._inner, session_id, cancel_check=cancel_check, verify_source=True
        )

    def recovery_sources(self, cancel_check: CancelCheck) -> Iterator[RecoverySource]:
        return recovery_sources(self._inner, cancel_check)

    def load_execution(self, session_id: str, *, cancel_check: CancelCheck = None) -> Session:
        method = getattr(self._inner, "load_execution", None)
        if callable(method):
            return cast(Session, method(session_id, cancel_check=cancel_check))
        return load_session(self._inner, session_id, cancel_check=cancel_check)

    def bind_execution_projection(self, session: Session) -> None:
        method = getattr(self._inner, "bind_execution_projection", None)
        if callable(method):
            method(session)

    def checkpoint_growth(self, session_id: str) -> tuple[int, int] | None:
        method = getattr(self._inner, "checkpoint_growth", None)
        return cast(tuple[int, int] | None, method(session_id)) if callable(method) else None

    def confirm_checkpoint(self, session_id: str, commit_id: str) -> None:
        method = getattr(self._inner, "confirm_checkpoint", None)
        if callable(method):
            method(session_id, commit_id)

    def read_checkpoint(
        self, session_id: str, *, cancel_check: CancelCheck = None
    ) -> Session | None:
        method = getattr(self._inner, "read_checkpoint", None)
        if callable(method):
            return cast(Session | None, method(session_id, cancel_check=cancel_check))
        return None

    def revalidate_execution_snapshot(
        self, session: Session, *, cancel_check: CancelCheck = None
    ) -> bool:
        method = getattr(self._inner, "revalidate_execution_snapshot", None)
        return bool(method(session, cancel_check=cancel_check)) if callable(method) else True

    def execution_cache_observation(self, session_id: str) -> Any:
        method = getattr(self._inner, "execution_cache_observation", None)
        return method(session_id) if callable(method) else None

    def query_page(self, session_id: str, **kwargs: Any) -> SessionHistoryPage:
        from .query import query_session_page

        return query_session_page(self._inner, session_id, **kwargs)

    def can_reuse_loaded(self, session: Session) -> bool:
        method = getattr(self._inner, "can_reuse_loaded", None)
        return bool(method(session)) if callable(method) else False

    def query(self, session_id: str, *, cancel_check: CancelCheck = None) -> SessionQuerySnapshot:
        return query_session(self._inner, session_id, cancel_check=cancel_check)

    def query_recall(
        self,
        session_id: str,
        *,
        cancel_check: CancelCheck = None,
    ) -> SessionRecallSnapshot:
        return query_session_recall(self._inner, session_id, cancel_check=cancel_check)

    def diagnostic_stream(
        self, session_id: str, *, turn_limit: int | None, cancel_check: CancelCheck = None
    ) -> Iterator[dict[str, Any]]:
        method = getattr(self._inner, "diagnostic_stream", None)
        if not callable(method):
            raise NotImplementedError("store does not support streaming diagnostic export")
        return cast(
            Iterator[dict[str, Any]],
            method(session_id, turn_limit=turn_limit, cancel_check=cancel_check),
        )

    def diagnostic_export(self, session_id: str, *, turn_limit: int | None) -> dict[str, object]:
        method = getattr(self._inner, "diagnostic_export", None)
        if method is None:
            raise NotImplementedError("store does not support bounded diagnostic export")
        return cast(dict[str, object], method(session_id, turn_limit=turn_limit))

    def list_activity(
        self,
        *,
        session_ids: Iterable[str] | None = None,
        exclude_session_ids: Iterable[str] = (),
        cancel_check: CancelCheck = None,
    ) -> tuple[SessionActivity, ...]:
        return list_session_activity(
            self._inner,
            session_ids=session_ids,
            exclude_session_ids=exclude_session_ids,
            cancel_check=cancel_check,
        )

    def project_navigation(self, project: NavigationProjection) -> list[SessionSummary]:
        return navigation_summaries(self._inner, project)

    def list_navigation(self) -> list[SessionSummary]:
        return navigation_summaries(self._inner)

    def list(self) -> list[SessionSummary]:
        return self._inner.list()

    def delete(self, session_id: str) -> None:
        self._inner.delete(session_id)
        self._broker.record_change(session_id, change_kind="deleted")

    def latest(self) -> SessionSummary | None:
        return self._inner.latest()


def append_session_events(store: SessionStore, session_id: str, events: list[Event]) -> None:
    """Use the optional batch/fsync capability without widening SessionStore."""

    method = getattr(store, "append_events", None)
    if callable(method):
        method(session_id, events)
        return
    if events and events[0].type == "turn_rewrite" and "replacement_user_uuid" in events[0].payload:
        raise SessionPersistError("当前存储无法一次提交编辑内容")
    for event in events:
        store.append_event(session_id, event)


def acquire_session_writer_lease(
    store: SessionStore,
    session_id: str,
) -> SessionWriterLease:
    """Acquire a lifetime lease when supported; transient stores remain no-op."""

    method = getattr(store, "acquire_writer_lease", None)
    if callable(method):
        return cast(SessionWriterLease, method(session_id))
    return _NullWriterLease()


@contextmanager
def session_cleanup_guard(store: SessionStore, session_id: str) -> Iterator[None]:
    """Serialize a retained cleanup decision with creation, deletion and replacement."""
    while isinstance(store, NotifyingSessionStore):
        store = store.inner
    if not isinstance(store, JsonlSessionStore):
        raise SessionPersistError("会话存储无法核对工作区清理状态")
    try:
        with store.maintenance_guard(session_id):
            yield
    except LockException as exc:
        raise SessionWriterConflictError("工作区清理时会话正忙") from exc


def delete_session_writer_lease(store: SessionStore, session_id: str) -> None:
    method = getattr(store, "delete_writer_lease", None)
    if callable(method):
        method(session_id)


def _candidate_session_paths(base_dir: Path, session_id: str) -> list[Path]:
    """Use the same journal locations for storage and approval ownership."""
    current = base_dir / f"{_session_filename_stem(session_id)}.jsonl"
    # Only a single raw filename component can be a legacy candidate.
    # Other opaque ids remain available through their portable encoding.
    if (
        not session_id
        or session_id in {".", ".."}
        or any(char in session_id for char in ("/", "\\", "\x00"))
        or Path(session_id).is_absolute()
        or (os.name == "nt" and not _is_portable_raw_filename_stem(session_id))
    ):
        return [current]
    legacy = base_dir / f"{session_id}.jsonl"
    return [current] if legacy == current else [current, legacy]


def _session_filename_stem(session_id: str) -> str:
    """Return a portable filename stem for a logical session id.

    Existing safe ids keep their historical raw filename for compatibility.
    Unsafe ids are URL-safe base64 encoded so the logical id can still contain
    protocol separators such as ``im:qq:<openid>``.
    """
    if _is_portable_raw_filename_stem(session_id):
        return session_id
    encoded = base64.urlsafe_b64encode(session_id.encode("utf-8")).decode("ascii")
    return f"{_ENCODED_SESSION_FILENAME_PREFIX}{encoded.rstrip('=')}"


def _is_portable_raw_filename_stem(value: str) -> bool:
    if not value or value in {".", ".."}:
        return False
    if value[-1] in {" ", "."}:
        return False
    if any(ord(ch) < 32 or ch in _WINDOWS_FORBIDDEN_FILENAME_CHARS for ch in value):
        return False
    base = value.split(".", 1)[0].upper()
    return base not in _WINDOWS_RESERVED_FILENAMES
