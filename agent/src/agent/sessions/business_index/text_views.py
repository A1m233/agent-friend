"""Small text/search facts, maintained with the business journal transaction."""

from __future__ import annotations

import sqlite3
from dataclasses import replace

from ..events import USER_INPUT_EVENT_TYPES, Event
from ..recall.snapshot import conversation_event
from . import message_visibility

# Mirrors the request_source flag below: a declared, non-null kind identifies a
# system input. Keep the partial index and its reader on the same predicate.
ACTIVE_HUMAN_INPUT = (
    "active=1 AND kind IN (" + ",".join(repr(kind) for kind in USER_INPUT_EVENT_TYPES) + ") "
    "AND json_extract(body,'$.payload.request_source.kind') IS NULL"
)

DDL = (
    "CREATE TABLE text_views (uuid TEXT PRIMARY KEY, kind TEXT NOT NULL, body TEXT NOT NULL, partial INTEGER NOT NULL, request_source INTEGER NOT NULL, run_id TEXT, hidden_trigger INTEGER NOT NULL, proactive INTEGER NOT NULL, recall INTEGER NOT NULL,active_position INTEGER,visible INTEGER NOT NULL DEFAULT 0)",
    "CREATE INDEX text_run ON text_views(run_id,hidden_trigger)",
    "CREATE INDEX text_recall ON text_views(recall,uuid)",
    *message_visibility.INDEXES,
)


def insert(
    db: sqlite3.Connection, event: Event, active_position: int | None, *, with_pages: bool
) -> None:
    if event.type not in {
        "user_message",
        "user_input_received",
        "assistant_message",
        "system_trigger",
        "todo_reminder",
        "tool_call_request",
        "run_error",
    }:
        return
    payload = event.payload
    fields = {
        "user_message": ("content", "attachments"),
        "user_input_received": ("content", "attachments"),
        "assistant_message": ("content",),
        "system_trigger": ("output_visibility", "presentation", "source_kind"),
        "todo_reminder": ("presentation",),
    }.get(event.type, ())
    lean = replace(
        event,
        payload={key: payload[key] for key in fields if key in payload},
        meta={"run_id": event.meta["run_id"]} if "run_id" in event.meta else {},
    )
    request = payload.get("request_source")
    source = event.meta.get("message_source")
    run_id = event.meta.get("run_id")
    partial = bool(payload.get("partial"))
    request_source = isinstance(request, dict) and request.get("kind") is not None
    hidden_trigger = (
        event.type == "system_trigger" and payload.get("presentation", "ambient") != "conversation"
    )
    facts = (
        event.uuid,
        event.type,
        lean.to_jsonl(),
        partial,
        request_source,
        run_id,
        hidden_trigger,
        isinstance(source, dict) and source.get("kind") == "agent_initiated",
        conversation_event(event) is not None,
    )
    if not with_pages:
        db.execute(
            "INSERT INTO text_views (uuid,kind,body,partial,request_source,run_id,hidden_trigger,proactive,recall) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            facts,
        )
        return
    candidate = (
        active_position is not None
        and event.type in {"user_message", "user_input_received", "assistant_message"}
        and not partial
        and not (event.type == "user_message" and request_source)
    )
    db.execute(
        f"INSERT INTO text_views VALUES (?,?,?,?,?,?,?,?,?,?,{message_visibility.INSERT_VISIBLE})",
        (*facts, active_position, candidate, run_id),
    )
    if active_position is not None and hidden_trigger and run_id is not None:
        message_visibility.hide_run(db, run_id)
