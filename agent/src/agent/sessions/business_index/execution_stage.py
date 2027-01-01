"""Share a necessary cold execution scan with future business readers."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack, closing
from dataclasses import replace

from portalocker.exceptions import LockException

from ..errors import SessionError
from ..events import Event
from ..query import CancelCheck, check_cancel
from ..query_observation import (
    observe_query_maintenance_deferred,
    observe_query_maintenance_failure,
)
from ..store_types import SessionReadState
from . import execution
from .index import BusinessIndex

_OPTIONAL_FAILURES = (sqlite3.Error, OSError, SessionError, KeyError, TypeError, ValueError)


def _read(db: sqlite3.Connection, state: SessionReadState) -> Iterator[Event]:
    head = None
    for offset, size, digest, body, kind, uid in db.execute("SELECT * FROM staged ORDER BY rowid"):
        state.record_offset, state.record_size, state.record_sha256 = offset, size, digest
        if head is not None and kind in execution.IDENTITY_ONLY:
            # Only journal_positions consumes these rows. No model payload,
            # timestamp or request fields are read from the staging database.
            yield Event(kind, uid, head.ts, {})
        else:
            event = Event.from_jsonl(body)
            if head is None:
                head = event
            yield event


def prime(
    index: BusinessIndex,
    session_id: str,
    events: Iterator[Event],
    state: SessionReadState,
    is_current: Callable[[], bool],
    cancel_check: CancelCheck,
) -> Generator[Event]:
    """Keep the reader's offsets intact and take no shared lock while scanning."""
    with ExitStack() as resources:
        stage = None
        tracker = None
        for position, event in enumerate(events):
            try:
                if stage is None:
                    version = state.source_version
                    if (
                        version
                        and event.uuid == session_id
                        and not index.has_execution(session_id, version, cancel_check)
                    ):
                        stage = resources.enter_context(closing(sqlite3.connect("")))
                        if index.can_attach_locations(session_id, version, cancel_check):
                            # An existing 217 business index needs only the new
                            # physical locations, not a second display history.
                            execution.ensure_tables(stage)
                            tracker = index.execution_projection(session_id, version)
                        else:
                            stage.execute(
                                "CREATE TABLE staged(offset, size, digest, body, kind, uid)"
                            )
                if stage is not None and tracker is not None:
                    tracker.add(
                        stage,
                        position,
                        event,
                        state.record_offset,
                        state.record_size,
                        state.record_sha256,
                    )
                elif stage is not None:
                    identity = event.type in execution.IDENTITY_ONLY
                    stage.execute(
                        "INSERT INTO staged VALUES (?,?,?,?,?,?)",
                        (
                            state.record_offset,
                            state.record_size,
                            state.record_sha256,
                            None if identity else execution.business_event(event).to_jsonl(),
                            event.type if identity else None,
                            event.uuid if identity else None,
                        ),
                    )
            except (*_OPTIONAL_FAILURES, LockException) as exc:
                check_cancel(cancel_check)
                observe_query_maintenance_failure(session_id, exc)
                resources.close()
                stage = None
            yield event
            if stage is None:
                yield from events
                return
        version = state.source_version
        if (
            stage is None
            or version is None
            or state.diagnostics.parse_error_count
            # A discarded, uncommitted context still occupies physical journal
            # space. Do not replace a receipt certificate with filtered rows.
            or state.physical_event_count != state.event_count
        ):
            return
        check_cancel(cancel_check)
        try:
            with index.building(session_id, cancel_check, timeout=0):
                if not is_current() or index.has_execution(session_id, version, cancel_check):
                    return
                if tracker is not None:
                    index.publish_locations(
                        session_id, version, stage, tracker, is_current, cancel_check
                    )
                    return
                publication = replace(state)
                index.rebuild_stream(
                    session_id,
                    version,
                    _read(stage, publication),
                    publication,
                    is_current,
                    cancel_check,
                    timeout=0,
                )
        except LockException:
            check_cancel(cancel_check)
            observe_query_maintenance_deferred(session_id, projection_kind="business")
        except _OPTIONAL_FAILURES as exc:
            check_cancel(cancel_check)
            observe_query_maintenance_failure(session_id, exc)
