"""Unified lightweight, point and range reads over a versioned business index."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime
from functools import lru_cache
from typing import TYPE_CHECKING, Any, cast

from ..business_index.admission import ReceiptRead
from ..business_index.cancellation import sticky_cancellation
from ..business_index.reads import is_index_corrupt, read_database, retry_index_read
from ..errors import SessionCorruptError, SessionHistoryChanged, SessionPersistError
from ..events import USER_INPUT_EVENT_TYPES, Event
from ..message_access import MessagePage
from ..query import CancelCheck, check_cancel
from ..recall.snapshot import SessionRecallSnapshot
from ..store_types import SourceVersion
from .observation import ReadCost, observe_read
from .snapshot import SessionRead
from .turns import reply_run_id
from .types import EventFilter, SessionState

if TYPE_CHECKING:
    from ..store import JsonlSessionStore, SessionStore, SessionSummary


class SessionReader:
    def __init__(self, store: JsonlSessionStore) -> None:
        self._store = store
        self._cached_creation = lru_cache(maxsize=128)(self._read_creation)
        self.prepare_automatic_recall = False

    def _file_identity(self, session_id: str) -> tuple[int, int, int]:
        from ..errors import SessionNotFoundError

        path = self._store._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        try:
            device, inode, _, _, birth = self._store._version(path.stat())
        except FileNotFoundError as exc:
            raise SessionNotFoundError("会话文件已删除") from exc
        return device, inode, birth

    def _read_creation(
        self, session_id: str, identity: tuple[int, int, int]
    ) -> tuple[datetime, str | None]:
        head = self._store.session_head(session_id)
        if head.session_id != session_id:
            raise SessionCorruptError("session identity mismatch")
        if self._file_identity(session_id) != identity:
            raise SessionHistoryChanged()
        return head.created_at, head.origin_kind

    def _creation(self, session_id: str) -> tuple[datetime, str | None]:
        """Recheck file identity without rereading the immutable header on every output.

        A Windows writer may exclusively lock a journal *after* admission.
        Appending changes its size and mtime, but cannot change its creation event.
        A missing or replaced file must never reuse the original creation time.
        """
        identity = self._file_identity(session_id)
        if not identity[1]:
            return self._read_creation(session_id, identity)
        return self._cached_creation(session_id, identity)

    def created_at(self, session_id: str) -> datetime:
        return self._creation(session_id)[0]

    def origin_kind(self, session_id: str) -> str | None:
        """Use the same immutable creation event as a bound IM session check."""
        return self._creation(session_id)[1]

    def raw_asset_marks(self, candidates: set[str] | None, check: Callable[[], None]) -> set[str]:
        from .asset_marks import collect

        return collect(self._store, candidates, check)

    def exists(self, session_id: str) -> bool:
        return self._store.exists(session_id)

    def version(self, session_id: str) -> SourceVersion:
        from ..errors import SessionNotFoundError

        path = self._store._existing_path(session_id)
        if path is None:
            raise SessionNotFoundError(f"会话不存在: {session_id}")
        return self._store._source_version(path)

    def state(self, session_id: str, *, cancel_check: CancelCheck = None) -> SessionState:
        with observe_read(session_id, "state") as cost:
            version = self.version(session_id)
            session = self._store.composer_session(session_id, cancel_check=cancel_check)
            if session.session_id != session_id:
                raise SessionCorruptError("session identity mismatch")
            result = SessionState.from_session(session, version)
            head = self._store.session_head(session_id)
            result = replace(
                result, initial_persona=head.initial_persona, initial_model=head.initial_model
            )
            if result.session_id != session_id:
                raise SessionCorruptError("session identity mismatch")
            if self.version(session_id) != version:
                raise SessionHistoryChanged()
            cost.version = version
            cost.rows = 1
            return result

    def summary(self, session_id: str) -> SessionSummary:
        from ..errors import SessionCorruptError

        version = self.version(session_id)
        path = self._store._existing_path(session_id)
        assert path is not None
        summary = self._store._read_summary(path)
        if summary is None:
            raise SessionCorruptError(f"会话摘要不可读取: {session_id}")
        if self.version(session_id) != version:
            raise SessionHistoryChanged()
        return summary

    def assistant_turn(self, session_id: str, user_event_id: str) -> tuple[Event, ...]:
        with self.snapshot(session_id) as read:
            rows = read.events(
                EventFilter(ids=(user_event_id,), kinds=USER_INPUT_EVENT_TYPES),
                limit=1,
            )
            if not rows:
                return ()
            position, user = rows[0]
            if user.type == "user_input_received":
                return tuple(read.assistant_replies(user_event_id, reply_run_id(read, user)))
            boundary = read.events(
                EventFilter(
                    kinds=("user_message", "user_input_received", "system_trigger"), after=position
                ),
                limit=1,
            )
            end = boundary[0][0] if boundary else read.event_count
            run_id = user.meta.get("run_id")
            return tuple(
                event
                for _, event in read.scan(
                    EventFilter(kinds=("assistant_message",), after=position, before=end),
                    purpose="outbound answer sources",
                )
                if event.payload.get("partial") is not True
                and (run_id is None or event.meta.get("run_id") == run_id)
            )

    def identity(self, session_id: str) -> SessionState:
        with observe_read(session_id, "identity") as cost:
            version = self.version(session_id)
            result = SessionState.from_session(self._store.session_head(session_id), version)
            if result.session_id != session_id:
                raise SessionCorruptError("session identity mismatch")
            if self.version(session_id) != version:
                raise SessionHistoryChanged()
            cost.version = version
            cost.rows = 1
            return result

    @contextmanager
    def snapshot(
        self, session_id: str, *, cancel_check: CancelCheck = None
    ) -> Iterator[SessionRead]:
        cancel_check = sticky_cancellation(cancel_check)
        # Include first-use bootstrap latency, but its physical I/O is separately observed.
        with observe_read(session_id, "range") as cost:
            yield from cast(Iterator[SessionRead], self._snapshot(session_id, cancel_check, cost))

    @contextmanager
    def input_snapshot(self, session_id: str) -> Iterator[SessionRead | ReceiptRead]:
        """Pin only receipt facts when the rest of the business view is unavailable."""
        with observe_read(session_id, "input") as cost:
            yield from self._snapshot(session_id, None, cost, inputs_only=True)

    def input_run_exists(self, session_id: str, run_id: str) -> bool:
        with self.input_snapshot(session_id) as read:
            return (
                read.latest("user_input_received", "run_terminal", run_id=run_id, active=False)
                is not None
            )

    def _snapshot(
        self,
        session_id: str,
        cancel_check: CancelCheck,
        cost: ReadCost,
        *,
        inputs_only: bool = False,
    ) -> Iterator[SessionRead | ReceiptRead]:
        path = self._store._business_index.path(session_id)
        cancelled: list[BaseException] = []

        def progress() -> int:
            cost.sql_steps_lower_bound += 1000
            try:
                check_cancel(cancel_check)
            except BaseException as exc:
                cancelled.append(exc)
                return 1
            return 0

        @contextmanager
        def pinned(version: SourceVersion) -> Iterator[SessionRead | ReceiptRead]:
            with read_database(path) as db:
                db.set_progress_handler(progress, 1000)
                try:
                    view: SessionRead | ReceiptRead = SessionRead(
                        db, version, cancel_check, session_id, cost
                    )
                except SessionHistoryChanged:
                    if not inputs_only:
                        raise
                    view = ReceiptRead(
                        db,
                        session_id,
                        version,
                        lambda offset, size: self._store._receipt_event_at(
                            session_id, version, offset, size
                        ),
                    )
                yield view

        try:
            with ExitStack() as resources:

                def acquire(version: SourceVersion) -> SessionRead | ReceiptRead:
                    return retry_index_read(
                        lambda: resources.enter_context(pinned(version)), cancel_check
                    )

                for attempt in range(3):
                    version = self._store._history_version(
                        session_id, cancel_check, inputs_only=inputs_only
                    )
                    try:
                        read = acquire(version)
                        break
                    except SessionHistoryChanged:
                        if attempt == 2:
                            raise
                cost.version = version
                # Once control passes to the caller, their work must run only once.
                yield read
                check_cancel(cancel_check)
                if self.version(session_id) != version:
                    raise SessionHistoryChanged()
        except sqlite3.Error as exc:
            if cancelled:
                raise cancelled[0] from None
            if is_index_corrupt(exc):
                self._store.discard_business_index(session_id)
            raise SessionPersistError("会话读取索引暂不可用，请重试") from exc
        except (SessionCorruptError, json.JSONDecodeError):
            # The caller receives an explicit failure. A later retry bootstraps
            # from the journal; never pretend a corrupt target simply vanished.
            self._store.discard_business_index(session_id)
            raise

    def messages(self, session_id: str, **kwargs: Any) -> MessagePage:
        return self._store.query_messages(session_id, **kwargs)

    def recall_text(
        self, session_id: str, *, cancel_check: CancelCheck = None, boundary_id: str | None = None
    ) -> SessionRecallSnapshot:
        """Explicit complete textual scope for recall ranking, without rollout payloads."""
        snapshot = self._store.query_recall(
            session_id,
            cancel_check=cancel_check,
            position_ids={boundary_id} if boundary_id else set(),
        )
        check_cancel(cancel_check)
        if snapshot.source_version != self.version(session_id):
            raise SessionHistoryChanged()
        return snapshot

    def recall_ids(self, session_id: str, *, cancel_check: CancelCheck = None) -> tuple[str, ...]:
        """Ordered active utterances without hydrating their text or building a second index."""
        cancel_check = sticky_cancellation(cancel_check)
        check_cancel(cancel_check)
        version = self.version(session_id)
        ids = self._store._recall_index.read_ids(session_id, version, cancel_check)
        if ids is None:
            snapshot = self.recall_text(session_id, cancel_check=cancel_check)
            return tuple(event.uuid for event in snapshot.events)
        check_cancel(cancel_check)
        if self.version(session_id) != version:
            raise SessionHistoryChanged()
        return ids

    def event(self, session_id: str, event_id: str, *, active: bool = True) -> Event | None:
        with self.snapshot(session_id) as read:
            return read.event(event_id, active=active)

    def received_input_by_source(self, session_id: str, source_key: str) -> Event | None:
        with self.snapshot(session_id) as read:
            return read.received_input_by_source(source_key)

    def unapplied_inputs(
        self, session_id: str, source_run_id: str, *, after: int = -1, limit: int = 100
    ) -> tuple[tuple[int, Event], ...]:
        """Paginate outstanding receipts when the user explicitly resumes an interrupted run."""
        with self.snapshot(session_id) as read:
            return read.unapplied_inputs(source_run_id, after=after, limit=limit)

    def events_by_id(self, session_id: str, event_ids: tuple[str, ...]) -> dict[str, Event]:
        """Batch known identities in one version, including multi-message quotes."""
        identities = tuple(dict.fromkeys(event_ids))
        if not identities:
            return {}
        with self.snapshot(session_id) as read:
            result = {}
            for offset in range(0, len(identities), 1000):
                for _, event in read.events(
                    EventFilter(ids=identities[offset : offset + 1000]), limit=1000
                ):
                    result[event.uuid] = event
            return result

    def latest(
        self, session_id: str, *kinds: str, run_id: str | None = None, active: bool = True
    ) -> Event | None:
        with self.snapshot(session_id) as read:
            return read.latest(*kinds, run_id=run_id, active=active)


def session_reader(store: SessionStore) -> SessionReader:
    """Capabilities are explicit. Never hide a full load behind an adapter fallback."""
    reader = getattr(store, "reader", None)
    if reader is None:
        raise NotImplementedError(f"{type(store).__name__} does not provide scoped session reading")
    return cast(SessionReader, reader)
