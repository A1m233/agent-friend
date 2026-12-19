"""Replay a verified journal suffix without copying old business events on every save."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from ..context_publication import committed_context_events
from ..events import ROLLOUT_EVENT_TYPES, Event
from ..query import CancelCheck, check_cancel
from ..rollout_encoding import RolloutDecoder
from ..session import Session


@dataclass(frozen=True)
class TerminalSuffix:
    size: int
    source_sha256: str
    commit_id: str

    def replay(self, session: Session, data: bytes, cancel_check: CancelCheck) -> None:
        """Use the ordinary decoder and replay rules, rejecting a missing or ambiguous link."""
        from ..rollout import restore_rollout

        base = session.restored_rollout
        if (
            base is None
            or base.commit is None
            or len(data) != self.size
            or not data.endswith(b"\n")
        ):
            raise ValueError("incomplete snapshot journal suffix")
        decoder = RolloutDecoder.from_commit(base.commit)

        def decoded() -> Iterator[Event]:
            for line in data.splitlines():
                check_cancel(cancel_check)
                event = decoder.decode(Event.from_jsonl(line.decode("utf-8")))
                if event.type in {"session_meta", "turn_rewrite", "rollout_segment"}:
                    raise ValueError("new journal branch requires full replay")
                yield event

        def events() -> Iterator[Event]:
            for event in committed_context_events(decoded(), base=base.commit):
                if event.type not in ROLLOUT_EVENT_TYPES:
                    session.append(event)
                yield event

        restored = restore_rollout(
            session, initial_commit=base.commit, events=events(), cancel_check=cancel_check
        )
        if (
            not restored.exact_continuation_candidate
            or restored.commit is None
            or restored.commit.commit_id != self.commit_id
            or restored.commit.schema_version != base.commit.schema_version
            or session.has_unresolved_tool_transactions()
        ):
            raise ValueError("snapshot suffix is not exactly restorable")
        session.restored_rollout = restored
