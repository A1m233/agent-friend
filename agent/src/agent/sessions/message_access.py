"""Bounded business-message reads shared by tools and companionship snapshots."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from .events import Event
from .query import CancelCheck, check_cancel
from .read_views.display import display_event
from .store_types import SourceVersion


@dataclass(frozen=True)
class MessagePage:
    session_id: str
    epoch: str
    upper: int
    messages: tuple[tuple[int, Event], ...]
    has_more: bool
    counts: dict[str, int]
    anchor_position: int | None


# While an older compatible index is owned by another writer, read directly
# from its normalized event/text facts using the same visibility policy.
_LEGACY_VISIBLE = """e.active=1 AND m.kind IN ('user_message','user_input_received','assistant_message')
AND m.partial=0 AND NOT (m.kind='user_message' AND m.request_source=1)
AND NOT EXISTS (SELECT 1 FROM text_views h JOIN events t ON t.uuid=h.uuid
    WHERE t.active=1 AND h.hidden_trigger=1 AND h.run_id=m.run_id)"""


def read_message_page(
    db: sqlite3.Connection,
    version: SourceVersion,
    *,
    limit: int = 20,
    lower: int = -1,
    upper: int | None = None,
    epoch: str | None = None,
    anchor_message_id: str | None = None,
    forward: bool = False,
    cancel_check: CancelCheck = None,
    include_counts: bool = True,
    legacy: bool = False,
) -> MessagePage:
    """Read at most limit messages in a fixed raw-event interval (lower, upper)."""
    if not 1 <= limit <= 100 or lower < -1:
        raise ValueError("invalid message range")
    check_cancel(cancel_check)
    state = db.execute("SELECT * FROM state WHERE id=1").fetchone()
    if state is None or tuple(json.loads(state["version"])) != version:
        raise ValueError("history_changed")
    metadata = json.loads(state["metadata"])
    current_epoch = str(metadata["history_epoch"])
    if epoch is not None and epoch != current_epoch:
        raise ValueError("history_changed")
    if legacy:
        bodies = rows_source = "text_views m JOIN events e ON e.uuid=m.uuid"
        visible, position = _LEGACY_VISIBLE, "e.position"
    else:
        rows_source = "text_views m"
        bodies = rows_source + " JOIN events e ON e.position=m.active_position"
        visible, position = "m.visible=1", "m.active_position"
    anchor_position = None
    if anchor_message_id is not None:
        anchor = db.execute(
            f"SELECT {position} AS position FROM {rows_source} WHERE m.uuid=? AND {visible}",
            (anchor_message_id,),
        ).fetchone()
        if anchor is not None:
            anchor_position = int(anchor["position"])
    end = state["count"] if upper is None else upper
    if end < 0 or end > state["count"] or lower >= end:
        raise ValueError("invalid message range")
    where = f"{visible} AND {position}>? AND {position}<?"
    counts = {"user": 0, "assistant": 0, "proactive": 0}
    if include_counts:
        for row in db.execute(
            f"SELECT m.kind,COUNT(*) AS n,SUM(m.proactive) AS proactive FROM {rows_source} WHERE {where} GROUP BY m.kind",
            (lower, end),
        ):
            counts["assistant" if row["kind"] == "assistant_message" else "user"] += row["n"]
            if row["kind"] == "assistant_message":
                counts["proactive"] = row["proactive"]
    order = "ASC" if forward else "DESC"
    rows = db.execute(
        f"SELECT {position} AS position,e.body FROM {bodies} "
        f"WHERE {where} ORDER BY {position} {order} LIMIT ?",
        (lower, end, limit + 1),
    ).fetchall()
    selected = rows[:limit]
    if not forward:
        selected.reverse()
    messages = tuple((r["position"], display_event(Event.from_jsonl(r["body"]))) for r in selected)
    check_cancel(cancel_check)
    return MessagePage(
        str(metadata["session_id"]),
        current_epoch,
        end,
        messages,
        len(rows) > limit,
        counts,
        anchor_position,
    )


def message_payload(position: int, event: Event, *, max_chars: int = 4000) -> dict[str, Any]:
    content = event.payload.get("content", "")
    text = content if isinstance(content, str) else ""
    return {
        "message_id": event.uuid,
        "position": position,
        "speaker": "assistant" if event.type == "assistant_message" else "user",
        "occurred_at": event.ts.isoformat(),
        "text": text[:max_chars],
        "content_truncated": len(text) > max_chars,
        "attachments": event.payload.get("attachments", []),
        "source": event.meta.get("message_source", {"kind": "conversation"}),
    }
