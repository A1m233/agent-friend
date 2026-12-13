"""Bounded host workers and presentation receipts; never schedules an Agent run."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from agent.approvals import ApprovalBroker
from agent.notifications import (
    NotificationConflict,
    NotificationFact,
    NotificationRecord,
    NotificationStore,
    fallback_text,
)
from agent.personas import BUILTIN_DEFAULT_PERSONA_ID
from agent.runtime.models import RunOutcome, RunSnapshot
from agent.sessions import Session, SessionPersistError
from agent.sessions.errors import SessionHistoryChanged, SessionNotFoundError
from agent.sessions.metadata import SessionMetadataStore
from agent.sessions.reading import SessionRead, SessionState, session_reader
from agent.sessions.reading.turns import RecoveredEvents, completed_reply, turn_inputs
from agent.sessions.store import SessionStore
from agent.todos import ReminderOccurrence, TodoStore

from agent import Event
from memory import HostEpisode, HostEpisodeConflict, Memory
from runtime_config import DesktopSettingsReader

from ..presence import PresenceRegistry
from .debug import DEBUG_EVENT_PREFIX
from .generation import NotificationGenerator
from .workspace import WORKSPACE_EVENT_PREFIX, WORKSPACE_NOTICE

logger = logging.getLogger(__name__)

_PROJECTION_BATCH = 32
_EXTERNAL_CHECK_SECONDS = 30.0


def _run_context(
    history: SessionRead | RecoveredEvents, run_id: str, *, include_reply: bool
) -> tuple[str, str]:
    inputs = turn_inputs(history, run_id)
    original = str(inputs.initial.payload.get("content", "")) if inputs.initial else ""
    # Read newest corrections first, then restore application order. Bound both
    # the intermediate excerpts and the number of nonempty messages retrieved.
    parts: list[str] = []
    size = 0
    for message in inputs.supplements:
        text = str(message.payload.get("content", ""))
        if text:
            parts.append(text[-301:])
            size += len(text) + 1
            if size > 300:
                break
    task = "\n".join(filter(None, (original, *reversed(parts))))
    if len(task) > 300:
        head = min(len(original), 100)
        task = task[:head] + "…\n" + task[-(298 - head) :]
    return task, completed_reply(history, run_id) if include_reply else ""


class NotificationService:
    def __init__(
        self,
        *,
        store: NotificationStore,
        sessions: SessionStore,
        presence: PresenceRegistry,
        reader: DesktopSettingsReader,
        generator: NotificationGenerator,
        publisher: Callable[[dict[str, Any], bool], None],
        memory: Memory | None = None,
        todos: TodoStore | None = None,
        approvals: ApprovalBroker | None = None,
        session_metadata_store: SessionMetadataStore | None = None,
        workspace_episodes: Callable[[], dict[str, str]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.store, self.sessions, self.presence = store, sessions, presence
        self.reader, self.generator, self.publisher = reader, generator, publisher
        self.memory, self.todos, self.approvals, self.clock = memory, todos, approvals, clock
        self.session_metadata_store = session_metadata_store
        self._stopping = threading.Event()
        self._wake = threading.Condition()
        self._change_number = 0
        self._memory_retry_at: float | None = None
        self._locked_pending = False
        self._threads: list[threading.Thread] = []
        self._projection_lock = threading.Lock()
        self._workspace_episodes = workspace_episodes
        self._workspace_lock = threading.Lock()
        self._workspace_dirty = threading.Event()
        self._workspace_dirty.set()
        self._workspace_active: dict[str, str] | None = None
        self._workspace_next_check = 0.0

    def _changed(self) -> None:
        with self._wake:
            self._change_number += 1
            self._wake.notify_all()

    def on_workspace_failure(self, session_id: str, episode_id: str) -> None:
        # The command thread only signals. The protected journal, read off-thread,
        # is authoritative even when the process stopped before this callback.
        self._workspace_dirty.set()
        self._changed()

    def _sync_workspace(self, *, force: bool = False) -> bool:
        if self._workspace_episodes is None:
            return True
        if not self._workspace_lock.acquire(blocking=force):
            return False
        try:
            if (
                not force
                and not self._workspace_dirty.is_set()
                and time.monotonic() < self._workspace_next_check
            ):
                return True
            self._workspace_dirty.clear()
            self._workspace_next_check = time.monotonic() + 15
            active = self._workspace_episodes()
            if not active:
                # A different Bridge may be writing to the same profile.
                self._workspace_next_check = time.monotonic() + 60
            if active == self._workspace_active:
                return True
            items = {
                item.fact.event_key.removeprefix(WORKSPACE_EVENT_PREFIX): item
                for item in self.store.for_event_prefix(WORKSPACE_EVENT_PREFIX)
            }
            for episode, item in items.items():
                if active.get(episode) == item.fact.session_id:
                    continue
                if item.delivery["status"] == "presented":
                    self.dismiss(item.notification_id, version=item.version)
                elif item.delivery["status"] not in {"dismissed", "invalidated"}:
                    self._publish(self.store.suppress(item.notification_id))
            for episode, session_id in active.items():
                if episode in items:
                    continue
                # No session title, messages, approval or persona generation: this
                # is a host maintenance notice, including for private background work.
                self.accept(
                    NotificationFact(
                        event_key=WORKSPACE_EVENT_PREFIX + episode,
                        kind="needs_action",
                        title="会话工作区",
                        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
                        session_id=session_id,
                        created_at=self.clock(),
                    ),
                    provided_text=WORKSPACE_NOTICE,
                )
            self._workspace_active = active
            return True
        except Exception:
            # A failed read must never be interpreted as a successful recovery.
            logger.warning("workspace notice reconciliation unavailable", exc_info=True)
            return False
        finally:
            self._workspace_lock.release()

    def start(self) -> None:
        if self._threads:
            return
        self._stopping.clear()
        for item in self.store.recover_generation():
            self._publish(item)
        self._threads = [
            threading.Thread(target=self._worker, daemon=True, name=f"Notification-{i}")
            for i in range(2)
        ]
        for thread in self._threads:
            thread.start()

    def quiesce(self) -> None:
        self._stopping.set()
        self._changed()

    def stop(self, timeout: float = 5.0) -> bool:
        self.quiesce()
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        stopped = not any(thread.is_alive() for thread in self._threads)
        if stopped:
            self._threads = []
        return stopped

    def _publish(self, item: NotificationRecord, *, arrival: bool = False) -> NotificationRecord:
        sound = False
        try:
            if arrival and self.store.consume_sound(item.notification_id):
                enabled = bool(self._settings().get("notificationSoundEnabled", True))
                item = self.store.get(item.notification_id)
                sound = enabled and not self._locked() and not self._stopping.is_set()
        except Exception:
            # Audio is best effort; its bookkeeping must not block visual delivery.
            logger.warning(
                "notification sound claim failed id=%s", item.notification_id, exc_info=True
            )
        try:
            self.publisher(item.to_wire(), sound)
        except Exception:
            logger.warning(
                "notification publication failed id=%s", item.notification_id, exc_info=True
            )
        return item

    def accept(
        self, fact: NotificationFact, *, provided_text: str | None = None
    ) -> NotificationRecord:
        if fact.kind == "run_failed":
            provided_text = fallback_text(fact)
        item = self.store.accept(fact, provided_text=provided_text)
        item = self._revalidate(item)
        item = self._publish(item, arrival=True)
        self._changed()
        return item

    def _settings(self) -> dict[str, Any]:
        return self.reader.read() or {}

    def _locked(self) -> bool:
        state = self.presence.snapshot(now=self.clock(), pet_available=True).desktop
        return state is not None and state.session_state in {"locked", "sleeping"}

    def _valid(self, item: NotificationRecord) -> bool:
        fact = item.fact
        settings = self._settings()
        if fact.expires_at is not None and self.clock() >= fact.expires_at:
            return False
        if fact.kind == "reply_ready":
            mode = settings.get("notificationCompletionMode", "whenNotViewing")
            if mode == "never":
                return False
            if mode == "whenNotViewing":
                desktop = self.presence.snapshot(now=self.clock(), pet_available=True).desktop
                if desktop is not None and (
                    self.clock() - desktop.observed_at <= timedelta(seconds=15)
                    and desktop.current_session_id == fact.session_id
                    and desktop.session_state == "active"
                    and desktop.window_visible
                    and desktop.window_focused
                    and not desktop.window_minimized
                ):
                    return False
        if fact.kind == "needs_action":
            if not settings.get("notificationNeedsActionEnabled", True):
                return False
            if fact.event_key.startswith(WORKSPACE_EVENT_PREFIX):
                if self._workspace_episodes is None or fact.approval_id or not fact.session_id:
                    return False
            elif self.approvals is None or not any(
                request.request_id == fact.approval_id for request in self.approvals.pending()
            ):
                return False
        if fact.kind in {"run_failed", "run_interrupted"} and not settings.get(
            "notificationFailureEnabled", True
        ):
            return False
        if fact.occurrence_id and self.todos is not None:
            try:
                if self.todos.get_occurrence(fact.occurrence_id).invalidated_at is not None:
                    return False
            except Exception:
                return False
        if fact.session_id:
            try:
                if not self.sessions.exists(fact.session_id):
                    return False
            except Exception:
                return False
        return True

    def _revalidate(self, item: NotificationRecord) -> NotificationRecord:
        if item.delivery["status"] in {"presented", "dismissed", "invalidated"}:
            return item
        if not self._valid(item):
            expired = item.fact.expires_at is not None and self.clock() >= item.fact.expires_at
            return self._publish(self.store.suppress(item.notification_id, expired=expired))
        return item

    def snapshot(self) -> list[dict[str, Any]]:
        # Include tombstones so a delayed push/snapshot cannot resurrect an old bubble.
        self._sync_workspace()
        return [self._revalidate(item).to_wire() for item in self.store.list()]

    def snapshot_since(self, token: str | None) -> dict[str, Any]:
        self._sync_workspace()
        # Validity also depends on the clock, approval status, settings and foreground session.
        # Only pending or prepared delivery can change here. State transitions enter the same
        # durable revision stream as concurrent writes and as events missed during reconnect.
        for item in self.store.open_deliveries():
            self._revalidate(item)
        cursor, changed = self.store.snapshot_since(token)
        return {
            "cursor": cursor,
            "notifications": [item.to_wire() for item in changed],
        }

    def invalidate_session(self, session_id: str) -> None:
        for notification_id in self.store.pending_for_session(session_id):
            self._publish(self.store.suppress(notification_id))

    def _check_presentation(self, notification_id: str) -> NotificationRecord:
        item = self.store.get(notification_id)
        if item.fact.event_key.startswith(WORKSPACE_EVENT_PREFIX):
            if not self._sync_workspace(force=True):
                raise NotificationConflict("workspace maintenance status is unavailable")
            item = self.store.get(notification_id)
            episode = item.fact.event_key.removeprefix(WORKSPACE_EVENT_PREFIX)
            if (self._workspace_active or {}).get(episode) != item.fact.session_id:
                raise NotificationConflict("workspace maintenance is no longer required")
        return self._revalidate(item)

    def prepare(self, notification_id: str, *, version: int, window_id: str) -> NotificationRecord:
        self._check_presentation(notification_id)
        if self._locked() or self._stopping.is_set():
            raise NotificationConflict("desktop is not available for presentation")
        return self._publish(
            self.store.prepare(notification_id, version=version, window_id=window_id)
        )

    def presented(
        self, notification_id: str, *, attempt: int, text: str, truncated: bool
    ) -> NotificationRecord:
        item = self._check_presentation(notification_id)
        if self._locked():
            raise NotificationConflict("desktop is locked or sleeping")
        result = self.store.presented(
            notification_id,
            attempt=attempt,
            text=text,
            truncated=truncated,
            now=self.clock(),
            needs_memory_store=not item.fact.event_key.startswith(
                (DEBUG_EVENT_PREFIX, WORKSPACE_EVENT_PREFIX)
            ),
        )
        self._publish(result)
        self._changed()
        return result

    def dismiss(
        self,
        notification_id: str,
        *,
        version: int,
    ) -> NotificationRecord:
        return self._publish(
            self.store.dismiss(
                notification_id,
                version=version,
                now=self.clock(),
            )
        )

    def run_once(self) -> bool:
        if self._stopping.is_set():
            return False
        self._sync_workspace()
        more = self._project_memory()
        if self._locked():
            self._locked_pending = self.store.has_pending_generation()
            return more
        self._locked_pending = False
        item = self.store.claim_next()
        if item is None:
            return more
        item = self._revalidate(item)
        if item.generation_status != "generating":
            return True
        self._publish(item)
        notification_id = item.notification_id
        try:
            if item.fact.kind == "run_failed":
                text, source, diagnostic = fallback_text(item.fact), "fallback", "local_failure"
            else:
                text = self.generator.generate(
                    item.fact,
                    stopping=self._stopping,
                    still_valid=lambda: self._generation_valid(notification_id),
                )
                source, diagnostic = "generated", ""
        except Exception as exc:
            text, source, diagnostic = fallback_text(item.fact), "fallback", type(exc).__name__
            logger.info("notification fallback id=%s reason=%s", item.notification_id, diagnostic)
        if self._stopping.is_set():
            # Leave generating durable: next startup uses fallback without another model call.
            return True
        item = self._revalidate(self.store.get(item.notification_id))
        if item.generation_status == "generating":
            self._publish(
                self.store.ready(item.notification_id, text, source=source, diagnostic=diagnostic),
                arrival=True,
            )
        return True

    def _generation_valid(self, notification_id: str) -> bool:
        item = self.store.get(notification_id)
        return (
            item.generation_status == "generating"
            and item.delivery["status"] not in {"dismissed", "invalidated"}
            and self._valid(item)
        )

    def _worker(self) -> None:
        while not self._stopping.is_set():
            with self._wake:
                observed = self._change_number
            try:
                if self.run_once():
                    continue
            except Exception:
                logger.exception("notification worker iteration failed")
            self._wait_for_change(observed)

    def _wait_for_change(self, observed: int) -> None:
        with self._wake:
            self._wake.wait_for(
                lambda: self._change_number != observed or self._stopping.is_set(),
                timeout=self._wait_seconds(),
            )

    def _wait_seconds(self) -> float:
        now = time.monotonic()
        timeout = _EXTERNAL_CHECK_SECONDS
        if self._workspace_episodes is not None and self._workspace_next_check:
            timeout = min(timeout, max(0, self._workspace_next_check - now))
        if self._memory_retry_at is not None:
            timeout = min(timeout, max(0, self._memory_retry_at - now))
        if self._locked_pending:
            timeout = min(timeout, 1.0)
        return timeout

    def _project_memory(self) -> bool:
        if not self._projection_lock.acquire(blocking=False):
            return False
        try:
            self._memory_retry_at = None
            now = self.clock().timestamp()
            batch = self.store.memory_candidates(
                limit=_PROJECTION_BATCH + 1, without_memory=self.memory is None
            )
            legacy_requires_store: list[str] = []
            more = False
            retry_after = float("inf")
            for index, item in enumerate(batch):
                delivery = item.delivery
                due = float(delivery.get("memoryRetryAt", 0))
                if due > now:
                    retry_after = min(due - now, retry_after)
                    break
                if index == _PROJECTION_BATCH:
                    more = True
                    break
                if item.fact.event_key.startswith((DEBUG_EVENT_PREFIX, WORKSPACE_EVENT_PREFIX)):
                    self.store.mark_memory(item.notification_id, "discarded")
                    continue
                if self.memory is None:
                    legacy_requires_store.append(item.notification_id)
                    continue
                try:
                    outcome = self.memory.record_host_episode(
                        HostEpisode(
                            notification_id=item.notification_id,
                            persona_id=item.fact.persona_id,
                            owner_user_id=item.fact.owner_user_id,
                            occurred_at=datetime.fromisoformat(delivery["presentedAt"]),
                            summary=delivery["memorySummary"],
                        )
                    )
                    self.store.mark_memory(
                        item.notification_id, "discarded" if outcome == "deleted" else "projected"
                    )
                except HostEpisodeConflict:
                    self.store.mark_memory(item.notification_id, "conflict")
                    logger.exception("notification episode conflict id=%s", item.notification_id)
                except Exception:
                    failures = int(delivery.get("memoryFailures", 0)) + 1
                    delay = 2.0 ** min(failures - 1, 6)
                    self.store.defer_memory(
                        item.notification_id, failures=failures, retry_at=now + delay
                    )
                    retry_after = min(delay, retry_after)
                    logger.warning(
                        "notification episode projection failed id=%s",
                        item.notification_id,
                        exc_info=True,
                    )
            if legacy_requires_store:
                self.store.require_memory_store(legacy_requires_store)
            if retry_after < float("inf"):
                self._memory_retry_at = time.monotonic() + retry_after
            return more
        finally:
            self._projection_lock.release()

    def _session_fact(
        self,
        session: Session | SessionState,
        *,
        event_key: str,
        kind: Any,
        run_id: str | None = None,
        approval_id: str | None = None,
        include_history: bool = True,
        recovered: RecoveredEvents | None = None,
    ) -> NotificationFact:
        title = session.initial_title
        if self.session_metadata_store is not None:
            try:
                title = self.session_metadata_store.get(session.session_id).display_title or title
            except (SessionPersistError, UnicodeError):
                logger.warning(
                    "notification session title read failed session=%s; using initial title",
                    session.session_id,
                    exc_info=True,
                )
        task = reply = ""
        if include_history and run_id:
            if isinstance(session, Session):
                task, reply = _run_context(
                    recovered or RecoveredEvents.for_run(session.active_events, run_id),
                    run_id,
                    include_reply=kind == "reply_ready",
                )
            else:
                with session_reader(self.sessions).snapshot(session.session_id) as read:
                    if read.source_version != session.source_version:
                        raise SessionHistoryChanged()
                    task, reply = _run_context(read, run_id, include_reply=kind == "reply_ready")
        return NotificationFact(
            event_key=event_key,
            kind=kind,
            title=title[:120],
            persona_id=session.current_persona_id or BUILTIN_DEFAULT_PERSONA_ID,
            session_id=session.session_id,
            run_id=run_id,
            approval_id=approval_id,
            task=task[:300],
            reply=reply,
            created_at=self.clock(),
        )

    def _live_run_fact(
        self,
        session_id: str,
        *,
        event_key: str,
        kind: str,
        run_id: str,
        approval_id: str | None = None,
    ) -> NotificationFact | None:
        """Retry only the pure read, never publication, generation or sound."""
        created_at: datetime | None = None
        for attempt in range(3):
            try:
                state = session_reader(self.sessions).state(session_id)
                if created_at is not None and state.created_at != created_at:
                    return None
                created_at = state.created_at
                return self._session_fact(
                    state,
                    event_key=event_key,
                    kind=kind,
                    run_id=run_id,
                    approval_id=approval_id,
                )
            except SessionHistoryChanged:
                if attempt == 2:
                    raise
            except (SessionNotFoundError, NotImplementedError):
                # Stateless/private editor runs have no persistent destination.
                return None
        return None

    def on_terminal(self, snapshot: RunSnapshot) -> None:
        if (
            self._stopping.is_set()
            or snapshot.source_kind == "todo_reminder"
            or snapshot.output_visibility == "memory_only"
        ):
            return
        if snapshot.presentation == "none":
            return
        if snapshot.outcome is RunOutcome.COMPLETED:
            kind = "reply_ready"
        elif snapshot.outcome is RunOutcome.FAILED:
            kind = "run_failed"
        elif snapshot.outcome is RunOutcome.CANCELLED and snapshot.reason_code in {
            "client_disconnected",
            "consumer_abandoned",
            "computer_or_owner_runtime_lost",
        }:
            kind = "run_interrupted"
        else:
            return
        fact = self._live_run_fact(
            snapshot.session_id,
            event_key=f"run:{snapshot.session_id}:{snapshot.run_id}",
            kind=kind,
            run_id=snapshot.run_id,
        )
        if fact is None or (kind == "reply_ready" and not fact.reply):
            return
        if snapshot.presentation == "ambient":
            # Existing ambient messages already have wording; do not call another model.
            if fact.reply:
                self.accept(replace(fact, kind="ambient"), provided_text=fact.reply[:160])
            return
        self.accept(fact)

    def on_prepared_message(
        self, session_id: str, delivery_id: str, content: str, created_at: datetime
    ) -> None:
        """Use the already composed message and existing quiet/visibility settings."""
        session = session_reader(self.sessions).state(session_id)
        fact = self._session_fact(
            session, event_key=f"delivery:{delivery_id}", kind="reply_ready", include_history=False
        )
        self.accept(
            replace(fact, task="", reply=content[:800], created_at=created_at),
            provided_text=content[:160],
        )

    def on_recovered(
        self, session: Session, terminal: Event, history: RecoveredEvents | None = None
    ) -> None:
        if self._stopping.is_set():
            return
        run_id = str(terminal.payload["run_id"])
        if history is None:
            history = RecoveredEvents.for_run(session.active_events, run_id)
        start = next(history.run_events(run_id, "run_started"), None)
        if start is not None and (
            start.payload.get("source_kind") == "todo_reminder"
            or start.payload.get("output_visibility") == "memory_only"
            or start.payload.get("presentation") == "none"
        ):
            return
        self.accept(
            self._session_fact(
                session,
                event_key=f"run:{session.session_id}:{run_id}",
                kind="run_interrupted",
                run_id=run_id,
                recovered=history,
            )
        )

    def on_approval(self, payload: dict[str, object]) -> None:
        request_id = str(payload.get("request_id") or "")
        if payload.get("status") != "pending":
            for item in self.store.for_approval(request_id):
                self._revalidate(item)
            return
        if self._stopping.is_set():
            return
        fact = self._live_run_fact(
            str(payload.get("session_id") or ""),
            event_key=f"approval:{request_id}",
            kind="needs_action",
            run_id=str(payload.get("run_id") or ""),
            approval_id=request_id,
        )
        if fact is not None:
            self.accept(fact)

    def on_todo(self, occurrence: ReminderOccurrence) -> str:
        if occurrence.persistence_session_id is None:
            raise ValueError("reminder persistence target is not frozen")
        session = session_reader(self.sessions).state(occurrence.persistence_session_id)
        fact = NotificationFact(
            event_key=f"todo:{occurrence.id}",
            kind="todo_due",
            title=occurrence.facts.title[:120],
            persona_id=session.current_persona_id or BUILTIN_DEFAULT_PERSONA_ID,
            session_id=session.session_id,
            occurrence_id=occurrence.id,
            detail=occurrence.facts.description[:600],
            created_at=self.clock(),
        )
        return self.accept(fact).notification_id
