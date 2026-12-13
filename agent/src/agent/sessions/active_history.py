"""Incremental derived views of the committed event prefix of a resident session."""

from __future__ import annotations

from dataclasses import dataclass, field

from .events import ROLLOUT_EVENT_TYPES, USER_INPUT_EVENT_TYPES, Event, EventType
from .steering import active_application, iter_application_events
from .tool_pairing import ToolPairing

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


@dataclass
class ActiveHistory:
    generation: object
    position: int = 0
    filtered: list[Event] | None = None
    inactive: set[str] = field(default_factory=set)
    groups: dict[frozenset[EventType], list[Event]] = field(default_factory=dict)
    subscribers: dict[EventType, list[list[Event]]] = field(default_factory=dict)
    input_sources: dict[str, Event] | None = None
    applied_position: int = 0
    pending: dict[str, Event] = field(default_factory=dict)
    model_ids: tuple[str, ...] = ()
    tool_pairs: ToolPairing = field(default_factory=ToolPairing)

    @classmethod
    def from_prefix(cls, generation: object, events: list[Event]) -> ActiveHistory:
        inactive: set[str] = set()
        for event in events:
            if event.type == "turn_rewrite":
                raw = event.payload.get("inactive_event_uuids", [])
                if isinstance(raw, list):
                    inactive.update(it for it in raw if isinstance(it, str))
        return cls(generation, inactive=inactive)

    def active(self, events: list[Event]) -> list[Event]:
        # Ordinary execution loads already exclude rollout. Reuse their source
        # sequence until a hidden or rewritten row requires a separate projection.
        for pos in range(self.position, len(events)):
            event = events[pos]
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
                if self.input_sources is not None and visible.type in USER_INPUT_EVENT_TYPES:
                    self.input_sources[visible.uuid] = visible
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
        active = self.active(events)
        if self.input_sources is None:
            self.input_sources = {
                row.uuid: row for row in active if row.type in USER_INPUT_EVENT_TYPES
            }
        return [self.input_sources[uid] for uid in ids if uid in self.input_sources]

    def identities(self, events: list[Event]) -> tuple[str, ...]:
        active = self.active(events)
        if self.applied_position < len(active):
            suffix = (active[i] for i in range(self.applied_position, len(active)))
            try:
                added = tuple(
                    row.uuid
                    for row in iter_application_events(suffix, self.pending)
                    if row.type in _MODEL_RELEVANT_EVENT_TYPES
                )
            except Exception:
                # A bad checkpoint can consume part of the pending batch before raising.
                self.pending.clear()
                self.applied_position = 0
                self.model_ids = ()
                raise
            self.model_ids += added
            self.applied_position = len(active)
        return self.model_ids
