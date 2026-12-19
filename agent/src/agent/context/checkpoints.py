"""Validate compaction checkpoints in their declared message identity domain."""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Literal

from ..attachments import AttachmentRef
from ..message_references import parse_quoted_text_references
from ..messages import Message
from ..request_context.source import request_source_meta
from .errors import ContextCompactionUnavailableError
from .protocol import CompactionRecord, PriorSummary, SummaryCoverage
from .summary_coverage import (
    bind_coverage,
    checkpoint_prefix_digest,
    verified_coverage,
    with_summary_coverage,
)
from .summary_prompt import render_summary_as_context
from .task_anchor import (
    TASK_ANCHOR_VERSION,
    anchor_content_digest,
    task_anchor_message,
    user_source_digest,
)

if TYPE_CHECKING:
    from ..sessions import Event

CheckpointStatus = Literal["none", "valid", "materialized", "legacy_revalidated", "invalid"]


@dataclass(frozen=True)
class PriorSummaryResolution:
    """One checkpoint validation result over frozen events and message history."""

    prior_summary: PriorSummary | None
    status: CheckpointStatus
    invalid_reason: str = ""


def summary_message(summary: str, message_uuid: str, checkpoint_id: str) -> Message:
    """A durable model item; its identity survives folding and rollout restoration."""
    return Message(
        role="system",
        content=render_summary_as_context(summary),
        uuid=message_uuid,
        meta={"synthetic": "context_summary", "compaction_id": checkpoint_id},
    )


def compaction_payload(record: CompactionRecord) -> dict[str, object]:
    """Keep checkpoint serialization in sync with its versioned contract."""
    payload = asdict(record)
    payload.pop("activity_id", None)
    if record.coverage is None:
        payload.pop("coverage")
    else:
        coverage = payload["coverage"]
        coverage["replaced_uuids"] = list(record.coverage.replaced_uuids)
        coverage["summary_source_uuids"] = list(record.coverage.summary_source_uuids)
        coverage["omitted_turns"] = [list(turn) for turn in record.coverage.omitted_turns]
        coverage["source_event_uuids"] = [list(row) for row in record.coverage.source_event_uuids]
    return payload


def _applied_receipts(events: list[Event], *, before: Event | None = None) -> set[str]:
    applied: set[str] = set()
    for event in events:
        if event is before:
            break
        if event.type == "input_applied":
            applied.update(event.payload["message_ids"])
        if event.type in {"input_applied", "delivery_applied"}:
            applied.update(event.payload.get("delivery_event_ids", ()))
    return applied


def _restore_task_anchor(comp: Event, events: list[Event], applied: set[str]) -> Message | None:
    payload = comp.payload
    if payload.get("task_anchor_version") != TASK_ANCHOR_VERSION:
        return None
    source_uuid = payload.get("source_user_event_uuid")
    source = next(
        (
            event
            for event in events
            if event.uuid == source_uuid
            and (
                event.type == "user_message"
                or (event.type == "user_input_received" and event.uuid in applied)
            )
        ),
        None,
    )
    anchor_uuid = payload.get("task_anchor_uuid")
    if (
        source is None
        or not isinstance(source.payload.get("content", ""), str)
        or not isinstance(anchor_uuid, str)
        or not anchor_uuid
        or anchor_uuid == source_uuid
        or user_source_digest(source.payload) != payload.get("source_user_sha256")
    ):
        return None
    try:
        user = Message(
            role="user",
            content=source.payload.get("content", ""),
            uuid=source.uuid,
            meta=request_source_meta(source.payload.get("request_source")),
            attachments=[
                AttachmentRef.from_dict(item) for item in source.payload.get("attachments", [])
            ],
            references=parse_quoted_text_references(source.payload.get("references", [])),
        )
        anchor = replace(task_anchor_message(user), uuid=anchor_uuid)
    except (TypeError, ValueError, KeyError):
        return None
    if anchor_content_digest(anchor) != payload.get("task_anchor_sha256"):
        return None
    return anchor


