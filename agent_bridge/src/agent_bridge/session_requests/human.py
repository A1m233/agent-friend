"""Durable receipt projection and host notifications for human conversation runs."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace

from agent.conversation_events import ConversationEvent
from agent.message_references import parse_quoted_text_references
from agent.runtime import RunHandle, RunOutcome
from agent.runtime.steering import InputNotConfirmed
from agent.session_requests.user_input import InputReceipt, UserInput
from agent.sessions import SessionCorruptError, SessionNotFoundError, SessionPersistError
from agent.sessions.events import Event

logger = logging.getLogger(__name__)
type OutputListener = Callable[[str, str, ConversationEvent], None]
type TerminalListener = Callable[[str, str, RunOutcome, str], None]


def read_input_fact[T](lookup: Callable[[], T]) -> T | None:
    """Retry short, version-checked reads when a live writer advances the index."""
    for attempt in range(3):
        try:
            return lookup()
        except SessionNotFoundError:
            return None
        except ValueError as error:
            if str(error) != "history_changed":
                raise
            if attempt == 2:
                raise InputNotConfirmed("input_receipt_temporarily_unavailable") from error
        except (SessionPersistError, SessionCorruptError, OSError) as error:
            # The index owner already bounded its busy retry; a failed fsync is uncertain.
            raise InputNotConfirmed("input_receipt_temporarily_unavailable") from error
    raise AssertionError("unreachable")


def receipt_for(session_id: str, event: Event) -> InputReceipt:
    if event.type != "user_input_received":
        raise ValueError("user_input_id_conflict")
    return InputReceipt(
        session_id,
        event.meta["run_id"],
        event.uuid,
        event.meta["previous_event_id"],
        event.meta.get("input_session_created_at"),
    )


def verified_receipt(session_id: str, event: Event, message: UserInput) -> InputReceipt:
    receipt = receipt_for(session_id, event)
    if message.references:
        # Local source roles were derived on admission. A later edit can invalidate
        # the old anchor without changing what this message originally referenced.
        known = {
            ref.reference_id: ref.source_role
            for ref in parse_quoted_text_references(event.payload.get("references"))
        }
        message = replace(
            message,
            references=tuple(
                ref.with_source_role(known[ref.reference_id])
                if ref.source.kind == "session_message" and ref.reference_id in known
                else ref
                for ref in message.references
            ),
        )
    if event.meta["request_fingerprint"] != message.fingerprint:
        raise ValueError("user_input_id_conflict")
    return receipt


class HumanRunNotifications:
    def __init__(self) -> None:
        self.outputs: list[OutputListener] = []
        self.terminals: list[TerminalListener] = []

    def publish(self, session_id: str, run_id: str, event: ConversationEvent) -> None:
        for listener in self.outputs:
            listener(session_id, run_id, event)

    def observe(
        self, session_id: str, run_id: str, events: Iterator[ConversationEvent]
    ) -> Iterator[ConversationEvent]:
        try:
            for event in events:
                self.publish(session_id, run_id, event)
                yield event
        finally:
            close = getattr(events, "close", None)
            if callable(close):
                close()

    def follow(self, handle: RunHandle, *, consume: bool) -> None:
        def drain() -> None:
            if consume:
                for _ in handle.events():
                    pass  # Short HTTP receipts have no streaming consumer.
            terminal = handle.wait()  # A continuation already has its own SSE consumer.
            assert terminal is not None
            for listener in self.terminals:
                try:
                    listener(
                        handle.request.session_id,
                        handle.request.run_id,
                        terminal.outcome,
                        terminal.reason_code,
                    )
                except Exception:
                    logger.exception(
                        "human run terminal listener failed for %s", handle.request.run_id
                    )

        threading.Thread(
            target=drain, name=f"human-run-{handle.request.run_id}", daemon=True
        ).start()
