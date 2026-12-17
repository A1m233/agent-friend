"""Durable receipt and application records for human input to a running session."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Sequence
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid5

from .errors import SessionCorruptError
from .events import Event

if TYPE_CHECKING:
    from ..session_requests.user_input import UserInput


def received_user_input(message: UserInput, run_id: str) -> Event:
    """Preserve the trusted input origin separately from displayable user content."""
    event = received_input_event(
        message.message_id,
        run_id,
        message.event_payload(),
        request_fingerprint=message.fingerprint,
        source=message.source,
    )
    return replace(
        event,
        meta={
            **event.meta,
            **(
                {"input_session_created_at": message.expected_session_created_at.isoformat()}
                if message.expected_session_created_at is not None
                else {}
            ),
            "input_route": {
                "surface": message.surface,
                "interaction_destination_id": message.interaction_destination_id,
                "turn_context": message.turn_context,
            },
        },
    )


def restore_user_input(event: Event) -> UserInput:
    """Reconstruct a previously admitted input for an explicitly resumed execution."""
    from ..attachments.models import AttachmentRef
    from ..message_references import parse_quoted_text_references
    from ..session_requests.user_input import UserInput
    from ..skills.models import SkillSelection
    from ..system_prompt.surfaces import InteractionSurfaceId

    try:
        if event.type != "user_input_received":
            raise ValueError("expected a receipt")
        route = event.meta["input_route"]
        if not isinstance(route, dict) or any(
            val is not None and not isinstance(val, str) for val in route.values()
        ):
            raise ValueError("invalid route")
        surface = route.get("surface")
        created = event.meta.get("input_session_created_at")
        message = UserInput(
            message_id=event.uuid,
            text=event.payload["content"],
            attachments=tuple(
                AttachmentRef.from_dict(ref) for ref in event.payload.get("attachments", [])
            ),
            references=tuple(parse_quoted_text_references(event.payload.get("references", []))),
            skills=tuple(SkillSelection(**item) for item in event.payload.get("skills", [])),
            source=event.meta["input_source"],
            surface=InteractionSurfaceId(surface) if surface is not None else None,
            interaction_destination_id=route.get("interaction_destination_id"),
            turn_context=route.get("turn_context"),
            expected_session_created_at=datetime.fromisoformat(created) if created else None,
        )
        if message.fingerprint != event.meta["request_fingerprint"]:
            raise ValueError("input fingerprint mismatch")
        return message
    except (KeyError, TypeError, ValueError) as exc:
        raise SessionCorruptError("persisted user input failed verification") from exc


def received_input_event(
    message_id: str,
    run_id: str,
    payload: dict[str, Any],
    *,
    request_fingerprint: str,
    source: dict[str, Any],
    previous_event_id: str | None = None,
    ts: datetime | None = None,
) -> Event:
    """Create the receipt. The writer assigns the authoritative journal predecessor."""
    if not message_id or not run_id or not request_fingerprint:
        raise ValueError("received input requires message, run and request fingerprint")
    if not isinstance(payload.get("content"), str):
        raise ValueError("received input requires a text field")
    return Event(
        type="user_input_received",
        uuid=message_id,
        ts=ts or datetime.now(UTC),
        payload=deepcopy(payload),
        meta={
            "run_id": run_id,
            "request_fingerprint": request_fingerprint,
            "input_source": deepcopy(source),
            "previous_event_id": previous_event_id,
        },
    )


def applied_input_event(
    run_id: str,
    generation: int,
    message_ids: Sequence[str],
    *,
    ts: datetime | None = None,
) -> Event:
    """An immutable ordered batch. Retrying a generation reuses its checkpoint ID."""
    ids = list(message_ids)
    if (
        not run_id
        or type(generation) is not int
        or generation < 0
        or isinstance(message_ids, str)
        or not ids
        or not all(isinstance(uid, str) and uid for uid in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("invalid input application batch")
    key = json.dumps(["agent-friend/input_applied", run_id, generation])
    return Event(
        type="input_applied",
        uuid=str(uuid5(NAMESPACE_URL, key)),
        ts=ts or datetime.now(UTC),
        payload={"run_id": run_id, "generation": generation, "message_ids": ids},
        meta={"run_id": run_id},
    )


def continuation_source(start: Event | None, run_id: str) -> str | None:
    if (
        start is None
        or start.type != "run_started"
        or start.meta.get("run_id") != run_id
        or start.payload.get("run_id") != run_id
    ):
        return None
    source = start.payload.get("source_run_id")
    return source if isinstance(source, str) and source else None


def applied_receipt_ids(events: Sequence[Event]) -> set[str]:
    """Identify receipts adopted by their owner or its explicitly linked continuation."""
    receipt_owners: dict[str, str] = {}
    continuation_sources: dict[str, str | None] = {}
    applied: set[str] = set()
    for event in events:
        owner = event.meta.get("run_id")
        if not isinstance(owner, str) or not owner:
            continue
        if event.type == "user_input_received":
            receipt_owners[event.uuid] = owner
        elif event.type == "run_started":
            continuation_sources[owner] = continuation_source(event, owner)
        elif event.type == "input_applied":
            # Both the receipt and any continuation relationship must predate the checkpoint.
            allowed_owners = (owner, continuation_sources.get(owner))
            applied.update(
                uid
                for uid in event.payload["message_ids"]
                if uid in receipt_owners and receipt_owners[uid] in allowed_owners
            )
    return applied


def has_system_task_trigger(events: Sequence[Event]) -> bool:
    """Distinguish an autonomous task from independent messages delivered during a turn."""
    triggers = [e for e in events if e.type == "system_trigger"]
    if not triggers:
        return False
    # A prepared share is written as a marker and an assistant message. Only a
    # complete pair from the delivery writer is independent of the human task.
    shares = {
        e.uuid: e
        for e in events
        if e.type == "assistant_message" and e.meta.get("deferred_delivery") is True
    }
    for marker in triggers:
        source = marker.meta.get("message_source")
        if (
            marker.meta.get("deferred_delivery") is not True
            or marker.payload.get("source_kind") != "cross_session_message"
            or not isinstance(source, dict)
            or source.get("kind") != "agent_initiated"
            or not all(
                isinstance(source.get(key), str) and source[key]
                for key in ("delivery_id", "source_session_id", "source_run_id")
            )
        ):
            return True
        delivery_id = source["delivery_id"]
        owner = f"delivery-{delivery_id}"
        share = shares.get(owner)
        if (
            marker.uuid != f"delivery-source-{delivery_id}"
            or marker.meta.get("run_id") != owner
            or share is None
            or share.meta.get("run_id") != owner
            or share.meta.get("message_source") != source
        ):
            return True
    return False


def starts_execution(event: Event) -> bool:
    """Display history has one boundary per message, recovery one per execution."""
    if event.type == "user_input_received" or (
        event.type == "user_message" and "input_starts_run" in event.meta
    ):
        return event.meta.get("input_starts_run") is True
    return event.type in {"user_message", "system_trigger"} and not event.meta.get(
        "deferred_delivery"
    )


def platform_message_keys(event: Event) -> tuple[str, ...]:
    source = event.meta.get("input_source")
    keys = source.get("platform_message_keys", []) if isinstance(source, dict) else []
    if not isinstance(keys, list) or any(not isinstance(key, str) or not key for key in keys):
        raise ValueError("invalid platform message keys")
    return tuple(dict.fromkeys(keys))


def user_message(event: Event, *, applied: bool = False) -> Event:
    """Render a receipt as a product message, keeping routing and retry data private."""
    return replace(
        event,
        type="user_message",
        payload={
            key: event.payload[key]
            for key in ("content", "attachments", "references")
            if key in event.payload
        },
        meta={
            **{
                key: event.meta[key]
                for key in ("run_id", "input_starts_run", "previous_event_id")
                if key in event.meta
            },
            "input_status": "applied" if applied else "received",
        },
    )


def events_at_application(active: list[Event]) -> list[Event]:
    """Restore model order from the original bodies and the ordered application checkpoints."""
    if not any(
        e.type in {"user_input_received", "input_applied", "delivery_applied"}
        or e.meta.get("deferred_delivery")
        for e in active
    ):
        return active
    return list(iter_application_events(active, {}))


def iter_application_events(events: Iterable[Event], pending: dict[str, Event]) -> Iterator[Event]:
    """Consume committed rows in order, carrying unapplied receipts across batches."""
    for event in events:
        if event.type == "user_input_received" or event.meta.get("deferred_delivery"):
            pending[event.uuid] = event
        elif event.type in {"input_applied", "delivery_applied"}:
            ids = event.payload.get("message_ids", [])
            deliveries = event.payload.get("delivery_event_ids", [])
            if (
                not isinstance(ids, list)
                or not isinstance(deliveries, list)
                or not (ids or deliveries)
                or any(not isinstance(uid, str) for uid in (*ids, *deliveries))
            ):
                raise SessionCorruptError("invalid input application checkpoint")
            selected = set(ids + deliveries)
            if len(selected) != len(ids) + len(deliveries) or not selected <= pending.keys():
                raise SessionCorruptError("input application has no active unconsumed receipt")
            ordered = [key for key in pending if key in selected] if deliveries else ids
            for uid in ordered:
                receipt = pending.pop(uid)
                if uid in deliveries and receipt.meta.get("deferred_delivery"):
                    yield receipt
                elif uid in ids and receipt.type == "user_input_received":
                    yield replace(user_message(receipt), meta={"run_id": event.meta["run_id"]})
                else:
                    raise SessionCorruptError("input application has no active unconsumed receipt")
        else:
            yield event


def active_application(event: Event, inactive: set[str]) -> Event | None:
    """An edit can invalidate only one message from a single sampling batch."""
    if event.type in {"input_applied", "delivery_applied"} and event.payload.get(
        "delivery_event_ids"
    ):
        kept = [uid for uid in event.payload["delivery_event_ids"] if uid not in inactive]
        event = replace(event, payload={**event.payload, "delivery_event_ids": kept})
        if event.type == "delivery_applied" and not kept:
            return None
    if event.type == "input_applied":
        ids = event.payload["message_ids"]
        surviving = [uid for uid in ids if uid not in inactive]
        if len(surviving) != len(ids):
            return (
                replace(event, payload={**event.payload, "message_ids": surviving})
                if surviving or event.payload.get("delivery_event_ids")
                else None
            )
    return event


def steered_rewrite_prefix(
    active_events: list[Event], target_index: int, *, control_types: frozenset[str]
) -> tuple[list[Event], list[str]]:
    """Preserve earlier inputs and their already-dispatched work when editing a follow-up."""
    target = active_events[target_index]
    prefix = list(active_events[:target_index])
    tail = active_events[target_index:]
    prior_inputs = {e.uuid for e in prefix if e.type in {"user_message", "user_input_received"}}
    deliveries_to_keep = {e.uuid for e in active_events if e.meta.get("deferred_delivery")}
    run_id = target.meta.get("run_id")
    independent_runs = {
        owner
        for event in tail
        if event.type == "system_trigger"
        and isinstance(owner := event.meta.get("run_id"), str)
        and owner != run_id
    }

    def call_key(event: Event) -> tuple[str, str] | None:
        owner = event.meta.get("run_id")
        if not isinstance(owner, str) or not owner:
            return None
        key = event.payload.get("event_tool_call_id") or event.payload.get("tool_call_id")
        return (owner, key) if isinstance(key, str) and key else None

    dispatched = {
        key for e in prefix if e.type == "tool_call_request" and (key := call_key(e)) is not None
    }
    inactive: list[str] = []
    for event in tail:
        if event.type in control_types:
            continue
        source = event.meta.get("message_source")
        owner = event.meta.get("run_id")
        if event.type not in {"input_applied", "delivery_applied"} and (
            event.type == "system_trigger"
            or event.uuid in deliveries_to_keep
            or (isinstance(owner, str) and owner in independent_runs)
            or (isinstance(source, dict) and source.get("kind") == "agent_initiated")
        ):
            prefix.append(event)
            continue
        if event.type in {"input_applied", "delivery_applied"}:
            survivors = [uid for uid in event.payload.get("message_ids", []) if uid in prior_inputs]
            deliveries = [
                uid
                for uid in event.payload.get("delivery_event_ids", [])
                if uid in deliveries_to_keep
            ]
            if survivors or deliveries:
                payload = dict(event.payload)
                if "message_ids" in payload:
                    payload["message_ids"] = survivors
                if "delivery_event_ids" in payload:
                    payload["delivery_event_ids"] = deliveries
                prefix.append(replace(event, payload=payload))
                continue
        elif (
            event.type in {"tool_call_result", "tool_execution_checkpoint"}
            and call_key(event) in dispatched
        ) or (
            event.type == "assistant_message"
            and event.meta.get("run_id") == run_id
            and event.meta.get("reply_to_user_message_id") in prior_inputs
        ):
            prefix.append(event)
            continue
        inactive.append(event.uuid)
    return prefix, inactive