def bind_business_boundary(
    record: CompactionRecord, history: list[Message], events: list[Event]
) -> CompactionRecord:
    """Keep only a business identity proven to precede the model cutoff.

    A conservative earlier boundary retains extra raw context rather than inventing
    an event mapping for model-only messages.
    """
    cut = next(
        (
            index
            for index, message in enumerate(history)
            if message.uuid == record.covered_through_uuid
        ),
        None,
    )
    previous = next((ev for ev in reversed(events) if ev.type == "compaction"), None)
    if record.checkpoint_version == 5:
        prior = resolve_prior_summary(events, history, scope="model")
        if cut is None or prior.status == "invalid":
            raise ContextCompactionUnavailableError(
                "会话已变化，请按最新内容重新恢复。", reason="source_changed"
            )
        return bind_coverage(record, history[: cut + 1], events, prior.prior_summary)
    if previous is not None and previous.payload.get("checkpoint_version") == 5:
        # A failed parent lookup cannot turn an existing gap into full coverage.
        raise ContextCompactionUnavailableError(
            "会话已变化，请按最新内容重新恢复。", reason="source_changed"
        )
    if cut is None:
        return record
    prefix = history[: cut + 1]
    covered_ids = {item.uuid for item in prefix}
    if (
        record.checkpoint_version >= 3
        and record.summary_source_from_uuid not in covered_ids
        and resolve_prior_summary(events, history, scope="model").status
        in {"valid", "legacy_revalidated"}
    ):
        # A validated, unmaterialized prior was folded for the summary request.
        # Restoration still checks the prefix in the original identity domain.
        record = replace(
            record,
            summary_source_from_uuid=prefix[0].uuid,
            model_prefix_sha256=checkpoint_prefix_digest(item.uuid for item in prefix),
        )
    applied = _applied_receipts(events)
    folded_end = -1
    if applied and any(message.meta.get("synthetic") == "context_summary" for message in prefix):
        prior = resolve_prior_summary(events, history, scope="model")
        if prior.status == "materialized" and prior.prior_summary is not None:
            covered = prior.prior_summary.business_covered_through_uuid
            folded_end = next((index for index, ev in enumerate(events) if ev.uuid == covered), -1)
    eligible = {}
    for index, event in enumerate(events):
        if event.type == "user_input_received" or event.meta.get("deferred_delivery"):
            # A receipt can precede an older tool's result in the journal,
            # although the model reads that result before the new user input.
            if event.uuid not in applied or (index > folded_end and event.uuid not in covered_ids):
                break
            if event.type != "system_trigger":
                eligible[event.uuid] = index
        elif event.type in {"user_message", "assistant_message", "tool_call_result"}:
            eligible[event.uuid] = index
    candidates = [eligible[item.uuid] for item in prefix if item.uuid in eligible]
    if folded_end >= 0:
        candidates.append(folded_end)
    if not candidates:
        return record
    index = max(candidates)
    if any(eligible[item.uuid] <= index for item in history[cut + 1 :] if item.uuid in eligible):
        return record
    return replace(
        record,
        business_covered_through_uuid=events[index].uuid,
        business_prefix_sha256=checkpoint_prefix_digest(
            event.uuid for event in events[: index + 1]
        ),
    )


def _invalid(reason: str) -> PriorSummaryResolution:
    return PriorSummaryResolution(None, "invalid", reason)


def _business_boundary(comp: Event, events: list[Event], applied: set[str]) -> str:
    covered = comp.payload.get("business_covered_through_uuid")
    if not isinstance(covered, str) or not covered:
        return ""
    index = next((index for index, event in enumerate(events) if event.uuid == covered), None)
    if index is None or events[index].type not in {
        "user_message",
        "user_input_received",
        "assistant_message",
        "tool_call_result",
    }:
        return ""
    if any(
        (event.type == "user_input_received" or event.meta.get("deferred_delivery"))
        and event.uuid not in applied
        for event in events[: index + 1]
    ):
        return ""
    digest = checkpoint_prefix_digest(event.uuid for event in events[: index + 1])
    return covered if digest == comp.payload.get("business_prefix_sha256") else ""


def resolve_prior_summary(
    events: list[Event],
    messages: list[Message],
    *,
    scope: Literal["business", "model"] = "business",
) -> PriorSummaryResolution:
    """Resolve without crossing identity domains or guessing legacy summary matches."""
    comp = next((event for event in reversed(events) if event.type == "compaction"), None)
    return resolve_summary_source(summary_source(events, comp), messages, scope=scope)


