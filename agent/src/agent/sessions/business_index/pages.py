"""Select complete turns from the business index without reading other bodies."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace

from llm_providers import ModelRuntimeConfig

from ..continuation import ContinuationTarget
from ..events import Event
from ..query import CancelCheck, SessionHistoryPage, check_cancel
from ..read_views.display import display_event
from ..store_types import SourceVersion
from .recovery import EXECUTION_START as EXECUTION_START
from .recovery import RecoveryCache, latest_legacy_row, recover

_RECOVERY_TYPES = {
    "user_message",
    "user_input_received",
    "system_trigger",
    "run_started",
    "run_terminal",
    "run_error",
    "tool_call_request",
    "tool_call_result",
}
_RECOVERY_FIELDS = {
    "run_id",
    "root_run_id",
    "status",
    "recoverable",
    "event_tool_call_id",
    "tool_call_id",
}


def recovery_body(event: Event) -> str | None:
    """Only facts consumed by continuation_target; never duplicate message bodies."""
    if event.type not in _RECOVERY_TYPES:
        return None
    return Event(
        type=event.type,
        uuid=event.uuid,
        ts=event.ts,
        payload={key: value for key, value in event.payload.items() if key in _RECOVERY_FIELDS},
        meta={
            key: event.meta[key]
            for key in ("run_id", "input_starts_run", "deferred_delivery")
            if key in event.meta
        },
    ).to_jsonl()


def page(
    db: sqlite3.Connection,
    version: SourceVersion,
    *,
    turn_limit: int,
    before: str | None = None,
    history_epoch: str | None = None,
    cancel_check: CancelCheck = None,
    display: bool = False,
    missing: dict[str, str] | None = None,
    recovery_cache: RecoveryCache | None = None,
    legacy_indexes: bool = False,
) -> SessionHistoryPage:
    if turn_limit < 1:
        raise ValueError("turn_limit must be positive")
    state = db.execute("SELECT * FROM state WHERE id=1").fetchone()
    if state is None or tuple(json.loads(state["version"])) != version:
        raise ValueError("History changed; reload the latest page")
    metadata = json.loads(state["metadata"])
    if history_epoch is not None and history_epoch != metadata["history_epoch"]:
        raise ValueError("History changed; reload the latest page")
    first = db.execute(
        "SELECT position,uuid FROM events WHERE active=1 ORDER BY position LIMIT 1"
    ).fetchone()
    end = state["count"]
    if before is not None:
        boundary = db.execute(
            "SELECT position,kind FROM events WHERE active=1 AND uuid=?", (before,)
        ).fetchone()
        if boundary is None:
            raise ValueError("history cursor is no longer available")
        end = boundary["position"]
        first_turn = db.execute(
            "SELECT position FROM events WHERE active=1 AND kind IN ('user_message','user_input_received','system_trigger') "
            "ORDER BY position LIMIT 1"
        ).fetchone()
        if (
            first is not None
            and end != first["position"]
            and (
                boundary["kind"] not in {"user_message", "user_input_received", "system_trigger"}
                or (first_turn is not None and end == first_turn["position"])
            )
        ):
            raise ValueError("history cursor must point to a complete turn boundary")
    starts = db.execute(
        "SELECT position,uuid FROM events WHERE active=1 "
        "AND kind IN ('user_message','user_input_received','system_trigger') AND position<? "
        "ORDER BY position DESC LIMIT ?",
        (end, turn_limit + 1),
    ).fetchall()
    # As in SessionQuerySnapshot.page_events, metadata before the first input
    # belongs to that first turn. Never introduce a separate metadata page.
    start = starts[turn_limit - 1] if len(starts) > turn_limit else first
    cursor = start["uuid"] if len(starts) > turn_limit else None
    events = []
    if start is not None:
        query = "SELECT body,0 FROM events WHERE active=1 AND position>=? AND position<? ORDER BY position"
        if (
            display
            and db.execute("SELECT 1 FROM sqlite_schema WHERE name='chat_bodies'").fetchone()
        ):
            query = (
                "SELECT COALESCE(c.body,e.body),c.uuid IS NULL FROM events e "
                "LEFT JOIN chat_bodies c ON c.uuid=e.uuid "
                "WHERE active=1 AND position>=? AND position<? ORDER BY position"
            )
        elif display:
            query = query.replace("body,0", "body,1")
        for row in db.execute(
            query,
            (start["position"], end),
        ):
            check_cancel(cancel_check)
            event = Event.from_jsonl(row[0])
            if display and event.type in {"input_applied", "delivery_applied"}:
                continue
            if display and row[1]:
                event = display_event(event)
                if missing is not None:
                    missing[event.uuid] = event.to_jsonl()
            if display and event.type == "user_message" and "input_status" in event.meta:
                applied = db.execute(
                    "SELECT 1 FROM applied_inputs a JOIN events e ON e.uuid=a.checkpoint_id "
                    "WHERE a.message_id=? AND e.active=1 LIMIT 1",
                    (event.uuid,),
                ).fetchone()
                event = replace(
                    event, meta={**event.meta, "input_status": "applied" if applied else "received"}
                )
            events.append(event)

    def resolve() -> ContinuationTarget | None:
        if legacy_indexes:
            task = latest_legacy_row(
                db,
                ("user_message", "user_input_received", "system_trigger"),
                minimum=0,
                predicate=EXECUTION_START,
            )
        else:
            task = db.execute(
                f"SELECT position,kind FROM events WHERE active=1 AND {EXECUTION_START} "
                "ORDER BY position DESC LIMIT 1"
            ).fetchone()
        if task is None or task["kind"] == "system_trigger":
            return None
        return recover(
            db,
            tail_generation=None,
            start=task["position"],
            check=cancel_check,
            legacy_indexes=legacy_indexes,
        )

    recovery = (
        recovery_cache.read(("business", metadata["session_id"]), version, resolve)
        if recovery_cache is not None
        else resolve()
    )
    check_cancel(cancel_check)
    return SessionHistoryPage(
        session_id=metadata["session_id"],
        initial_title=metadata["title"],
        current_persona=metadata["persona"],
        current_model=metadata["model"],
        current_model_config=ModelRuntimeConfig(metadata["model"], metadata["reasoningPreset"]),
        active_events=tuple(events),
        history_cursor=cursor,
        history_epoch=metadata["history_epoch"],
        recovery=recovery,
    )
