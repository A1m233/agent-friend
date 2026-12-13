"""Incremental presence check for complete, stable-ID tool transactions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from .events import Event


def stable_tool_key(event: Event) -> tuple[str | None, str] | None:
    identity = event.payload.get("event_tool_call_id")
    if not isinstance(identity, str) or not identity:
        return None
    owner = event.meta.get("run_id")
    return (owner if isinstance(owner, str) and owner else None, identity)


@dataclass
class ToolPairing:
    position: int = 0
    keys: set[tuple[str | None, str]] = field(default_factory=set)
    request_ids: set[str] = field(default_factory=set)
    pending: set[tuple[str | None, str]] = field(default_factory=set)
    legacy: bool = False
    unresolved: bool = False

    def check(self, active: list[Event], full_check: Callable[[list[Event]], bool]) -> bool:
        changed = False
        for pos in range(self.position, len(active)):
            event = active[pos]
            if event.type not in {"tool_call_request", "tool_call_result"}:
                continue
            changed = True
            if self.legacy:
                continue
            key = stable_tool_key(event)
            if (
                key is None
                or (
                    event.type == "tool_call_request"
                    and (key in self.keys or event.uuid in self.request_ids)
                )
                or (event.type == "tool_call_result" and key not in self.keys)
            ):
                # Legacy aliases and out-of-order exact IDs can affect *earlier*
                # matches. Reuse the full pairing rules for these journals.
                self.legacy = True
                self.keys.clear()
                self.request_ids.clear()
                self.pending.clear()
            elif event.type == "tool_call_request":
                self.keys.add(key)
                self.request_ids.add(event.uuid)
                self.pending.add(key)
            else:
                self.pending.discard(key)
        if changed:
            self.unresolved = full_check(active) if self.legacy else bool(self.pending)
        self.position = len(active)
        return self.unresolved