@dataclass(frozen=True)
class SummarySource:
    """Business evidence for a checkpoint, independent of the current model messages."""

    checkpoint: Event
    version: int
    prompt_version: int
    omitted: int
    business_covered: str
    task_anchor: Message | None
    coverage: SummaryCoverage | None = None

    @property
    def reusable_on_append(self) -> bool:
        # Legacy membership checks and unproven boundaries may change on append.
        return self.version >= 3 and (
            not self.checkpoint.payload.get("business_covered_through_uuid")
            or bool(self.business_covered)
        )


def summary_source(
    events: list[Event], comp: Event | None
) -> SummarySource | PriorSummaryResolution:
    """Verify membership, receipt order and the digest of the original business prefix."""
    if comp is None:
        return PriorSummaryResolution(None, "none")
    summary = comp.payload.get("summary", "")
    covered = comp.payload.get("covered_through_uuid", "")
    if not isinstance(summary, str) or not summary or not isinstance(covered, str) or not covered:
        return _invalid("missing_summary_or_covered_boundary")
    try:
        version = int(comp.payload.get("checkpoint_version", 1))
        prompt_version = int(comp.payload.get("summary_prompt_version", 0))
        omitted = int(comp.payload.get("omitted_before_count", 0))
    except (TypeError, ValueError):
        return _invalid("invalid_checkpoint_version")
    if version not in {1, 2, 3, 4, 5}:
        return _invalid("unsupported_checkpoint_version")
    applied = _applied_receipts(events, before=comp) if version >= 3 else set()
    coverage = None
    if version == 5:
        try:
            coverage = verified_coverage(events, comp)
        except ContextCompactionUnavailableError:
            return _invalid("summary_application_mismatch")
        if coverage is None:
            return _invalid("summary_coverage_mismatch")
    elif comp.payload.get("coverage") is not None:
        return _invalid("unexpected_summary_coverage")
    needs_anchor = version == 4 or (
        version == 5
        and any(
            comp.payload.get(key)
            for key in (
                "task_anchor_version",
                "task_anchor_uuid",
                "task_anchor_sha256",
                "source_user_event_uuid",
                "source_user_sha256",
            )
        )
    )
    task_anchor = _restore_task_anchor(comp, events, applied) if needs_anchor else None
    if needs_anchor and task_anchor is None:
        return _invalid("task_anchor_source_mismatch")
    if version < 3:
        business_covered = covered if any(event.uuid == covered for event in events) else ""
    else:
        business_covered = _business_boundary(comp, events, applied)
    return SummarySource(
        comp, version, prompt_version, omitted, business_covered, task_anchor, coverage
    )


