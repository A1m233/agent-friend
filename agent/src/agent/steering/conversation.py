"""Receive inputs on the conversation owner, then adopt them at model-safe boundaries."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import TYPE_CHECKING, TypeVar
from uuid import NAMESPACE_URL, uuid5

from ..conversation_events import (
    AssistantSegmentStarted,
    ConversationEvent,
    ConversationEventContext,
    InputApplied,
    InputReceived,
)
from ..runtime.steering import RunInputBuffer, SamplingPreempted
from ..session_requests.errors import InputTargetChanged
from ..session_requests.user_input import InputReceipt, UserInput
from ..sessions.events import Event
from ..sessions.mutations import append_to_session, serialized_session
from ..sessions.steering import applied_input_event, received_user_input

if TYPE_CHECKING:
    from ..conversation import Conversation

_T = TypeVar("_T")


class ConversationInputs:
    def __init__(
        self, conv: Conversation, buffer: RunInputBuffer, stop: Callable[[], None] | None
    ) -> None:
        self.conv = conv
        self.buffer = buffer
        self.stop = stop
        self.generation = 0
        self.sample_revision: int | None = None
        self.dispatch_revision: int | None = None
        self.preempted = False
        self.reply_to: str | None = None
        self.segment_id: str | None = None
        self._announced: set[str] = set()
        self._events: deque[ConversationEvent] = deque()

    def _append(self, event: Event) -> Event:
        if self.buffer.session_id != self.conv.session.session_id:
            raise ValueError("input buffer belongs to a different session")
        append_to_session(self.conv._store, self.conv.session, event)
        return event

    def _publish(self, event: ConversationEvent) -> None:
        callback = self.conv._control_event_callback
        if callback is None:
            self._events.append(event)
        else:
            callback(event)

    def drain_events(self) -> Iterator[ConversationEvent]:
        while self._events:
            yield self._events.popleft()

    def persist(self, message: UserInput) -> InputReceipt:
        session = self.conv.session
        if (
            message.expected_session_created_at is not None
            and session.created_at != message.expected_session_created_at
        ):
            # Reject a stale steer before interpreting its references in a replacement session.
            raise InputTargetChanged()
        refs = (
            self.conv._validate_references_for_session(
                list(message.references), events=session.active_events
            )
            if message.references
            else []
        )
        event = received_user_input(replace(message, references=tuple(refs)), self.buffer.run_id)
        event = replace(
            event,
            meta={
                **event.meta,
                "input_starts_run": self.reply_to is None
                and not self._announced
                and not self.buffer.pending_inputs(),
            },
        )
        if self.conv._append_received_input is not None:
            stored = self.conv._append_received_input(session.session_id, event)
            return InputReceipt(
                session.session_id,
                stored.meta["run_id"],
                stored.uuid,
                stored.meta["previous_event_id"],
                stored.meta.get("input_session_created_at"),
            )
        with serialized_session(session.session_id):
            previous = session.events[-1].uuid if session.events else None
            self._append(replace(event, meta={**event.meta, "previous_event_id": previous}))
        return InputReceipt(session.session_id, self.buffer.run_id, event.uuid, previous)

    def check(self) -> None:
        if self.stop is not None:
            self.stop()
        if self.sample_revision is not None:
            self.buffer.check_sampling(self.sample_revision)
            return
        self.pump()
        if self.stop is not None:
            self.stop()

    def pump(self) -> None:
        self.buffer.receive(self.persist)
        for message in self.buffer.pending_inputs():
            if message.message_id in self._announced:
                continue
            event = next(
                e for e in reversed(self.conv.session.events) if e.uuid == message.message_id
            )
            self._announced.add(message.message_id)
            self._publish(
                InputReceived(
                    event.uuid,
                    self.buffer.run_id,
                    event.meta.get("previous_event_id"),
                    message.text,
                    message.attachments,
                    tuple(event.payload.get("references", ())),
                    {"kind": message.source["kind"]}
                    if isinstance(message.source.get("kind"), str)
                    else {},
                    session_created_at=event.meta.get("input_session_created_at"),
                )
            )

    def apply(self, *, first_only: bool = False) -> tuple[UserInput, ...]:
        self.pump()
        with self.buffer.applying(first_only=first_only) as batch:
            # A stop during receipt I/O leaves a durable, unapplied input. In
            # particular, don't report a missing first message in this case.
            if self.stop is not None:
                self.stop()
            if batch:
                self._record_application(batch, from_buffer=True)
            return batch

    def resume(self, batch: tuple[UserInput, ...]) -> None:
        """Only the explicitly selected stopped execution can supply these prior receipts."""
        if self.stop is not None:
            self.stop()
        self._record_application(batch, from_buffer=False)

    def _record_application(self, batch: tuple[UserInput, ...], *, from_buffer: bool) -> None:
        message_ids = tuple(m.message_id for m in batch)
        self.generation += 1
        checkpoint = applied_input_event(self.buffer.run_id, self.generation, message_ids)
        deliveries = self.conv.session.delivery_events_before(message_ids[-1])
        if deliveries:
            checkpoint = replace(
                checkpoint, payload={**checkpoint.payload, "delivery_event_ids": deliveries}
            )
        self.conv._commit_input_checkpoint(checkpoint)
        if from_buffer:
            self.buffer.mark_applied(message_ids)
        self._publish(InputApplied(self.buffer.run_id, message_ids))
        self.reply_to = message_ids[-1]
        self.segment_id = str(
            uuid5(NAMESPACE_URL, f"agent-friend/segment/{self.buffer.run_id}/{self.reply_to}")
        )
        latest = batch[-1]
        self.conv._prompt_surface_override = latest.surface
        self.conv._interaction_destination_id_override = latest.interaction_destination_id
        self._publish(
            AssistantSegmentStarted(
                self.segment_id,
                self.buffer.run_id,
                self.reply_to,
                latest.surface,
                latest.interaction_destination_id,
            )
        )

    def stamp(self, event: ConversationEvent) -> ConversationEvent:
        if self.segment_id and isinstance(event, ConversationEventContext):
            return replace(
                event, assistant_segment_id=self.segment_id, reply_to_user_message_id=self.reply_to
            )
        return event

    def sample(self, events: Iterator[_T]) -> Iterator[_T]:
        self.preempted = False
        try:
            self.sample_revision = self.buffer.sampling_revision()
            self.dispatch_revision = self.sample_revision
            yield from events
        except SamplingPreempted:
            self.preempted = True
        finally:
            self.sample_revision = None
            close = getattr(events, "close", None)
            if callable(close):
                close()

    def dispatch(self, submit: Callable[[], _T]) -> _T | None:
        if self.dispatch_revision is None:
            raise RuntimeError("tool dispatch without an owning sampling revision")
        try:
            return self.buffer.dispatch_if_current(self.dispatch_revision, submit)
        except SamplingPreempted:
            if self.stop is not None:
                self.stop()
            return None

    def stream(self, events: Iterator[ConversationEvent]) -> Iterator[ConversationEvent]:
        try:
            for event in events:
                yield from self.drain_events()
                yield self.stamp(event)
            yield from self.drain_events()
        finally:
            close = getattr(events, "close", None)
            if callable(close):
                close()
