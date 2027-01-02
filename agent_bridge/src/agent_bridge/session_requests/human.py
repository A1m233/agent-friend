"""Durable receipt projection and host notifications for human conversation runs."""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace

from agent.attachments.models import AttachmentRef
from agent.conversation_events import ConversationEvent
from agent.message_references import parse_quoted_text_references
from agent.runtime import RunHandle, RunOutcome
from agent.runtime.steering import InputNotConfirmed, InputTicket
from agent.session_requests.errors import InputTargetChanged
from agent.session_requests.user_input import InputReceipt, UserInput
from agent.sessions import SessionCorruptError, SessionNotFoundError, SessionPersistError
from agent.sessions.errors import SessionPublicationBusyError
from agent.sessions.events import Event
from agent.sessions.mutations import serialized_session

from ..session_turns import SessionTurnCoordinator

logger = logging.getLogger(__name__)
type OutputListener = Callable[[str, str, ConversationEvent], None]
type TerminalListener = Callable[[str, str, RunOutcome, str], None]
_RECEIPT_WAIT_SECONDS = 10.0


class HumanInputAdmissions:
    """Coordinate retries until the writer returns, independently of the HTTP waiter."""

    def __init__(self) -> None:
        self._sessions = SessionTurnCoordinator()
        self._condition = threading.Condition()
        self._submitting: Counter[tuple[str, str]] = Counter()
        self._pending: dict[tuple[str, str], tuple[str, UserInput, InputTicket]] = {}
        self._sources: set[tuple[str, str]] = set()
        self._update_owner: str | None = None
        self._update_interrupted = False
        self._last_input: float | None = None

    def record_new_input(self) -> None:
        with self._condition:
            self._last_input = time.monotonic()

    def update_blocker(self, *, recent_seconds: float = 0) -> str | None:
        with self._condition:
            if self._update_interrupted or self._submitting or self._pending or self._sources:
                return "input_pending"
            last = self._last_input
            if last is not None and time.monotonic() - last < recent_seconds:
                return "recent_interaction"
            return None

    def reserve_update(self, attempt_id: str) -> bool:
        with self._condition:
            if self._update_owner is not None or self.update_blocker() is not None:
                return False
            self._update_owner = attempt_id
            return True

    def release_update(self, attempt_id: str) -> None:
        with self._condition:
            if self._update_owner == attempt_id:
                self._update_owner = None
                self._update_interrupted = False
                self._condition.notify_all()

    @contextmanager
    def submitting(self, key: tuple[str, str]) -> Iterator[None]:
        """Cover validation before a desktop submission has a ticket."""
        with self._condition:
            if self._update_owner is not None:
                self._update_interrupted = True
                raise InputNotConfirmed("input_receipt_temporarily_unavailable")
            self._submitting[key] += 1
        try:
            yield
        finally:
            with self._condition:
                self._submitting[key] -= 1
                if not self._submitting[key]:
                    del self._submitting[key]
                    self._condition.notify_all()

    @contextmanager
    def hold(self, sid: str, message: UserInput) -> Iterator[tuple[UserInput, InputTicket] | None]:
        key = (sid, message.message_id)
        with self.submitting(key), self._sessions.hold(sid):
            with self._condition:
                pending = self._pending.get(key)
            if pending is None:
                # A coalesced input can be replayed via any component while the
                # original writer is validating references or publishing its ticket.
                sources = {(sid, k) for k in message.source.get("platform_message_keys", ())}
                if not sources:
                    yield None
                    return
                with self._condition:
                    if not self._sources.isdisjoint(sources):
                        raise InputNotConfirmed("input_receipt_temporarily_unavailable")
                    self._sources.update(sources)
                try:
                    yield None
                finally:
                    with self._condition:
                        if key not in self._pending:
                            self._sources.difference_update(sources)
                            self._condition.notify_all()
                return
            fingerprint, normalized, ticket = pending
            if normalized.expected_session_created_at != message.expected_session_created_at:
                raise InputTargetChanged()
            if fingerprint != message.fingerprint:
                raise ValueError("user_input_id_conflict")
        # A matching retry can wait on the same ticket without serializing
        # unrelated messages or consuming the original attachment drafts again.
        yield normalized, ticket

    def track(self, sid: str, fingerprint: str, message: UserInput, ticket: InputTicket) -> None:
        key = (sid, message.message_id)
        with self._condition:
            self._pending[key] = (fingerprint, message, ticket)

        def retire() -> None:
            with self._condition:
                del self._pending[key]
                for source in message.source.get("platform_message_keys", ()):
                    self._sources.discard((sid, source))
                self._condition.notify_all()

        ticket.release_after_publication(retire)

    def wait_for_write(
        self, sid: str, message_id: str | None, *, source_key: str | None = None
    ) -> None:
        key = (sid, message_id)

        def finished() -> bool:
            if source_key is not None and (sid, source_key) in self._sources:
                return False
            return message_id is None or (key not in self._submitting and key not in self._pending)

        with self._condition:
            if not self._condition.wait_for(finished, timeout=_RECEIPT_WAIT_SECONDS):
                raise InputNotConfirmed("input_receipt_temporarily_unavailable")


