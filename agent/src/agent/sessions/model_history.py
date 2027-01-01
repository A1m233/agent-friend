"""Process-local model conversation history for one active session.

The durable :class:`Session` event stream remains authoritative for product data.
This object owns only the exact, process-local model view needed to keep dynamic
context append-only across separately constructed ``Conversation`` instances.
It stores normalized ``Message`` items, never a prepared provider request body.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from llm_providers.assistant_content import content_metadata

from llm_providers import ProviderAssistantTurn

from ..attachments import AttachmentRef
from ..messages import Message
from .active_history import AppliedHistory
from .errors import HistoryRecoveryError
from .events import ROLLOUT_EVENT_TYPES, Event
from .history_sources import checked_suffix, message_source_uuids
from .session import Session

HistoryRelation = Literal["baseline", "append", "rewrite", "unchanged"]


def _copy_messages(messages: Sequence[Message]) -> list[Message]:
    """Isolate a whole view without reconstructing immutable fields per row."""
    result: list[Message] = []
    memo: dict[int, Any] = {id(messages): result} if isinstance(messages, list) else {}
    for message in messages:
        if type(message) is not Message or id(message) in memo:
            result.append(copy.deepcopy(message, memo))
            continue
        clone = copy.copy(message)
        # A single memo preserves shared metadata and backreferences. Keep
        # extensions isolated too, including mutable tzinfo on a datetime.
        memo[id(message)] = clone
        for name, value in vars(message).items():
            if type(value) is str or (
                type(value) is datetime and (value.tzinfo is None or type(value.tzinfo) is timezone)
            ):
                continue
            setattr(clone, name, copy.deepcopy(value, memo))
        result.append(clone)
    return result


def model_relevant_event_uuids(session: Session) -> tuple[str, ...]:
    """Return business/model facts while excluding rollout bookkeeping itself."""

    return session.model_event_uuids()


def _is_delivery(row: Event) -> bool:
    source = row.meta.get("message_source")
    return (
        row.type in {"system_trigger", "assistant_message"}
        and isinstance(source, dict)
        and source.get("kind") == "agent_initiated"
    )


def _reminder_trigger(row: Event) -> bool:
    return row.type == "system_trigger" and row.payload.get("source_kind") == "todo_reminder"


def _resets_reminder(row: Event) -> bool:
    return row.type in {"assistant_message", "tool_call_result", "model_output_rejection"} or (
        row.type == "system_trigger"
        and row.payload.get("source_kind") in {"todo_reminder", "cross_session_message"}
    )


def _validate_response_groups(rows: list[Event]) -> None:
    """Legacy projection may suppress orphaned rows. An incremental replay cannot."""
    if not any(
        e.type in {"tool_call_request", "tool_call_result", "provider_reasoning_state"}
        for e in rows
    ):
        return
    normalized, _ = Session._normalize_tool_transactions(rows, strict_sources=True)
    if len(normalized) != len(rows):
        raise HistoryRecoveryError("unverified_response")
    for i, row in enumerate(rows):
        if row.type != "provider_reasoning_state":
            continue
        previous = rows[i - 1] if i else None
        following = rows[i + 1] if i + 1 < len(rows) else None
        if not (
            (
                previous
                and previous.type == "assistant_message"
                and previous.meta.get("run_id") == row.meta.get("run_id")
            )
            or (
                following
                and following.type == "tool_call_request"
                and following.meta.get("run_id") == row.meta.get("run_id")
            )
        ):
            raise HistoryRecoveryError("unverified_response")


@dataclass(frozen=True)
class HistoryUpdate:
    relation: HistoryRelation
    previous_items: int
    current_items: int
    reason: str | None = None


@dataclass(frozen=True)
class PreparedModelHistory:
    items: tuple[Message, ...]
    update: HistoryUpdate
    base_revision: object = field(repr=False, compare=False)


@dataclass
class _EditPrefix:
    session: Session
    target: str
    event_ids: tuple[str, ...]
    items: tuple[Message, ...]


@dataclass
class SessionModelHistory:
    """Canonical model-visible items for the current process epoch."""

    items: list[Message] = field(default_factory=list)
    active_event_uuids: tuple[str, ...] = ()
    generation: int = 0
    provider_request_count: int = 0
    last_relation: HistoryRelation = "baseline"
    last_reason: str | None = "session_start"
    _edit_prefix: _EditPrefix | None = field(default=None, repr=False, compare=False)
    _revision: object = field(default_factory=object, repr=False, compare=False)
    _origin: tuple[str, datetime] | None = field(default=None, repr=False, compare=False)
    _creation_identity: str | None = field(default=None, repr=False, compare=False)

    def remember_edit_prefix(
        self, session: Session, target: str, event_ids: tuple[str, ...], items: list[Message]
    ) -> None:
        # The caller's pre-turn snapshot already owns these messages. A cold
        # session, a later input or a changed set of surviving facts cannot hit.
        self._edit_prefix = _EditPrefix(session, target, event_ids, tuple(_copy_messages(items)))

    def edit_prefix(
        self, session: Session, target: str, event_ids: tuple[str, ...]
    ) -> list[Message] | None:
        cached = self._edit_prefix
        if (
            cached is not None
            and cached.session is session
            and cached.target == target
            and cached.event_ids == event_ids
        ):
            return _copy_messages(cached.items)
        return None

    @classmethod
    def from_session(
        cls, session: Session, *, reason: str = "session_start"
    ) -> SessionModelHistory:
        # Direct Conversation construction can bypass the manager. Never treat
        # a journal carrying model history as a fresh business-only session.
        restored = session.restored_rollout
        if restored is None and any(
            row.type in ROLLOUT_EVENT_TYPES or row.type == "compaction" for row in session.events
        ):
            from .rollout import restore_rollout

            restored = restore_rollout(session)
        if restored is not None:
            if restored.runtime_blocked:
                raise HistoryRecoveryError(restored.reason)
            history = copy.copy(restored.history)
            history.reconcile(session)
            return history
        return cls.from_business_session(session, reason=reason)

    @classmethod
    def from_business_session(
        cls, session: Session, *, reason: str = "session_start"
    ) -> SessionModelHistory:
        """Build a new-process baseline without persisted model-only items."""

        return cls(
            items=copy.deepcopy(session.business_llm_messages),
            active_event_uuids=model_relevant_event_uuids(session),
            last_relation="baseline",
            last_reason=reason,
            _origin=(session.session_id, session.created_at),
            _creation_identity=session.creation_identity,
        )

    @classmethod
    def from_persisted(
        cls,
        items: Sequence[Message],
        *,
        active_event_uuids: Sequence[str],
        generation: int,
        provider_request_count: int,
        reason: str,
    ) -> SessionModelHistory:
        return cls(
            items=copy.deepcopy(list(items)),
            active_event_uuids=tuple(active_event_uuids),
            generation=generation,
            provider_request_count=provider_request_count,
            last_relation="baseline",
            last_reason=reason,
        )

    def snapshot(self) -> list[Message]:
        return _copy_messages(self.items)

    def _check_origin(self, session: Session) -> None:
        origin = (session.session_id, session.created_at)
        if self._origin is not None and self._origin != origin:
            raise HistoryRecoveryError("session_replaced")
        if self.active_event_uuids and self.active_event_uuids[0] != session.session_id:
            raise HistoryRecoveryError("session_replaced")
        if session.creation_identity is not None:
            if self._creation_identity not in (None, session.creation_identity):
                raise HistoryRecoveryError("session_replaced")
            self._creation_identity = session.creation_identity
        self._origin = origin

    def reconcile(self, session: Session) -> HistoryUpdate:
        """Reconcile applied sources against the last accepted model prefix.

        An applied fact need not have a message with the same ID (or any
        message). Preserve model-only items, validate a private delta and
        publish its source position together with its messages.
        """
        self._check_origin(session)
        previous = len(self.items)
        staged = copy.copy(self)
        with session._application_history() as applied:
            current = applied.model_ids
            if applied.conflicting_sources:
                raise HistoryRecoveryError("source_conflict")
            if current == self.active_event_uuids:
                return HistoryUpdate("unchanged", previous, previous)
            start = len(self.active_event_uuids)
            if current[:start] != self.active_event_uuids:
                start = staged._recover_inserted_sources(session, applied)
            if start >= 0:
                staged._apply_suffix(session, applied, start)

        if start < 0:
            from .turn_origin import recover_surviving_prefix

            restored = recover_surviving_prefix(session)
            if restored is None or restored.active_event_uuids != current:
                raise HistoryRecoveryError("unverified_model_prefix")
            staged.items = restored.items
            staged.generation += 1
            staged.last_relation = "rewrite"
            staged.last_reason = "surviving_rollout_prefix"

        if staged.generation == self.generation:
            staged.last_relation = "append" if len(staged.items) > previous else "unchanged"
            staged.last_reason = None
        staged.active_event_uuids = current
        staged._revision = object()
        self.publish_committed(staged)
        return HistoryUpdate(self.last_relation, previous, len(self.items), self.last_reason)

    def _recover_inserted_sources(self, session: Session, applied: AppliedHistory) -> int:
        """Accept a provable delivery gap anchored by a retained, unmodified reply.

        Never splice across a replacement or infer a position from message
        count. Edits and uncertain gaps need an earlier verified commit.
        """
        old = self.active_event_uuids
        current = applied.model_ids
        gap = next((i for i, uid in enumerate(old) if i >= len(current) or uid != current[i]), -1)
        if gap < 0 or (resume := applied.model_positions.get(old[gap])) is None:
            return -1
        end = resume + len(old) - gap
        if resume <= gap or current[resume:end] != old[gap:]:
            return -1
        rows = applied.model_events
        missing = rows[gap:resume]
        if not all(row.type == "todo_reminder" or _is_delivery(row) for row in missing):
            return -1
        if any(row.type in {"compaction", "tool_context_edit"} for row in rows[resume:]):
            return -1
        return self._insert_delivery(session, applied, gap, resume, end)

    def repair_legacy_reminder(self, session: Session) -> bool:
        """Detect v1 commits that advanced the cursor but dropped a derived state.

        Require a retained reply to the same trigger on this branch. Anything
        covered by a later replacement must stay out of the active window.
        """
        with session._application_history() as applied:
            end = len(self.active_event_uuids)
            if applied.conflicting_sources or applied.model_ids[:end] != self.active_event_uuids:
                return False
            rows = applied.model_events
            existing = {item.uuid for item in self.items}
            repaired = False
            for gap in range(len(rows) - 1, 0, -1):
                row = rows[gap]
                if row.type in {"compaction", "tool_context_edit"}:
                    break
                if row.type != "todo_reminder" or gap + 2 >= end:
                    continue
                trigger, reply = rows[gap + 1], rows[gap + 2]
                if (
                    not _reminder_trigger(trigger)
                    or reply.type != "assistant_message"
                    or reply.payload.get("partial")
                    or reply.uuid not in existing
                    or reply.meta.get("run_id") != trigger.meta.get("run_id")
                    or row.payload.get("occurrence_status", "delivered") != "delivered"
                    or f"{row.uuid}-reminder-state" in existing
                ):
                    continue
                if self._insert_delivery(session, applied, gap, gap + 1, end) == end:
                    repaired = True
            return repaired

    def _insert_delivery(
        self, session: Session, applied: AppliedHistory, gap: int, resume: int, end: int
    ) -> int:
        rows = applied.model_events
        # A missing reminder can leave a legacy trigger-derived state behind.
        # Project the pair once, preserving only the authoritative fact.
        anchor = resume
        discarded: set[str] = set()
        if anchor < end and _reminder_trigger(rows[anchor]):
            discarded.add(f"{rows[anchor].uuid}-reminder-state")
            anchor += 1
        if anchor >= end or rows[anchor].type not in {"assistant_message", "user_message"}:
            return -1
        target = rows[anchor]
        retained = [item for item in self.items if item.uuid not in discarded]
        positions = [
            i
            for i, item in enumerate(retained)
            if item.role == ("assistant" if target.type == "assistant_message" else "user")
            and (
                item.uuid == target.uuid
                or (item.role == "user" and target.uuid in message_source_uuids(item, applied))
            )
        ]
        if len(positions) != 1:
            return -1
        index = positions[0]
        if retained[index].content != target.payload.get("content", ""):
            return -1
        inserted = session.project_applied_messages(rows[gap:anchor])
        known = {item.uuid for item in retained}
        if not inserted or any(m.uuid in known for m in inserted):
            return -1
        self.items = [*retained[:index], *copy.deepcopy(inserted), *retained[index:]]
        self._revision = object()
        self.generation += 1
        self.last_relation = "rewrite"
        self.last_reason = "verified_delivery_gap"
        return end

    def _apply_suffix(self, session: Session, applied: AppliedHistory, start: int) -> None:
        rows = checked_suffix(applied, start)
        if not rows:
            return
        # Legacy no-op tool checkpoints carry no history replacement.
        if (
            self.items
            or self.last_reason != "session_start"
            or self.provider_request_count
            or self.generation
        ) and any(
            e.type == "compaction"
            or (e.type == "tool_context_edit" and e.payload.get("cleared_result_uuids") != [])
            for e in rows
        ):
            raise HistoryRecoveryError("unverified_context_change")

        # A previously committed request may acquire its result after restart.
        # It must attach to the original call rather than becoming an orphan.
        if any(e.type == "tool_call_result" for e in rows):
            rows = self._bind_late_results(applied, rows, start)

        # A cancellation before the first delta records a UI-only empty
        # partial. Skill material becomes model history on acceptance only.
        rows = [
            row
            for row in rows
            if row.type not in {"skill_context", "skill_catalog_state"}
            and not (
                row.type == "assistant_message"
                and row.payload.get("partial") is True
                and not row.payload.get("content")
                and not row.payload.get("attachments")
            )
        ]

        # Suffixes can begin at the trigger even though its delivery was
        # committed earlier. Supply only that boundary fact to the projector.
        witness = None
        if any(_reminder_trigger(e) for e in rows):
            for pos in range(start - 1, -1, -1):
                row = applied.model_events[pos]
                if row.type == "todo_reminder":
                    witness = row
                    break
                if _resets_reminder(row):
                    break
        if witness is not None:
            rows = [witness, *rows]
        _validate_response_groups(rows)
        projected = session.project_applied_messages(rows, include_model_only=True)
        if witness is not None:
            projected = projected[1:]
        existing = {item.uuid: item for item in self.items}
        additions: list[Message] = []
        for message in projected:
            if (other := existing.get(message.uuid)) is not None:
                if other.to_openai() != message.to_openai():
                    raise HistoryRecoveryError("source_conflict")
                continue
            additions.append(message)
            existing[message.uuid] = message
        if additions:
            # Keep the reason and generation of a preceding source repair.
            self.items = [*self.items, *copy.deepcopy(additions)]

    def _bind_late_results(
        self, applied: AppliedHistory, rows: list[Event], start: int
    ) -> list[Event]:
        pending = {(run, call): uid for call, _, run, uid in self.unmatched_tool_sources()}
        if not pending:
            return rows
        remaining: list[Event] = []
        for row in rows:
            run, call = row.meta.get("run_id"), row.payload.get("tool_call_id")
            if row.type != "tool_call_result":
                remaining.append(row)
                continue
            if not isinstance(call, str) or (run is not None and not isinstance(run, str)):
                raise HistoryRecoveryError("unverified_response")
            if (run, call) not in pending:
                remaining.append(row)
                continue
            source = pending[(run, call)]
            matches = [
                event
                for event in applied.tool_sources.get((run, call), ())
                if not source or event.uuid == source
            ]
            if len(matches) != 1 or applied.model_positions[matches[0].uuid] >= start:
                raise HistoryRecoveryError("unverified_response")
            request = matches[0]
            stable = request.payload.get("event_tool_call_id")
            if stable and stable != row.payload.get("event_tool_call_id"):
                raise HistoryRecoveryError("unverified_response")
            result = Session._project_messages([row], include_model_only=False)[0]
            self.insert_tool_result_after_call(
                content=result.content,
                tool_name=str(request.payload.get("tool_name", "")),
                tool_call_id=call,
                timestamp=row.ts,
                event_uuid=row.uuid,
                run_id=run,
                source_event_uuid=source,
                is_error=row.payload.get("is_error") is True,
                images=result.images,
            )
            del pending[(run, call)]
        return remaining

    def adopt_prepared(
        self,
        messages: Sequence[Message],
        *,
        stable_system_prompt: str,
        reason: str | None = None,
    ) -> HistoryUpdate:
        """Adopt one canonical model build, excluding the stable system envelope."""

        prepared = self.prepare(
            messages,
            stable_system_prompt=stable_system_prompt,
            reason=reason,
        )
        # This candidate never leaves this method, so the isolated replacement
        # can be taken directly. Public commit() must detach from its caller.
        self._commit(prepared, owned=True)
        return prepared.update

    def prepare(
        self,
        messages: Sequence[Message],
        *,
        stable_system_prompt: str,
        reason: str | None = None,
    ) -> PreparedModelHistory:
        rows = tuple(messages)
        if rows and rows[0].role == "system" and rows[0].content == stable_system_prompt:
            rows = rows[1:]
        candidate = _copy_messages(rows)
        previous = len(self.items)
        if self._is_prefix(self.items, candidate):
            relation: HistoryRelation = "unchanged" if previous == len(candidate) else "append"
        else:
            relation = "rewrite"
        update = HistoryUpdate(
            relation,
            previous,
            len(candidate),
            reason if relation == "rewrite" else None,
        )
        return PreparedModelHistory(tuple(candidate), update, self._revision)

    def commit(self, prepared: PreparedModelHistory) -> None:
        self._commit(prepared, owned=False)

    def _commit(self, prepared: PreparedModelHistory, *, owned: bool) -> None:
        if prepared.base_revision is not self._revision:
            raise HistoryRecoveryError("stale_history")
        count = prepared.update.previous_items
        if prepared.update.relation != "rewrite" and self.items == list(prepared.items[:count]):
            tail = prepared.items[count:]
            self.items = [*self.items, *(tail if owned else _copy_messages(tail))]
        else:
            self.items = list(prepared.items) if owned else _copy_messages(prepared.items)
        self._revision = object()
        if prepared.update.relation == "rewrite":
            self.generation += 1
        self.last_relation = prepared.update.relation
        self.last_reason = prepared.update.reason

    def publish_committed(self, staged: SessionModelHistory) -> None:
        """Take ownership of the staged model items after their durable commit succeeds."""
        self.items = staged.items
        self._revision = staged._revision
        self._origin = staged._origin
        self._creation_identity = staged._creation_identity
        self.active_event_uuids = staged.active_event_uuids
        self.generation = staged.generation
        self.provider_request_count = staged.provider_request_count
        self.last_relation = staged.last_relation
        self.last_reason = staged.last_reason

    def append(self, messages: Sequence[Message]) -> None:
        # A writer may be operating on a private shallow copy while waiting
        # for disk acknowledgement. Never extend the published list in place.
        self.items = [*self.items, *copy.deepcopy(list(messages))]
        self._revision = object()
        self.last_relation = "append"
        self.last_reason = None

    def append_provider_assistant(
        self,
        assistant: ProviderAssistantTurn,
        *,
        timestamp: datetime,
        event_uuid: str | None = None,
        run_id: str | None = None,
        item_event_uuids: Mapping[str, str] | None = None,
        tool_event_uuids: tuple[str, ...] = (),
    ) -> Message:
        # Only bindable proposals acquire a business event. Rejected duplicates
        # must not consume the next parallel call's source identity.
        source_by_call: dict[int, str] = {}
        if tool_event_uuids:
            seen: set[str] = set()
            for call in assistant.tool_calls:
                if not call.tool_call_id or not call.tool_name or call.tool_call_id in seen:
                    continue
                seen.add(call.tool_call_id)
                if len(source_by_call) >= len(tool_event_uuids):
                    raise HistoryRecoveryError("unverified_response")
                source_by_call[id(call)] = tool_event_uuids[len(source_by_call)]
            if len(source_by_call) != len(tool_event_uuids):
                raise HistoryRecoveryError("unverified_response")
        if assistant.text_items:
            group_id = str(uuid4())
            ordered: list[tuple[int, ProviderAssistantTurn, str | None, str | None]] = [
                (
                    item.output_index,
                    ProviderAssistantTurn(item.content),
                    (item_event_uuids or {}).get(item.item_id),
                    item.phase,
                )
                for item in assistant.text_items
                if item.content
            ]
            ordered.extend(
                (
                    call.output_index
                    if call.output_index is not None
                    else max((item.output_index for item in assistant.text_items), default=0) + 1,
                    ProviderAssistantTurn(None, (call,)),
                    None,
                    None,
                )
                for call in assistant.tool_calls
            )
            first: Message | None = None
            for output_index, part, identity, phase in sorted(ordered, key=lambda entry: entry[0]):
                message = self.append_provider_assistant(
                    part,
                    timestamp=timestamp,
                    event_uuid=identity,
                    run_id=run_id,
                    tool_event_uuids=tuple(
                        uid for call in part.tool_calls if (uid := source_by_call.get(id(call)))
                    ),
                )
                # append() owns a copy: set the same metadata on both returned
                # and stored objects before any serialization/checkpoint.
                extra: dict[str, object] = {
                    "assistant_response_id": group_id,
                    "phase": phase or "unknown",
                }
                if first is None and assistant.reasoning_state is not None:
                    extra["provider_reasoning_state"] = assistant.reasoning_state.to_event_payload()
                    if run_id:
                        extra["provider_reasoning_run_id"] = run_id
                source_item = next(
                    (item for item in assistant.text_items if item.output_index == output_index),
                    None,
                )
                if source_item is not None and source_item.content_parts:
                    extra["content_parts"] = content_metadata(source_item.content_parts)
                message.meta.update(extra)
                self.items[-1].meta.update(copy.deepcopy(extra))
                if first is None:
                    first = message
            if first is not None:
                return first
        meta: dict[str, object] = {}
        if run_id:
            meta["provider_run_id"] = run_id
        if assistant.tool_calls:
            meta["tool_calls"] = [
                {
                    "id": item.tool_call_id,
                    "name": item.tool_name,
                    "args": {},
                    "arguments_json": item.arguments_json,
                    **({"source_event_uuid": uid} if (uid := source_by_call.get(id(item))) else {}),
                }
                for item in assistant.tool_calls
            ]
        if assistant.reasoning_state is not None:
            meta["provider_reasoning_state"] = assistant.reasoning_state.to_event_payload()
            if run_id:
                meta["provider_reasoning_run_id"] = run_id
        message = (
            Message(
                role="assistant",
                content=assistant.content or "",
                timestamp=timestamp,
                meta=meta,
                uuid=event_uuid,
            )
            if event_uuid is not None
            else Message(
                role="assistant",
                content=assistant.content or "",
                timestamp=timestamp,
                meta=meta,
            )
        )
        self.append([message])
        return message

    def append_tool_result(
        self,
        *,
        content: str,
        tool_call_id: str,
        tool_name: str,
        timestamp: datetime,
        event_uuid: str,
        is_error: bool,
        images: tuple[AttachmentRef, ...] = (),
        run_id: str | None = None,
    ) -> Message:
        meta: dict[str, object] = {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "is_error": is_error,
        }
        if run_id:
            meta["provider_run_id"] = run_id
        message = Message(
            role="tool",
            content=content,
            images=images,
            timestamp=timestamp,
            uuid=event_uuid,
            meta=meta,
        )
        self.append([message])
        return message

    def insert_tool_result_after_call(
        self,
        *,
        content: str,
        tool_call_id: str,
        tool_name: str,
        timestamp: datetime,
        event_uuid: str,
        is_error: bool,
        images: tuple[AttachmentRef, ...] = (),
        run_id: str | None = None,
        source_event_uuid: str | None = None,
    ) -> Message:
        """Insert a repaired result next to its call instead of at the history tail."""

        meta: dict[str, object] = {
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "is_error": is_error,
        }
        if run_id:
            meta["provider_run_id"] = run_id
        message = Message(
            role="tool",
            content=content,
            images=images,
            timestamp=timestamp,
            uuid=event_uuid,
            meta=meta,
        )
        original_items = self.items
        existing = [item for item in original_items if item.uuid == event_uuid]
        self.items = [item for item in original_items if item.uuid != event_uuid]
        insertion_index = self._tool_result_insertion_index(
            tool_call_id, run_id=run_id, source_event_uuid=source_event_uuid
        )
        if insertion_index is None:
            self.items = original_items
            raise HistoryRecoveryError("unverified_response")
        self.items.insert(insertion_index, message)
        if self.items == original_items:
            return existing[0] if existing else message
        self._revision = object()
        if not existing and insertion_index == len(original_items):
            self.last_relation = "append"
            self.last_reason = None
            return message
        self.generation += 1
        self.last_relation = "rewrite"
        self.last_reason = "tool_result_history_repair"
        return message

    def unmatched_tool_calls(self) -> tuple[tuple[str, str, str | None], ...]:
        return tuple((call, name, run) for call, name, run, _ in self.unmatched_tool_sources())

    def unmatched_tool_sources(self) -> tuple[tuple[str, str, str | None, str | None], ...]:
        """Return calls that would reach a non-tool boundary without a result."""

        missing: list[tuple[str, str, str | None, str | None]] = []
        pending: dict[str, tuple[str, str | None, str | None]] = {}
        pending_group: object = None
        for message in self.items:
            if message.role == "tool":
                tool_call_id = message.meta.get("tool_call_id")
                if isinstance(tool_call_id, str):
                    pending.pop(tool_call_id, None)
                continue
            group = message.meta.get("assistant_response_id")
            if pending and not (message.role == "assistant" and group and group == pending_group):
                missing.extend(
                    (tool_call_id, *details) for tool_call_id, details in pending.items()
                )
                pending = {}
            pending_group = group
            if message.role != "assistant":
                continue
            raw_calls = message.meta.get("tool_calls")
            if not isinstance(raw_calls, list):
                continue
            for raw_call in raw_calls:
                if not isinstance(raw_call, dict):
                    continue
                tool_call_id = raw_call.get("id")
                if not isinstance(tool_call_id, str) or not tool_call_id:
                    continue
                tool_name = raw_call.get("name")
                raw_run_id = (
                    message.meta.get("provider_run_id")
                    or message.meta.get("provider_reasoning_run_id")
                    or message.meta.get("run_id")
                )
                run_id = raw_run_id if isinstance(raw_run_id, str) and raw_run_id else None
                uid = raw_call.get("source_event_uuid")
                pending[tool_call_id] = (
                    tool_name if isinstance(tool_name, str) else "",
                    run_id,
                    uid if isinstance(uid, str) and uid else None,
                )
        missing.extend((tool_call_id, *details) for tool_call_id, details in pending.items())
        return tuple(missing)

    @staticmethod
    def validate_provider_tool_history(messages: Sequence[Mapping[str, Any]]) -> None:
        """Fail locally when a provider message list violates tool pairing rules."""

        pending: set[str] = set()
        pending_group: object = None
        for index, message in enumerate(messages):
            role = message.get("role")
            if role == "tool":
                tool_call_id = message.get("tool_call_id")
                if not isinstance(tool_call_id, str) or not tool_call_id:
                    raise ValueError(
                        "model_history_tool_transaction_invalid: "
                        f"tool message at index {index} has no tool_call_id"
                    )
                if tool_call_id not in pending:
                    raise ValueError(
                        "model_history_tool_transaction_invalid: "
                        f"orphan tool result {tool_call_id!r} at index {index}"
                    )
                pending.remove(tool_call_id)
                continue
            group = message.get("_assistant_response_id")
            if pending and not (role == "assistant" and group and group == pending_group):
                raise ValueError(
                    "model_history_tool_transaction_invalid: missing tool results "
                    f"{sorted(pending)!r} before message index {index}"
                )
            pending_group = group
            if role != "assistant":
                continue
            raw_calls = message.get("tool_calls")
            if not isinstance(raw_calls, list) or not raw_calls:
                continue
            call_ids: list[str] = []
            for raw_call in raw_calls:
                call_id = raw_call.get("id") if isinstance(raw_call, Mapping) else None
                if not isinstance(call_id, str) or not call_id:
                    # Unbindable model output is represented by a separate
                    # model_output_rejection fact and never starts a tool transaction.
                    continue
                call_ids.append(call_id)
            if not call_ids:
                continue
            if len(call_ids) != len(set(call_ids)) or pending.intersection(call_ids):
                raise ValueError(
                    "model_history_tool_transaction_invalid: duplicate tool call ids "
                    f"at message index {index}"
                )
            pending.update(call_ids)
        if pending:
            raise ValueError(
                "model_history_tool_transaction_invalid: missing tool results "
                f"{sorted(pending)!r} at end of history"
            )

    def _tool_result_insertion_index(
        self, tool_call_id: str, *, run_id: str | None, source_event_uuid: str | None
    ) -> int | None:
        for index in range(len(self.items) - 1, -1, -1):
            message = self.items[index]
            if message.role != "assistant":
                continue
            raw_calls = message.meta.get("tool_calls")
            if not isinstance(raw_calls, list) or not any(
                isinstance(raw_call, dict)
                and raw_call.get("id") == tool_call_id
                and (
                    not source_event_uuid or raw_call.get("source_event_uuid") == source_event_uuid
                )
                for raw_call in raw_calls
            ):
                continue
            message_run_id = (
                message.meta.get("provider_run_id")
                or message.meta.get("provider_reasoning_run_id")
                or message.meta.get("run_id")
            )
            if run_id and message_run_id and message_run_id != run_id:
                continue
            insertion_index = index + 1
            group = message.meta.get("assistant_response_id")
            while insertion_index < len(self.items) and (
                self.items[insertion_index].role == "tool"
                or (
                    group and self.items[insertion_index].meta.get("assistant_response_id") == group
                )
            ):
                insertion_index += 1
            return insertion_index
        return None

    def note_active_events(self, session: Session) -> None:
        self._check_origin(session)
        current = model_relevant_event_uuids(session)
        if current != self.active_event_uuids:
            self.active_event_uuids = current
            self._revision = object()

    def note_provider_request(self) -> None:
        self.provider_request_count += 1

    @staticmethod
    def _is_prefix(previous: Sequence[Message], current: Sequence[Message]) -> bool:
        if len(previous) > len(current):
            return False
        return all(
            old.uuid == new.uuid and old.to_openai() == new.to_openai()
            for old, new in zip(previous, current, strict=False)
        )


__all__ = [
    "HistoryRecoveryError",
    "HistoryRelation",
    "HistoryUpdate",
    "PreparedModelHistory",
    "SessionModelHistory",
    "message_source_uuids",
    "model_relevant_event_uuids",
]
