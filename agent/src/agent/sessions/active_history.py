"""Incremental derived views of the committed event prefix of a resident session."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..attachments.input_projection import INPUT_PROJECTION_VERSION
from .events import ROLLOUT_EVENT_TYPES, USER_INPUT_EVENT_TYPES, Event, EventType
from .rollout_encoding import IdentityPrefix
from .steering import active_application, iter_application_events
from .tool_pairing import ToolPairing

if TYPE_CHECKING:
    from ..context.checkpoints import SummarySource
    from ..memory_feed import _SemanticTail

_MODEL_RELEVANT_EVENT_TYPES = frozenset(
    {
        "session_meta",
        "user_message",
        "assistant_message",
        "persona_change",
        "model_change",
        "model_config_change",
        "channel_change",
        "tool_call_request",
        "tool_call_result",
        "model_output_rejection",
        "compaction",
        "tool_context_edit",
        "system_trigger",
        "turn_rewrite",
        "run_error",
        "todo_reminder",
        "provider_reasoning_state",
        "skill_catalog_state",
        "skill_context",
    }
)

REVIEW_EVENT_TYPES = frozenset(
    {"user_message", "assistant_message", "tool_call_request", "tool_call_result", "system_trigger"}
)
_COMPACTION_EVENT_TYPES = frozenset(
    {
        "user_message",
        "assistant_message",
        "tool_call_request",
        "tool_call_result",
        "provider_reasoning_state",
        "turn_rewrite",
        "system_trigger",
    }
)


@dataclass
class AppliedHistory:
    """Different selections of the same stream, in adoption rather than receipt order."""

    position: int = 0
    pending: dict[str, Event] = field(default_factory=dict)
    model_ids: tuple[str, ...] = ()
    # Index applied rows, not raw receipts. A delayed delivery can be much
    # older than the last model commit while still belonging to its suffix.
    model_events: list[Event] = field(default_factory=list)
    model_positions: dict[str, int] = field(default_factory=dict)
    conflicting_sources: set[str] = field(default_factory=set)
    tool_sources: dict[tuple[str | None, str], list[Event]] = field(default_factory=dict)
    reasoning_sources: dict[str | None, list[Event]] = field(default_factory=dict)
    compaction: IdentityPrefix = field(default_factory=IdentityPrefix)
    boundary: Event | None = None
    review: list[Event] = field(default_factory=list)
    failed_runs: set[str] = field(default_factory=set)
    interrupted_runs: dict[str, str] = field(default_factory=dict)

    def extend(self, active: list[Event]) -> None:
        if self.position == len(active):
            return
        suffix = (active[i] for i in range(self.position, len(active)))
        model: list[str] = []
        compaction: list[str] = []
        for row in iter_application_events(suffix, self.pending):
            if row.type in _MODEL_RELEVANT_EVENT_TYPES:
                model.append(row.uuid)
                index = self.model_positions.setdefault(row.uuid, len(self.model_events))
                if index < len(self.model_events):
                    if self.model_events[index] != row:
                        self.conflicting_sources.add(row.uuid)
                elif row.type in {"tool_call_request", "provider_reasoning_state"}:
                    owner = row.meta.get("run_id")
                    run = owner if isinstance(owner, str) and owner else None
                    if row.type == "provider_reasoning_state":
                        self.reasoning_sources.setdefault(run, []).append(row)
                    elif isinstance(call := row.payload.get("tool_call_id"), str) and call:
                        self.tool_sources.setdefault((run, call), []).append(row)
                self.model_events.append(row)
            if row.type in _COMPACTION_EVENT_TYPES:
                compaction.append(row.uuid)
            if row.type in {"user_message", "system_trigger"}:
                self.boundary = row
            if row.type == "run_error" and isinstance(run_id := row.payload.get("run_id"), str):
                self.failed_runs.add(run_id)
            if (
                row.type == "run_terminal"
                and row.payload.get("status") == "interrupted"
                and isinstance(run_id := row.payload.get("run_id"), str)
                and run_id
            ):
                self.interrupted_runs[run_id] = str(row.payload.get("reason_code") or "interrupted")
            if row.type in REVIEW_EVENT_TYPES:
                self.review.append(row)
        self.model_ids += tuple(model)
        if compaction:
            self.compaction = IdentityPrefix(
                self.compaction.ids + tuple(compaction), previous=self.compaction
            )
        self.position = len(active)


@dataclass
class ActiveHistory:
    generation: object
    position: int = 0
    filtered: list[Event] | None = None
    inactive: set[str] = field(default_factory=set)
    groups: dict[frozenset[EventType], list[Event]] = field(default_factory=dict)
    subscribers: dict[EventType, list[list[Event]]] = field(default_factory=dict)
    input_sources: dict[str, Event] = field(default_factory=dict)
    ambiguous_inputs: set[str] = field(default_factory=set)
    applied: AppliedHistory = field(default_factory=AppliedHistory)
    latest_compaction: Event | None = None
    summary_source: SummarySource | None = None
    semantic_tail: _SemanticTail | None = None
    latest_tool_edit: Event | None = None
    tool_results: set[str] = field(default_factory=set)
    raw_by_id: dict[str, int] = field(default_factory=dict)
    raw_checkpoints: dict[tuple[str, str], Event] = field(default_factory=dict)
    raw_position: int = 0
    tool_pairs: ToolPairing = field(default_factory=ToolPairing)
    usage_positions: dict[tuple[str, str], int] = field(default_factory=dict)

    def _note_usage(self, event: Event, position: int) -> None:
        # Different observations can supply the last count, anchor, calibration,
        # cache namespace and cross-turn lineage. None supersedes the others.
        usage = event.meta.get("context_usage")
        if not isinstance(usage, dict):
            return
        model = usage.get("model")
        if isinstance(model, str):
            tokens = usage.get("prompt_tokens")
            if isinstance(tokens, int) and tokens > 0:
                self.usage_positions["tokens", model] = position
            if "input_anchor" in usage:
                self.usage_positions["anchor", model] = position
        key = usage.get("calibration_key")
        factor = usage.get("calibration_factor")
        if (
            isinstance(key, str)
            and len(key) == 64
            and usage.get("attachment_input_projection") == INPUT_PROJECTION_VERSION
            and isinstance(factor, (int, float))
            and (isinstance(factor, int) or math.isfinite(factor))
        ):
            self.usage_positions["calibration", key] = position
        diagnostics = usage.get("cache_diagnostics")
        if not isinstance(diagnostics, dict):
            return
        namespace = diagnostics.get("cache_namespace")
        if isinstance(namespace, str) and namespace:
            self.usage_positions["cache", namespace] = position
            lineage = diagnostics.get("cross_turn_lineage")
            if isinstance(lineage, dict) and lineage.get("version") == 1:
                self.usage_positions["lineage", ""] = position

    def latest_usage(self, events: list[Event], reset: str | None) -> list[Event]:
        self.active(events)
        cutoff = -1
        if reset is not None:
            found = self.first(events, reset)
            if found is None:
                return []
            cutoff = found[0]
        positions = sorted(set(self.usage_positions.values()), reverse=True)
        return [events[pos] for pos in positions if pos > cutoff]

    @classmethod
    def from_prefix(cls, generation: object, events: list[Event]) -> ActiveHistory:
        inactive: set[str] = set()
        for event in events:
            if event.type == "turn_rewrite":
                raw = event.payload.get("inactive_event_uuids", [])
                if isinstance(raw, list):
                    inactive.update(it for it in raw if isinstance(it, str))
        return cls(generation, inactive=inactive)

    def first(self, events: list[Event], uid: str) -> tuple[int, Event] | None:
        """Include inactive and internal rows. A duplicate cannot supersede its original."""
        if (position := self.raw_by_id.get(uid)) is not None:
            return position, events[position]
        for pos in range(self.raw_position, len(events)):
            row = events[pos]
            self.raw_by_id.setdefault(row.uuid, pos)
            if row.uuid == uid:
                self.raw_position = pos + 1
                return pos, row
        self.raw_position = len(events)
        return None

    def active(self, events: list[Event]) -> list[Event]:
        # Ordinary execution loads already exclude rollout. Reuse their source
        # sequence until a hidden or rewritten row requires a separate projection.
        for pos in range(self.position, len(events)):
            event = events[pos]
            if (
                event.type == "tool_execution_checkpoint"
                and isinstance(owner := event.meta.get("run_id"), str)
                and isinstance(call := event.payload.get("tool_call_id"), str)
            ):
                # An edit cannot undo an already launched operation.
                self.raw_checkpoints.setdefault((owner, call), event)
            visible = None
            if event.type != "turn_rewrite" and event.type not in ROLLOUT_EVENT_TYPES:
                if not self.inactive:
                    visible = event
                elif event.uuid not in self.inactive:
                    visible = active_application(event, self.inactive)
            if self.filtered is None and visible is not event:
                self.filtered = events[:pos]
            if visible is not None:
                if self.filtered is not None:
                    self.filtered.append(visible)
                for bucket in self.subscribers.get(visible.type, ()):
                    bucket.append(visible)
                if visible.type in {"assistant_message", "tool_call_request"}:
                    self._note_usage(visible, pos)
                if visible.type in USER_INPUT_EVENT_TYPES:
                    if visible.uuid in self.input_sources:
                        # Older journals can reuse an identity excluded by failure
                        # normalization. Do not project the newer body in isolation.
                        self.ambiguous_inputs.add(visible.uuid)
                    self.input_sources[visible.uuid] = visible
                if visible.type == "compaction":
                    self.latest_compaction = visible
                    self.summary_source = None
                elif visible.type == "tool_context_edit":
                    self.latest_tool_edit = visible
                elif visible.type == "tool_call_result":
                    self.tool_results.add(visible.uuid)
        self.position = len(events)
        return events if self.filtered is None else self.filtered

    def matching(self, events: list[Event], kinds: frozenset[EventType]) -> list[Event]:
        active = self.active(events)
        if (bucket := self.groups.get(kinds)) is None:
            bucket = self.groups[kinds] = [event for event in active if event.type in kinds]
            for kind in kinds:
                self.subscribers.setdefault(kind, []).append(bucket)
        return bucket.copy()

    def inputs(self, events: list[Event], ids: set[str]) -> list[Event]:
        self.active(events)
        return [self.input_sources[uid] for uid in ids if uid in self.input_sources]

    def application(self, events: list[Event]) -> AppliedHistory:
        try:
            self.applied.extend(self.active(events))
        except Exception:
            # A bad checkpoint may have consumed part of its batch. Invalidate
            # every selection together, leaving previously issued iterators intact.
            self.applied = AppliedHistory()
            raise
        return self.applied