def read_input_fact[T](
    lookup: Callable[[], T],
    wait_for_stop: Callable[[], bool],
    *,
    session_id: str | None = None,
    retry_publication: bool = False,
) -> T | None:
    """Retry short, version-checked reads when a live writer advances the index."""
    for attempt in range(3):
        try:
            # A duplicate delivery can race several consecutive local appends.
            # Only the last read competes for the same short mutation guard.
            # Never wait for the owner to stop or submit input under this lock.
            with (
                serialized_session(session_id)
                if attempt == 2 and session_id is not None
                else nullcontext()
            ):
                return lookup()
        except SessionNotFoundError:
            return None
        except PermissionError as error:
            # On Windows even a read of the immutable first line can race
            # the old owner's exclusive append. Never bypass a persistent ACL.
            if attempt != 0 or not wait_for_stop():
                raise InputNotConfirmed("input_receipt_temporarily_unavailable") from error
        except ValueError as error:
            if str(error) != "history_changed":
                raise
            if attempt == 2:
                raise InputNotConfirmed("input_receipt_temporarily_unavailable") from error
            if attempt == 0:
                wait_for_stop()
        except SessionPublicationBusyError as error:
            # IM deduplication can land just behind a local run-start append.
            # Grant a single new snapshot, without escalating to the mutation
            # guard when that same writer remains blocked.
            if not retry_publication or attempt != 0:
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
    if not message.attachments and "attachment_request_hash" in message.source:
        # Drafts may have expired. The fingerprint below still checks the original
        # ordered draft IDs and kinds as well as the persisted attachment metadata.
        message = replace(
            message,
            attachments=tuple(
                AttachmentRef.from_dict(item) for item in event.payload.get("attachments", ())
            ),
        )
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
        for listener in tuple(self.outputs):
            try:
                listener(session_id, run_id, event)
            except Exception:
                logger.exception("human run output listener failed for %s", run_id)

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
        if not consume and not self.terminals:
            return

        def drain() -> None:
            if consume:
                for _ in handle.events():
                    pass  # Short HTTP receipts have no streaming consumer.
            terminal = handle.wait()  # A continuation already has its own SSE consumer.
            assert terminal is not None
            for listener in tuple(self.terminals):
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

        try:
            threading.Thread(
                target=drain, name=f"human-run-{handle.request.run_id}", daemon=True
            ).start()
        except RuntimeError:
            # The owner has already been admitted. Failure to attach a listener
            # cannot revoke its input or authorize a second submission.
            if consume:
                handle.abandon_consumer()
            logger.exception("human run listener unavailable for %s", handle.request.run_id)
