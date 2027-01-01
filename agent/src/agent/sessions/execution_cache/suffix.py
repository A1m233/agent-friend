"""Replay a verified journal suffix without copying old business events on every save."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from ..context_publication import committed_context_events
from ..events import ROLLOUT_EVENT_TYPES, Event
from ..query import CancelCheck, check_cancel
from ..rollout_encoding import RolloutDecoder
from ..session import Session
from . import digests
from .digests import SourceHasher
from .receipts import ReceiptSuffix


@dataclass(frozen=True)
class TerminalSuffix:
    size: int
    source_sha256: str
    commit_id: str

    def replay(
        self,
        session: Session,
        lines: Iterator[bytes],
        hasher: SourceHasher,
        cancel_check: CancelCheck,
    ) -> int:
        """Use the ordinary decoder and replay rules, rejecting a missing or ambiguous link."""
        from ..rollout import restore_rollout

        base = session.restored_rollout
        if base is None or base.commit is None or self.size <= 0:
            raise ValueError("incomplete snapshot journal suffix")
        decoder = RolloutDecoder.from_commit(base.commit)
        schema = base.commit.schema_version
        remaining = self.size
        rows = 0

        def decoded() -> Iterator[Event]:
            nonlocal remaining, rows
            for line in lines:
                check_cancel(cancel_check)
                rows += 1
                remaining -= len(line)
                if remaining < 0 or not line.endswith(b"\n") or rows > digests.MAX_SUFFIX_ROWS:
                    raise ValueError("invalid snapshot suffix boundary")
                hasher.update(line)
                event = decoder.decode(Event.from_jsonl(line.decode("utf-8")))
                # A published v3 edit can retain its verified prefix. A discarded
                # candidate may also have introduced a segment it never adopted.
                # Let the ordinary decoder verify those rows and require the
                # final commit to still belong to this exact base segment.
                if (
                    event.type == "session_meta"
                    or (event.type == "turn_rewrite" and schema < 3)
                    or (
                        event.type == "rollout_segment"
                        and (
                            schema < 3
                            or event.payload.get("schema_version") != schema
                            or event.payload.get("starts_after_corruption")
                        )
                    )
                ):
                    raise ValueError("new journal branch requires full replay")
                yield event
                if remaining == 0:
                    break

        def events() -> Iterator[Event]:
            for event in committed_context_events(decoded(), base=base.commit):
                if event.type not in ROLLOUT_EVENT_TYPES:
                    session.append(event)
                yield event

        restored = restore_rollout(
            session, initial_commit=base.commit, events=events(), cancel_check=cancel_check
        )
        if remaining or hasher.hexdigest() != self.source_sha256:
            raise ValueError("snapshot suffix source mismatch")
        if (
            not restored.exact_continuation_candidate
            or restored.commit is None
            or restored.commit.commit_id != self.commit_id
            or restored.commit.segment_id != base.commit.segment_id
            or restored.commit.schema_version != base.commit.schema_version
            or session.has_unresolved_tool_transactions()
        ):
            raise ValueError("snapshot suffix is not exactly restorable")
        session.restored_rollout = restored
        return rows


def replay_suffix(
    session: Session,
    lines: Iterator[bytes],
    hasher: SourceHasher,
    terminal: TerminalSuffix | None,
    receipt: ReceiptSuffix | None,
    cancel_check: CancelCheck,
) -> int:
    """Only the caller's private candidate changes until *all* checks succeed."""
    rows = terminal.replay(session, lines, hasher, cancel_check) if terminal else 0
    if receipt is not None:
        # Only this small, independently bounded receipt can be materialized.
        data = b"".join(lines)
        for event in receipt.decode(data):
            session.append(event)
            rows += 1
        hasher.update(data)
    elif next(lines, None) is not None:
        raise ValueError("extra data after snapshot suffix")
    return rows
