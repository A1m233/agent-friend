"""Stage and publish a request only when the provider has accepted it."""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from time import perf_counter
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..context import (
    BuildResult,
    CompactionRecord,
    RuntimeContext,
    ToolContextEditRecord,
)
from ..context.checkpoints import bind_business_boundary, compaction_payload
from ..context.errors import ContextCompactionUnavailableError
from ..context.protocol import CompactionControl
from ..context.usage_anchor import (
    digest,
)
from ..conversation_events import (
    ContextCompactionStatus,
)
from ..messages import Message
from ..sessions import (
    Event,
    ModelContextPlan,
    PreparedCacheEpoch,
    PreparedModelHistory,
    SessionModelContext,
)
from ..sessions.mutations import append_to_session, serialized_session

if TYPE_CHECKING:
    from llm_providers import LLMResponseDiagnostics, ProviderRequestWitness

    from ..conversation import Conversation
    from .run import RunScope
    from .usage import Usage

logger = logging.getLogger("agent.conversation")


@dataclass(frozen=True)
class _RequestBasis:
    created_at: datetime
    creation_identity: str | None
    commit_id: str | None
    applied: tuple[str, ...]
    scopes: frozenset[str]


class RequestCommit:
    def __init__(self, owner: Conversation, run: RunScope, usage: Usage) -> None:
        self.run = run
        self.usage = usage
        self.measurements = owner.measurements
        self._cache_epoch = owner._cache_epoch
        self._messages_from_events = owner._messages_from_events
        self._rollout_recorder = owner._rollout_recorder
        self._session = owner._session
        self._session_model_context = owner._session_model_context
        self._session_model_history = owner._session_model_history
        self._store = owner._store
        self.filesystem_scope_context_id: str | None = None
        self.announced_filesystem_scope_ids: set[str] = set()
        self.filesystem_scope_announcements: dict[str, set[str]] = {}
        self.last_cache_epoch_changed = False
        self.compaction: CompactionRecord | None = None
        self.compaction_control = CompactionControl()
        self._control_basis: _RequestBasis | None = None
        self._fingerprint_source: dict[str, object] | None = None
        self._fingerprint = ""
        self._candidate_control: CompactionControl | None = None
        self.compaction_source = ""
        self.tool_context_edit: ToolContextEditRecord | None = None
        self.last_built_system_prompt = ""
        self.model_context_plan: ModelContextPlan | None = None
        self.model_history: PreparedModelHistory | None = None
        self.cache_epoch: PreparedCacheEpoch | None = None
        self.last_model_history_relation = "baseline"

    def filesystem_scope_delta_message(self) -> Message | None:
        context = self.run.tool_context
        if context is None:
            return None
        if self.filesystem_scope_context_id != context.run_id:
            self.filesystem_scope_context_id = context.run_id
            self.announced_filesystem_scope_ids.clear()
            self.filesystem_scope_announcements.clear()
        current_ids = {
            capability.scope_id
            for capability in context.filesystem_authorizations.scopes()
            if capability.source == "skill"
        }
        new_ids = current_ids - self.announced_filesystem_scope_ids
        if not new_ids:
            return None
        content = context.render_filesystem_scopes(new_ids)
        if not content:
            return None
        message = Message(
            role="user",
            content=content,
            meta={
                "model_only": True,
                "trusted_host_context": True,
                "synthetic": "skill_filesystem_scope_delta",
                "prompt_cache_domain": "runtime",
                "scope_lifetime": "current_user_turn",
                "filesystem_scope_ids": sorted(new_ids),
                "filesystem_scope_state": "active",
            },
        )
        self.filesystem_scope_announcements[message.uuid] = set(new_ids)
        return message

    def compaction_source_fingerprint(self, event_digest: str | None = None) -> str:
        """Bind a candidate to the active business branch and committed model view."""
        # Recheck the ordered IDs even for the same list: Message is mutable.
        # Only repeated encoding of identical inputs across validations is saved.
        source: dict[str, object] = {
            "generation": self._session_model_history.generation,
            "messages": tuple(m.uuid for m in self._session_model_history.items),
            "events": event_digest or self._session.compaction_anchor()[0],
            "input_scope": self.usage.usage_scope(None, compatibility_only=True),
        }
        if source != self._fingerprint_source:
            self._fingerprint = digest(source)
            self._fingerprint_source = source
        return self._fingerprint

    def _request_basis(self) -> _RequestBasis:
        context = self.run.tool_context
        return _RequestBasis(
            self._session.created_at,
            self._session.creation_identity,
            self._rollout_recorder.commit_id if self._rollout_recorder is not None else None,
            self._session.model_event_uuids(),
            frozenset(scope.scope_id for scope in context.filesystem_authorizations.scopes())
            if context is not None
            else frozenset(),
        )

    def current_compaction_control(self) -> CompactionControl:
        basis = self._request_basis()
        event_digest, boundary = self._session.compaction_anchor()
        fingerprint = self.compaction_source_fingerprint(event_digest)
        if (
            self.compaction_control.source_fingerprint != fingerprint
            or self._control_basis != basis
        ):
            messages = (
                self._messages_from_events([self._session.events[0], boundary])
                if boundary is not None and boundary.type == "user_message"
                else []
            )
            self._control_basis = basis
            self.compaction_control = CompactionControl(
                mode=self.compaction_control.mode,
                current_user=next((m for m in messages if m.role == "user"), None),
                source_fingerprint=fingerprint,
                read_active_events=lambda: self._session.active_events,
                validate_source=lambda: (
                    basis == self._request_basis()
                    and fingerprint == self.compaction_source_fingerprint()
                ),
            )
        return self.compaction_control

    def validate_pending_compaction_source(self) -> None:
        control = self._candidate_control
        if control is not None and control.validate_source is not None:
            valid = control.validate_source()
        else:
            valid = not self.compaction_source or (
                self.compaction_source == self.compaction_source_fingerprint()
            )
        if not valid:
            self.discard()
            raise ContextCompactionUnavailableError(
                "会话已变化，请按最新内容重新恢复。", reason="source_changed"
            )

    def compaction_event(self, record: CompactionRecord) -> Event:
        """Build a checkpoint fact for the accepted model-history commit boundary."""
        event = Event(
            type="compaction",
            uuid=record.activity_id or str(uuid4()),
            ts=datetime.now(UTC),
            payload=compaction_payload(record),
            meta=self.run.event_meta(),
        )
        return event

    def tool_context_edit_event(self, record: ToolContextEditRecord) -> Event:
        """Build a tool-projection checkpoint without mutating raw results."""
        event = Event(
            type="tool_context_edit",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={
                "cleared_result_uuids": list(record.cleared_result_uuids),
                "newly_cleared_result_uuids": list(record.newly_cleared_result_uuids),
                "tokens_before": record.tokens_before,
                "tokens_after": record.tokens_after,
                "cleared_tokens": record.cleared_tokens,
                "high_water_tokens": record.high_water_tokens,
                "low_water_tokens": record.low_water_tokens,
                "policy_version": record.policy_version,
            },
            meta=self.run.event_meta(),
        )
        return event

    def prepare_context(
        self,
        build: BuildResult,
        plan: ModelContextPlan | None,
        runtime: RuntimeContext,
        raw_history: list[Message],
        system_prompt: str,
    ) -> None:
        """Keep a candidate private until acceptance of its exact source."""
        self._candidate_control = runtime.compaction_control
        self.model_context_plan = plan
        self.compaction = (
            bind_business_boundary(build.new_compaction, raw_history, self._session.active_events)
            if build.new_compaction is not None
            else None
        )
        if self.compaction is not None and not self.compaction.activity_id:
            self.compaction = replace(self.compaction, activity_id=str(uuid4()))
        self.compaction_source = (
            runtime.compaction_control.source_fingerprint if runtime.compaction_control else ""
        )
        self.validate_pending_compaction_source()
        self.tool_context_edit = (
            build.new_tool_context_edit if build.new_tool_context_edit is not None else None
        )
        self.usage.built_messages = list(build.messages)
        self.last_built_system_prompt = system_prompt

    def _clear_candidate(self) -> None:
        self._candidate_control = None
        self.model_history = None
        self.model_context_plan = None
        self.cache_epoch = None
        self.compaction = None
        self.compaction_source = ""
        self.tool_context_edit = None

    def _publish(self, context_events: list[Event]) -> None:
        prepared = self.model_history
        if prepared is None:
            return
        history = copy.copy(self._session_model_history)
        history.commit(prepared)
        history.note_active_events(self._session)
        context = SessionModelContext(self._session_model_context.snapshot)
        plan = self.model_context_plan
        required = set(self.filesystem_scope_announcements)
        if plan is not None:
            required.update(message.uuid for message in plan.messages)
        built_uuids = (
            required.intersection(message.uuid for message in reversed(prepared.items))
            if required
            else set()
        )
        if plan is not None and all(message.uuid in built_uuids for message in plan.messages):
            context.commit(plan)
        # The envelope is frozen and commit replaces it as a unit.
        epoch = copy.copy(self._cache_epoch)
        prepared_epoch = self.cache_epoch
        if prepared_epoch is not None:
            epoch.commit(prepared_epoch)
        if self._rollout_recorder is not None:
            self._rollout_recorder.commit(
                history=history,
                model_context=context,
                cache_epoch=epoch,
                boundary="provider_input_accepted",
                turn_terminal=False,
                context_events=context_events,
            )
        else:
            append_to_session(self._store, self._session, context_events)
        # Publish in-process state only after the durable boundary succeeds.
        self._session_model_history.publish_committed(history)
        self._session_model_history.note_active_events(self._session)
        self._session_model_context.snapshot = context.snapshot
        if prepared_epoch is not None:
            self._cache_epoch.commit(prepared_epoch)
        for message_uuid, scope_ids in tuple(self.filesystem_scope_announcements.items()):
            if message_uuid in built_uuids:
                self.announced_filesystem_scope_ids.update(scope_ids)
        # A rejected attempt may reuse the exact same frozen announcement.
        # Retire it only when this logical request is durably accepted.
        self.filesystem_scope_announcements.clear()

    def commit_user_input(
        self,
        prefix: list[Message],
        user_id: str,
        *,
        prefix_identities: tuple[str, ...] | None = None,
        edit_events: list[Event] | None = None,
        cancel_check: Callable[[], None] | None = None,
    ) -> None:
        """Persist the accepted business branch before budget/provider work can fail.

        This is not provider acceptance: pending summaries, context plans and wire
        witnesses are still committed exclusively by the provider boundary.
        """
        started = perf_counter() if edit_events is not None else None
        candidate = (
            replace(self._session, events=[*self._session.events, *edit_events])
            if edit_events is not None
            else self._session
        )
        suffix = candidate.projected_input_suffix(user_id)
        history = copy.copy(self._session_model_history)
        if edit_events is None and prefix == history.items:
            history.append(suffix)
        else:
            history.adopt_prepared(
                [*prefix, *suffix], stable_system_prompt="", reason="user_input_accepted"
            )
        history.note_active_events(candidate)
        if edit_events is not None and self._rollout_recorder is not None:
            boundary = history.active_event_uuids.index(user_id)
            prefix_identities = history.active_event_uuids[:boundary]
        if started is not None:
            logger.debug(
                "edit_model_history_prepare duration_ms=%.3f", (perf_counter() - started) * 1000
            )
        if self._rollout_recorder is not None:
            self._rollout_recorder.commit(
                history=history,
                model_context=self._session_model_context,
                cache_epoch=self._cache_epoch,
                boundary="user_input_accepted",
                turn_terminal=False,
                business_events=edit_events,
                candidate_session=candidate,
                cancel_check=cancel_check,
            )
        elif edit_events is not None:
            self.run.check_cancel(cancel_check)
            append_to_session(self._store, self._session, edit_events)
        self._session_model_history.publish_committed(history)
        if edit_events is not None and self.run.responses_run is not None:
            # The new branch is already current when the next input is compared.
            self.run.responses_run.bypass()
        if prefix_identities is not None and self._rollout_recorder is not None:
            self._session_model_history.remember_edit_prefix(
                self._session, user_id, prefix_identities, prefix
            )

    def stage(self) -> None:
        self.validate_pending_compaction_source()
        recorder = self._rollout_recorder
        history = self.model_history
        epoch = self.cache_epoch
        if history is None or epoch is None:
            if recorder is not None or self.usage.built_messages is not None:
                raise ContextCompactionUnavailableError(
                    "请求缺少可提交的模型历史，已保留已采纳的输入。", reason="history_not_prepared"
                )
            return
        if recorder is None:
            return
        plan = self.model_context_plan
        context_snapshot = (
            plan.next_snapshot if plan is not None else self._session_model_context.snapshot
        )
        recorder.stage_request(
            history=history.items,
            relation=history.update.relation,
            compaction_id=self.compaction.activity_id if self.compaction else None,
            model_context=context_snapshot,
            cache_epoch=epoch,
            history_generation=(
                self._session_model_history.generation
                + (1 if history.update.relation == "rewrite" else 0)
            ),
            run_id=self.run.run_id,
        )

    def accept(self) -> ContextCompactionStatus | None:
        """Commit accepted history and its checkpoints in one rollout boundary."""
        if self.model_history is None:
            return None
        with serialized_session(self._session.session_id):
            return self._accept_locked()

    def _accept_locked(self) -> ContextCompactionStatus | None:
        self.validate_pending_compaction_source()
        compaction = self.compaction
        tool_context_edit = self.tool_context_edit
        events: list[Event] = []
        completed: ContextCompactionStatus | None = None
        if compaction is not None:
            event = self.compaction_event(compaction)
            events.append(event)
            completed = ContextCompactionStatus(activity_id=event.uuid, phase="completed")
        if tool_context_edit is not None:
            events.append(self.tool_context_edit_event(tool_context_edit))
        self._publish(events)
        self._clear_candidate()
        if compaction is not None:
            self.compaction_control.mode = "automatic"
        return completed

    def discard(self) -> ContextCompactionStatus | None:
        """丢弃尚未被 provider 接受的候选，并返回可清理 UI 的活动事件。"""

        compaction = self.compaction
        if self._rollout_recorder is not None:
            self._rollout_recorder.discard_request()
        self._clear_candidate()
        self.last_model_history_relation = self._session_model_history.last_relation
        self.last_cache_epoch_changed = False
        if compaction is None or not compaction.activity_id:
            return None
        return ContextCompactionStatus(
            activity_id=compaction.activity_id,
            phase="discarded",
        )

    def prepare_history(
        self,
        canonical_messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        settings: dict[str, Any],
        forced_rebase_reason: str | None = None,
    ) -> list[dict[str, Any]]:
        """Stage canonical model items; provider acceptance commits them."""

        built = self.usage.built_messages
        if built is not None:
            rewrite_reason = forced_rebase_reason
            if rewrite_reason is None and (
                self.measurements.last_context_notes.get("compacted")
                or int(self.measurements.last_context_notes.get("dropped_count") or 0) > 0
                or int(self.measurements.last_context_notes.get("tool_results_omitted") or 0) > 0
                or self.measurements.last_context_notes.get("tool_image_groups_omitted")
            ):
                rewrite_reason = "context_rewritten"
            prepared_history = self._session_model_history.prepare(
                built,
                stable_system_prompt=self.last_built_system_prompt,
                reason=rewrite_reason,
            )
            self.model_history = prepared_history
            self.last_model_history_relation = prepared_history.update.relation
            prepared_epoch = self._cache_epoch.prepare(
                persona_id=self._session.current_persona_id,
                system_prompt=self.last_built_system_prompt,
                tools=tools,
                settings={
                    **settings,
                    "__agent_friend_reasoning_preset": (self.run.model_config().reasoning_preset),
                },
                model_route=self.run.route_identity(),
                history_rewrite_reason=(
                    prepared_history.update.reason
                    if prepared_history.update.relation == "rewrite"
                    else None
                ),
            )
            self.cache_epoch = prepared_epoch
            self.last_cache_epoch_changed = prepared_epoch.update.changed
        return canonical_messages

    def model_history_disposition(self) -> str:
        if self._session_model_history.provider_request_count == 0:
            return "baseline"
        if self.last_cache_epoch_changed or self.last_model_history_relation == "rewrite":
            return "rebuilt"
        return "continued"

    def model_history_rebase_reason(self) -> str | None:
        if self.model_history_disposition() != "rebuilt":
            return None
        if self.last_cache_epoch_changed:
            pending = self.cache_epoch
            return pending.update.reason if pending is not None else self._cache_epoch.reason
        return self._session_model_history.last_reason or "model_history_rewritten"

    def accept_wire_relation(
        self, diagnostics: LLMResponseDiagnostics | None
    ) -> tuple[str, str | None]:
        """A provider-side transformation can rebase an otherwise continuous request."""
        if (
            diagnostics is not None
            and diagnostics.request_relation == "rebase"
            and not self.last_cache_epoch_changed
        ):
            self._cache_epoch.advance("provider_transform_rebase")
            return "rebuilt", "provider_transform_rebase"
        return self.model_history_disposition(), self.model_history_rebase_reason()

    def note_final_wire(
        self, witness: ProviderRequestWitness | None, cache_diagnostics: dict[str, Any] | None
    ) -> None:
        """Bind the completed response to its wire evidence before advancing history."""
        if self._rollout_recorder is not None:
            self._rollout_recorder.note_final_wire(witness, cache_diagnostics)
        self._session_model_history.note_provider_request()
