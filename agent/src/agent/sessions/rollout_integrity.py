"""Bindings added by rollout v2, independent of the physical journal encoding."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .events import Event
from .rollout_changes import Changes
from .rollout_encoding import IdentityPrefix, fingerprint

if TYPE_CHECKING:
    from .rollout import RolloutCommitState
    from .session import Session

ROLLOUT_SCHEMA_VERSION = 3


def session_identity(session: Session) -> str:
    return fingerprint([session.session_id, session.events[0].to_json_object()["ts"]])


def context_digest(events: list[Event]) -> str:
    return fingerprint([event.to_json_object() for event in events])


def valid_context_binding(commit: Event, context: list[Event]) -> bool:
    """An uncommitted context row may be intact and still not be in effect."""
    data = commit.payload
    return (
        commit.type == "rollout_commit"
        and data.get("schema_version") in (2, ROLLOUT_SCHEMA_VERSION)
        and data.get("commit_id") == commit.uuid
        and data.get("context_event_uuids") == [event.uuid for event in context]
        and all(
            event.type in {"compaction", "tool_context_edit"}
            and event.meta.get("rollout_commit_id") == commit.uuid
            and "rollout_parent_commit_id" in event.meta
            and event.meta["rollout_parent_commit_id"] == data.get("base_commit_id")
            for event in context
        )
        and data.get("context_events_sha256") == context_digest(context)
    )


def item_binding(event: Event) -> str:
    # Message bytes already have a separate, verified v1 hash.
    metadata = event.payload.copy()
    metadata.pop("message", None)
    return fingerprint([event.uuid, metadata])


def commit_binding(payload: dict[str, Any]) -> str:
    # Bind the *logical* commit. Re-encoding, such as storage maintenance,
    # must not break it. Both excluded values have independently checked hashes.
    fields = payload.copy()
    fields.pop("commit_sha256", None)
    fields.pop("active_event_uuids", None)
    fields["epoch_manifest"] = payload["epoch_manifest"]["fingerprint"]
    return fingerprint(fields)


@dataclass
class CommitBindings:
    """Track only pending item proofs and the last committed segment during replay."""

    session_key: str
    segments: dict[str, tuple[str, int]] = field(default_factory=dict)
    items: dict[str, tuple[str, int, str, tuple[str, ...]]] = field(default_factory=dict)
    contexts: dict[str, list[Event]] = field(default_factory=dict)
    seen_commits: set[str] = field(default_factory=set)
    active: IdentityPrefix | None = None
    active_sources: set[str] = field(default_factory=set)
    schema_version: int = 1
    first_reason: str | None = None
    prepared: Event | None = None
    staged_refs: set[str] = field(default_factory=set)

    def committed(self, state: RolloutCommitState) -> None:
        self.seen_commits.add(state.commit_id)
        self.segments.clear()
        self.items.clear()
        self.contexts.clear()
        self.schema_version = state.schema_version
        self.prepared = None
        self.staged_refs.clear()
        if state.schema_version >= 2:
            self.segments[state.segment_id] = (state.rollout_id, state.schema_version)

    def valid_checkpoint_row(self, event: Event) -> bool:
        """A known parent ID alone cannot seed an append or a splice."""
        if event.payload.get("schema_version") != ROLLOUT_SCHEMA_VERSION:
            return False
        if event.type == "rollout_segment":
            return (
                not self.segments
                and event.meta.get("independent_window") is True
                and not event.payload.get("starts_after_corruption")
            )
        if not self.segments:
            return False
        if event.type == "rollout_commit" and event.meta.get("independent_window") is not True:
            return False
        if event.type in {"rollout_request_prepared", "rollout_commit"}:
            return event.payload.get("relation") == "rewrite"
        return True

    def segment(
        self,
        event: Event,
        previous: RolloutCommitState | None,
        *,
        checkpoint_parent: tuple[str, str, int] | None = None,
    ) -> bool:
        payload = event.payload
        rollout_id = payload.get("rollout_id")
        parent_id = previous.commit_id if previous else None
        parent_rollout = previous.rollout_id if previous else None
        if checkpoint_parent is not None:
            parent_id, parent_rollout, _ = checkpoint_parent
        if (
            not isinstance(rollout_id, str)
            or not rollout_id
            or payload.get("segment_id") != event.uuid
            or event.uuid in self.segments
            or payload.get("session_identity") != self.session_key
            or payload.get("parent_commit_id") != parent_id
            or (parent_rollout is not None and rollout_id != parent_rollout)
        ):
            return False
        self.segments[event.uuid] = (rollout_id, payload["schema_version"])
        self.schema_version = payload["schema_version"]
        if previous is None:
            self.first_reason = payload.get("reason")
        return True

    def in_segment(self, payload: dict[str, Any]) -> bool:
        segment = payload.get("segment_id")
        return (
            isinstance(segment, str)
            and self.schema_version == payload.get("schema_version")
            and self.segments.get(segment) == (payload.get("rollout_id"), self.schema_version)
        )

    def remember_item(self, event: Event) -> bool:
        payload = event.payload
        ordinal = payload.get("ordinal")
        sources = payload.get("source_event_uuids")
        if (
            not self.in_segment(payload)
            or type(ordinal) is not int
            or ordinal < 0
            or not isinstance(sources, list)
            or any(not isinstance(source, str) or not source for source in sources)
            or len(sources) != len(set(sources))
            or payload.get("source_kind") not in ("model", "host", "business")
            or bool(sources) != (payload["source_kind"] == "business")
        ):
            return False
        self.items[event.uuid] = (
            payload["segment_id"],
            ordinal,
            item_binding(event),
            tuple(sources),
        )
        return True

    def remember_prepared(self, event: Event, size: int) -> bool:
        fields = event.payload.copy()
        digest = fields.pop("prepared_sha256", None)
        changes = Changes.read(fields, size)
        if (
            not event.uuid
            or fields.get("session_identity") != self.session_key
            or changes is None
            or digest != fingerprint([event.uuid, fields])
        ):
            return False
        bindings = []
        for ordinal, ref in zip(changes.ordinals(), fields["item_event_uuids"], strict=True):
            stored = self.items.get(ref)
            if (
                stored is None
                or stored[:2] != (fields["segment_id"], ordinal)
                or ref in self.staged_refs
            ):
                return False
            bindings.append(stored[2])
        if fields.get("item_bindings_sha256") != fingerprint(bindings):
            return False
        self.prepared = event
        self.staged_refs.update(fields["item_event_uuids"])
        return True

    def _matches_prepared(self, payload: dict[str, Any]) -> bool:
        prepared_id = payload.get("prepared_id")
        if prepared_id is None:
            return payload.get("prepared_sha256") is None and self.staged_refs.isdisjoint(
                payload["item_event_uuids"]
            )
        if self.prepared is None or self.prepared.uuid != prepared_id:
            return False
        candidate = self.prepared.payload
        return all(
            candidate.get(key) == payload.get(key)
            for key in (
                "segment_id",
                "base_commit_id",
                "relation",
                "edits",
                "item_event_uuids",
                "item_count",
                "transcript_sha256",
                "item_bindings_sha256",
                "prepared_sha256",
            )
        )

    def valid_commit(self, event: Event, changes: Changes, active: list[str]) -> bool:
        payload = event.payload
        manifest = payload.get("epoch_manifest")
        recovery_source = payload.get("recovery_source_commit_id")
        reset = payload.get("usage_reset_through_event_uuid")
        if (
            not self.in_segment(payload)
            or not event.uuid
            or payload.get("commit_id") != event.uuid
            or event.uuid in self.seen_commits
            or payload.get("session_identity") != self.session_key
            or not isinstance(manifest, dict)
            or manifest.get("version") != self.schema_version
            or manifest.get("transcript_schema_version") != self.schema_version
            or (self.schema_version >= 3 and not self._matches_prepared(payload))
            or manifest.get("history_generation") != payload.get("history_generation")
            or not isinstance(manifest.get("fingerprint"), str)
            or not isinstance(payload.get("model_context"), dict)
            or (reset is not None and (not isinstance(reset, str) or not reset))
            or not valid_context_binding(event, self.contexts.get(event.uuid, []))
            or (
                recovery_source is not None
                and (
                    payload.get("boundary") != "manual_checkpoint"
                    or not isinstance(recovery_source, str)
                    or recovery_source not in self.seen_commits
                )
            )
            or payload.get("commit_sha256") != commit_binding(payload)
        ):
            return False
        self.active = IdentityPrefix(active, previous=self.active)
        if self.active.keep == 0:
            self.active_sources.clear()
        self.active_sources.update(active[self.active.keep :])
        bindings = []
        for ordinal, ref in zip(changes.ordinals(), payload["item_event_uuids"], strict=True):
            stored = self.items.get(ref)
            if (
                stored is None
                or stored[:2] != (payload["segment_id"], ordinal)
                or any(source not in self.active_sources for source in stored[3])
            ):
                return False
            bindings.append(stored[2])
        return payload.get("active_event_sha256") == self.active.digest and payload.get(
            "item_bindings_sha256"
        ) == fingerprint(bindings)
