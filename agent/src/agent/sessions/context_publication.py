"""Expose context edits only at the commit that names and verifies them."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING

from .events import Event
from .rollout_integrity import commit_binding, valid_context_binding

if TYPE_CHECKING:
    from .rollout import RolloutCommitState


def committed_context_events(
    events: Iterable[Event],
    *,
    base: RolloutCommitState | None = None,
    parent_id: str | None = None,
) -> Iterator[Event]:
    """Read a decoded journal without publishing a torn candidate.

    The recorder writes the context rows immediately before their commit. The
    disk encoder may insert value records between them. A later append after a
    crash cannot publish an older, abandoned group, even with the same parent.
    Legacy checkpoints have no binding and retain their original semantics.
    """
    pending: list[Event] = []
    values: list[Event] = []
    parent = base.commit_id if base else parent_id
    bound = base is not None and base.schema_version >= 2
    for event in events:
        if event.type == "rollout_segment" and event.payload.get("schema_version") != 1:
            bound = True
        if event.type in {"compaction", "tool_context_edit"} and (
            bound or "rollout_commit_id" in event.meta or "rollout_parent_commit_id" in event.meta
        ):
            if pending and (
                values
                or event.meta.get("rollout_commit_id") != pending[0].meta.get("rollout_commit_id")
            ):
                pending.clear()
                yield from values
                values.clear()
            pending.append(event)
            continue
        if pending:
            if event.type == "rollout_value":
                values.append(event)
                continue
            manifest = event.payload.get("epoch_manifest")
            if (
                valid_context_binding(event, pending)
                and event.payload.get("base_commit_id") == parent
                and isinstance(manifest, dict)
                and isinstance(manifest.get("fingerprint"), str)
                and event.payload.get("commit_sha256") == commit_binding(event.payload)
            ):
                yield from pending
            pending.clear()
            yield from values
            values.clear()
        if event.type == "rollout_commit":
            parent = event.payload.get("commit_id")
        yield event
    # Storage records remain visible to the journal decoder even on a torn tail.
    yield from values