def resolve_summary_source(
    evidence: SummarySource | PriorSummaryResolution,
    messages: list[Message],
    *,
    scope: Literal["business", "model"],
) -> PriorSummaryResolution:
    """Recheck the supplied history even when the business evidence is unchanged."""
    if isinstance(evidence, PriorSummaryResolution):
        return evidence
    comp = evidence.checkpoint
    version = evidence.version
    summary = comp.payload["summary"]
    covered = comp.payload["covered_through_uuid"]
    source = str(comp.payload.get("summary_source_from_uuid", ""))
    retained = str(comp.payload.get("retained_from_uuid", ""))
    business_covered = evidence.business_covered
    task_anchor = evidence.task_anchor
    message_uuid = ""
    materialized = False
    indices = {message.uuid: index for index, message in enumerate(messages)}
    if len(indices) != len(messages):
        return _invalid("duplicate_message_identities")
    if version >= 3:
        if comp.payload.get("scope") != "model":
            return _invalid("invalid_checkpoint_scope")
        if comp.payload.get("business_covered_through_uuid") and not business_covered:
            return _invalid("business_prefix_mismatch")
        if scope == "business":
            if not business_covered:
                return _invalid("business_boundary_not_verified")
            return PriorSummaryResolution(
                PriorSummary(summary, business_covered, checkpoint_version=version), "valid"
            )
        summary_id = comp.payload.get("summary_message_uuid")
        if not isinstance(summary_id, str) or not summary_id:
            return _invalid("missing_summary_identity")
        message_uuid = summary_id
    elif scope == "model" and comp.uuid:
        # A verified legacy migration materializes its own model item. There
        # was no durable summary item ID in v1/v2, so require a unique explicit
        # checkpoint reference and the same content and tail checks as v3+.
        marked = [item.uuid for item in messages if item.meta.get("compaction_id") == comp.uuid]
        if marked:
            if len(marked) != 1 or not marked[0] or covered in indices or source in indices:
                return _invalid("materialized_summary_mismatch")
            message_uuid = marked[0]
    if message_uuid:
        summary_index = indices.get(message_uuid)
        if summary_index is not None:
            item = messages[summary_index]
            covered_item = messages[indices[covered]] if covered in indices else None
            retained_index = indices.get(retained) if retained else len(messages)
            if evidence.coverage is not None and any(
                uid in indices
                and messages[indices[uid]].meta.get("synthetic") != "skill_catalog_state"
                for uid in evidence.coverage.replaced_uuids
            ):
                return _invalid("materialized_summary_mismatch")
            if (
                item.role != "system"
                or item.meta.get("synthetic") != "context_summary"
                or item.meta.get("compaction_id") != comp.uuid
                or item.content != render_summary_as_context(summary)
                # The context policy deliberately retains the latest skill catalog,
                # even if it was also the final item in the compacted prefix.
                or (
                    covered_item is not None
                    and covered_item.meta.get("synthetic") != "skill_catalog_state"
                )
                or retained_index is None
                or retained_index <= summary_index
            ):
                return _invalid("materialized_summary_mismatch")
            materialized = True
            if task_anchor is not None:
                anchor_index = indices.get(task_anchor.uuid)
                if (
                    anchor_index is None
                    or anchor_index != summary_index + 1
                    or retained_index <= anchor_index
                    or str(comp.payload.get("source_user_event_uuid")) in indices
                ):
                    return _invalid("materialized_task_anchor_mismatch")
                actual = messages[anchor_index]
                if (
                    actual.role != task_anchor.role
                    or actual.content != task_anchor.content
                    or any(actual.meta.get(key) != value for key, value in task_anchor.meta.items())
                ):
                    return _invalid("materialized_task_anchor_mismatch")
    if not materialized:
        covered_index = indices.get(covered)
        if covered_index is None:
            return _invalid("covered_boundary_not_active")
        if version >= 2:
            source_index = indices.get(source)
            if (
                source_index is None
                and evidence.coverage is not None
                and evidence.coverage.parent_checkpoint_id
            ):
                # A folded parent summary was included in the transcript. The
                # raw prefix itself is checked in full below.
                source_index = 0
            retained_index = indices.get(retained) if retained else len(messages)
            if (
                source_index is None
                or retained_index is None
                or source_index > covered_index
                # No retained tail describes the original candidate, not the
                # absence of later accepted messages after a cold restart.
                or (bool(retained) and retained_index != covered_index + 1)
            ):
                return _invalid("checkpoint_boundaries_not_contiguous")
        if version >= 3:
            digest = checkpoint_prefix_digest(
                message.uuid for message in messages[: covered_index + 1]
            )
            if digest != comp.payload.get("model_prefix_sha256"):
                return _invalid("model_prefix_mismatch")
    return PriorSummaryResolution(
        PriorSummary(
            summary=summary,
            covered_through_uuid=covered,
            checkpoint_version=version,
            summary_prompt_version=evidence.prompt_version,
            summary_source_from_uuid=source,
            retained_from_uuid=retained,
            omitted_before_count=evidence.omitted,
            scope=scope,
            summary_message_uuid=message_uuid,
            checkpoint_id=comp.uuid,
            materialized=materialized,
            business_covered_through_uuid=business_covered,
            task_anchor_uuid=task_anchor.uuid if task_anchor else "",
            source_user_event_uuid=str(comp.payload.get("source_user_event_uuid", "")),
            source_user_sha256=str(comp.payload.get("source_user_sha256", "")),
            task_anchor_sha256=str(comp.payload.get("task_anchor_sha256", "")),
            task_anchor_version=TASK_ANCHOR_VERSION if task_anchor else 0,
            task_anchor=copy.deepcopy(task_anchor),
            coverage=evidence.coverage,
        ),
        "materialized" if materialized else "legacy_revalidated" if version == 1 else "valid",
    )


__all__ = [
    "CheckpointStatus",
    "PriorSummaryResolution",
    "checkpoint_prefix_digest",
    "resolve_prior_summary",
    "with_summary_coverage",
]
