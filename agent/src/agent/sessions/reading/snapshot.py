"""Version-bound SQL selections and lightweight result projections."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime

from ..business_index.pages import EXECUTION_START
from ..business_index.text_views import ACTIVE_HUMAN_INPUT
from ..continuation import ContinuationTarget, continuation_target
from ..errors import SessionCorruptError, SessionHistoryChanged
from ..events import USER_INPUT_EVENT_TYPES, Event, EventType
from ..query import CancelCheck, check_cancel
from ..store_types import SessionLoadDiagnostics, SourceVersion
from .observation import ReadCost
from .types import EventFilter


def _where(selection: EventFilter) -> tuple[str, list[object]]:
    clauses = ["position>?"]
    params: list[object] = [selection.after]
    if selection.active:
        clauses.append("active=1")
    if selection.before is not None:
        clauses.append("position<?")
        params.append(selection.before)
    for column, values in (("kind", selection.kinds), ("uuid", selection.ids)):
        if values is not None:
            clauses.append(f"{column} IN ({','.join('?' for _ in values)})")
            params.extend(values)
    for path, value in (
        ("meta.run_id", selection.run_id),
        ("payload.evidence_ref", selection.evidence_ref),
        ("payload.event_tool_call_id", selection.event_tool_call_id),
        ("payload.tool_call_id", selection.tool_call_id),
    ):
        if value is not None:
            clauses.append(f"json_extract(body,'$.{path}')=?")
            params.append(value)
    if selection.attachments:
        clauses.append("json_array_length(body,'$.payload.attachments')>0")
    if selection.exclude_tools:
        clauses.append(
            f"COALESCE(json_extract(body,'$.payload.tool_name'),'') NOT IN ({','.join('?' for _ in selection.exclude_tools)})"
        )
        params.extend(selection.exclude_tools)
    return " AND ".join(clauses), params


class SessionRead:
    """One short read transaction. All IDs, pairs and ranges share this version."""

    def __init__(
        self,
        db: sqlite3.Connection,
        version: SourceVersion,
        cancel: CancelCheck,
        session_id: str,
        cost: ReadCost,
    ) -> None:
        self.cost = cost
        self._db = db
        self._cancel = cancel
        self.source_version = version
        state = db.execute("SELECT * FROM state WHERE id=1").fetchone()
        if state is None or tuple(json.loads(state["version"])) != version:
            raise SessionHistoryChanged()
        if json.loads(state["metadata"])["session_id"] != session_id:
            raise SessionCorruptError("session index identity mismatch")
        self.event_count = int(state["count"])
        self.diagnostics = SessionLoadDiagnostics(**json.loads(state["diagnostics"]))
        self.history_epoch = str(json.loads(state["metadata"])["history_epoch"])

    def events(
        self, selection: EventFilter, *, limit: int = 100, reverse: bool = False
    ) -> tuple[tuple[int, Event], ...]:
        if not 1 <= limit <= 1000:
            raise ValueError("event limit must be between 1 and 1000")
        check_cancel(self._cancel)
        if self.cost.mode != "stream":
            self.cost.mode = (
                "point" if selection.ids is not None or selection.evidence_ref else "range"
            )
        self.cost.requested_ids += len(selection.ids or ())
        self.cost.requested_limit += limit
        where, params = _where(selection)
        order = "DESC" if reverse else "ASC"
        rows = self._db.execute(
            f"SELECT position,body FROM events WHERE {where} ORDER BY position {order} LIMIT ?",
            (*params, limit),
        )
        result = []
        for position, body in rows:
            check_cancel(self._cancel)
            self.cost.rows += 1
            self.cost.body_chars += len(body)
            result.append((position, Event.from_jsonl(body)))
        return tuple(result)

    def contains(self, selection: EventFilter) -> bool:
        check_cancel(self._cancel)
        where, params = _where(selection)
        return (
            self._db.execute(f"SELECT 1 FROM events WHERE {where} LIMIT 1", params).fetchone()
            is not None
        )

    def has_dialog_history(self) -> bool:
        """Whether the journal ever recorded a user input or an assistant message."""
        return self.contains(
            EventFilter(kinds=(*USER_INPUT_EVENT_TYPES, "assistant_message"), active=False)
        )

    def latest_run_position(self, run_id: str, kind: EventType) -> int:
        """Seek a boundary without loading the event body (e.g. a large tool result)."""
        check_cancel(self._cancel)
        row = self._db.execute(
            "SELECT position FROM events WHERE active=1 AND json_extract(body,'$.meta.run_id')=? "
            "AND kind=? ORDER BY position DESC LIMIT 1",
            (run_id, kind),
        ).fetchone()
        return int(row[0]) if row else -1

    def run_events(
        self, run_id: str, kind: EventType, *, reverse: bool = False, after: int = -1
    ) -> Iterator[Event]:
        """Stream active business events of one kind in this run's journal order."""
        check_cancel(self._cancel)
        order = "DESC" if reverse else "ASC"
        for (body,) in self._db.execute(
            "SELECT body FROM events WHERE active=1 AND json_extract(body,'$.meta.run_id')=? "
            f"AND kind=? AND position>? ORDER BY position {order}",
            (run_id, kind, after),
        ):
            check_cancel(self._cancel)
            self.cost.rows += 1
            self.cost.body_chars += len(body)
            yield Event.from_jsonl(body)

    def has_attachment(self, asset_id: str) -> bool:
        check_cancel(self._cancel)
        return (
            self._db.execute(
                "SELECT 1 FROM attachment_refs r JOIN events e ON e.uuid=r.uuid WHERE r.asset_id=? AND e.active=1 AND (e.kind IN ('user_message','user_input_received') OR json_type(e.body,'$.payload.generated_image') IS NOT NULL) LIMIT 1",
                (asset_id,),
            ).fetchone()
            is not None
        )

    def has_asset(self, asset_id: str) -> bool:
        check_cancel(self._cancel)
        return (
            self._db.execute(
                "SELECT 1 FROM asset_refs r JOIN events e ON e.uuid=r.uuid WHERE r.asset_id=? AND e.active=1 LIMIT 1",
                (asset_id,),
            ).fetchone()
            is not None
        )

    def attachments(
        self,
        *,
        offset: int = 0,
        limit: int = 100,
        file_ref: str | None = None,
        message_id: str | None = None,
        image_only: bool = False,
        reverse: bool = False,
        count: bool = False,
    ) -> tuple[list[tuple[str, str, str, object]], int | None]:
        if offset < 0 or not 1 <= limit <= 1000:
            raise ValueError("invalid attachment range")
        check_cancel(self._cancel)
        where, params = ["e.active=1"], []
        for column, value in (("r.file_ref", file_ref), ("r.uuid", message_id)):
            if value is not None:
                where.append(f"{column}=?")
                params.append(value)
        if image_only:
            where.append("r.category='image'")
        query = "FROM attachment_refs r JOIN events e ON e.uuid=r.uuid WHERE " + " AND ".join(where)
        total = (
            self._db.execute("SELECT COUNT(*) " + query, params).fetchone()[0] if count else None
        )
        order = "DESC" if reverse else "ASC"
        rows = self._db.execute(
            "SELECT r.file_ref,r.uuid,e.kind,r.body "
            + query
            + f" ORDER BY r.position {order},r.ordinal {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        self.cost.mode = "point" if file_ref or message_id else "range"
        self.cost.requested_limit += limit
        result = []
        for ref, uid, kind, body in rows:
            self.cost.rows += 1
            self.cost.body_chars += len(body)
            result.append((ref, uid, kind, json.loads(body)))
        check_cancel(self._cancel)
        return result, total

    def positions(self, selection: EventFilter) -> dict[str, int]:
        """ID/order projection, without reading or materializing payloads."""
        where, params = _where(selection)
        result = {}
        for uid, position in self._db.execute(
            f"SELECT uuid,position FROM events WHERE {where} ORDER BY position", params
        ):
            check_cancel(self._cancel)
            self.cost.rows += 1
            result[str(uid)] = int(position)
        return result

    def last_journal_id(self) -> str | None:
        """Read only the final UUID, even when the last record is a large rollout."""
        check_cancel(self._cancel)
        row = self._db.execute(
            "SELECT uuid FROM journal_positions ORDER BY position DESC LIMIT 1"
        ).fetchone()
        return str(row[0]) if row else None

    def has_rollout(self) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM journal_positions WHERE kind IN ('rollout_segment','rollout_commit') LIMIT 1"
            ).fetchone()
            is not None
        )

    def received_input_by_source(self, source_key: str) -> Event | None:
        check_cancel(self._cancel)
        if not self._has_table("input_sources"):
            return None
        row = self._db.execute(
            "SELECT uuid FROM input_sources WHERE source_key=?", (source_key,)
        ).fetchone()
        return self.event(row[0], active=False) if row else None

    def applied_checkpoint_id(self, message_id: str) -> str | None:
        check_cancel(self._cancel)
        if not self._has_table("applied_inputs"):
            return None
        row = self._db.execute(
            "SELECT a.checkpoint_id FROM applied_inputs a JOIN events e ON e.uuid=a.checkpoint_id WHERE a.message_id=? AND e.active=1 LIMIT 1",
            (message_id,),
        ).fetchone()
        return str(row[0]) if row else None

    def assistant_replies(self, message_id: str, run_id: str) -> Iterator[Event]:
        if not self._has_table("assistant_replies"):
            return
        for (body,) in self._db.execute(
            "SELECT e.body FROM assistant_replies a JOIN events e ON e.uuid=a.uuid "
            "WHERE a.message_id=? AND e.active=1 ORDER BY a.position",
            (message_id,),
        ):
            check_cancel(self._cancel)
            self.cost.rows += 1
            self.cost.body_chars += len(body)
            event = Event.from_jsonl(body)
            if event.meta.get("run_id") == run_id and not event.payload.get("partial"):
                yield event

    def unapplied_inputs(
        self, source_run_id: str, *, after: int, limit: int
    ) -> tuple[tuple[int, Event], ...]:
        if not 1 <= limit <= 1000 or after < -1 or not source_run_id:
            raise ValueError("invalid outstanding input range")
        if not self._has_table("applied_inputs"):
            return ()
        self.cost.requested_limit += limit
        rows = []
        for position, body in self._db.execute(
            "SELECT e.position,e.body FROM events e "
            "WHERE e.active=1 AND json_extract(e.body,'$.meta.run_id')=? AND e.position>? "
            "AND e.kind='user_input_received' AND NOT EXISTS (SELECT 1 FROM applied_inputs a "
            "JOIN events c ON c.uuid=a.checkpoint_id WHERE a.message_id=e.uuid AND c.active=1) "
            "ORDER BY e.position LIMIT ?",
            (source_run_id, after, limit),
        ):
            check_cancel(self._cancel)
            self.cost.rows += 1
            self.cost.body_chars += len(body)
            rows.append((int(position), Event.from_jsonl(body)))
        return tuple(rows)

    def _has_table(self, name: str) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)
            ).fetchone()
            is not None
        )

    def scan(self, selection: EventFilter, *, purpose: str) -> Iterator[tuple[int, Event]]:
        """Stream a declared scope (e.g. full text search), never collect an entire Session."""
        if not purpose or (
            selection.kinds is None
            and selection.ids is None
            and selection.before is None
            and selection.run_id is None
            and not selection.attachments
        ):
            raise ValueError("streaming reads require a purpose and an explicit scope")
        self.cost.mode = "stream"
        while batch := self.events(selection):
            yield from batch
            selection = replace(selection, after=batch[-1][0])

    def event(self, event_id: str, *, active: bool = True) -> Event | None:
        rows = self.events(EventFilter(ids=(event_id,), active=active), limit=1)
        return rows[0][1] if rows else None

    def latest(self, *kinds: str, run_id: str | None = None, active: bool = True) -> Event | None:
        rows = self.events(
            EventFilter(kinds=kinds, run_id=run_id, active=active), limit=1, reverse=True
        )
        return rows[0][1] if rows else None

    def latest_editable_input(self) -> Event | None:
        """Last active user input by journal position, preserving its original event type."""
        # One indexed seek per kind also bounds work after a long series of tool events.
        candidates = (
            row
            for kind in USER_INPUT_EVENT_TYPES
            for row in self.events(EventFilter(kinds=(kind,)), limit=1, reverse=True)
        )
        latest = max(candidates, key=lambda row: row[0], default=None)
        return latest[1] if latest is not None else None

    def latest_human_input_at(self) -> datetime | None:
        """Time of the latest active human message, including a receipt awaiting application."""
        check_cancel(self._cancel)
        self.cost.requested_limit += 1
        row = self._db.execute(
            f"SELECT json_extract(body,'$.ts') FROM events WHERE {ACTIVE_HUMAN_INPUT} "
            "ORDER BY position DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        self.cost.rows += 1
        return datetime.fromisoformat(row[0])

    def continuation(self, source_run_id: str | None = None) -> ContinuationTarget:
        boundary = self._db.execute(
            f"SELECT position,body FROM events WHERE active=1 AND {EXECUTION_START} ORDER BY position DESC LIMIT 1"
        ).fetchone()
        facts = []
        if boundary:
            for (body,) in self._db.execute(
                "SELECT recovery FROM events WHERE active=1 AND position>=? AND recovery IS NOT NULL ORDER BY position",
                (boundary[0],),
            ):
                check_cancel(self._cancel)
                facts.append(Event.from_jsonl(body))
        target = continuation_target(facts, source_run_id)
        assert boundary
        return replace(target, user_event=Event.from_jsonl(boundary[1]))

    def search_events(self) -> Iterator[Event]:
        # Drive the lookup from the text projection, including on older indexes
        # without active_position. Order integer keys before fetching bodies so
        # SQLite need not sort the contents of the entire conversation.
        for (body,) in self._db.execute(
            "SELECT v.body FROM events e CROSS JOIN text_views v ON v.uuid=e.uuid "
            "WHERE e.position IN ("
            "SELECT a.position FROM text_views t CROSS JOIN events a ON a.uuid=t.uuid "
            "WHERE a.active=1) ORDER BY e.position"
        ):
            check_cancel(self._cancel)
            self.cost.rows += 1
            self.cost.body_chars += len(body)
            yield Event.from_jsonl(body)

    def conversation_ids(self) -> tuple[str, ...]:
        result = []
        for (uid,) in self._db.execute(
            "SELECT v.uuid FROM text_views v CROSS JOIN events e ON e.uuid=v.uuid "
            "WHERE v.recall=1 AND e.active=1 ORDER BY e.position"
        ):
            check_cancel(self._cancel)
            self.cost.rows += 1
            result.append(str(uid))
        return tuple(result)

    def inactive_in_range(self, start: int, end: int) -> bool:
        return (
            self._db.execute(
                "SELECT 1 FROM journal_positions p JOIN inactive i ON p.uuid=i.uuid WHERE p.position>=? AND p.position<=? LIMIT 1",
                (start, end),
            ).fetchone()
            is not None
        )

    def source_range(self, first: str, last: str) -> tuple[int, int] | None:
        rows = dict(
            self._db.execute(
                "SELECT uuid,position FROM journal_positions WHERE uuid IN (?,?)", (first, last)
            )
        )
        if first not in rows or last not in rows or rows[first] > rows[last]:
            return None
        return int(rows[first]), int(rows[last])
