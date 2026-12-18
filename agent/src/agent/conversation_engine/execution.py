"""Run a single user or system task and release its bindings on every exit path."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Generator, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from llm_providers import (
    LLMRetryScheduled,
    LLMTextDelta,
    LLMTurnDone,
    ModelRuntimeConfig,
)
from memory import (
    ConversationFragment,
    Utterance,
)

from ..approvals.models import SessionApprovalModeState
from ..attachments import AttachmentRef
from ..context.protocol import CompactionControl
from ..conversation_events import (
    AssistantImage,
    AssistantImageStart,
    AssistantMessageEnd,
    AssistantMessageMetadata,
    AssistantMessagePhase,
    AssistantMessageReset,
    AssistantMessageStart,
    AssistantPhaseStatus,
    ContextCompactionStatus,
    ConversationEvent,
    ModelResponseStatus,
    TurnDone,
)
from ..errors import AgentError
from ..latency import (
    observe_run_phase,
)
from ..message_references import (
    QuotedTextReference,
    parse_quoted_text_references,
    quoted_text_references_to_dicts,
)
from ..sessions.continuation import ContinuationTarget, continuation_target
from ..sessions.mutations import serialized_session
from ..sessions.steering import restore_user_input
from ..sessions.turn_origin import history_before_rewrite
from ..skills import (
    SkillSelection,
    SkillTurnSnapshot,
)
from ..system_prompt.sections import PromptChannel
from ..system_prompt.surfaces import (
    InteractionSurfaceId,
)
from ..tool_runtime import (
    ToolProgressTracker,
    ToolRunContext,
    ToolRunState,
)
from .calls import ToolProposals
from .context import ContextBuilder
from .inputs import TurnInputs, _compose_turn_context, _RewritePlan
from .loop import TurnLoop
from .output import AssistantOutput
from .pending import RequestCommit
from .results import ToolResults
from .run import RunScope, _interruption_reason_code, _is_explicit_run_cancellation
from .sampling import ModelStream
from .skills import TurnSkills
from .tools import ToolBatch
from .trace import ModelTrace
from .usage import Usage

if TYPE_CHECKING:
    from ..conversation import Conversation
    from ..runtime.inbox import SystemTriggerEvent
    from ..runtime.steering import RunInputBuffer
    from ..session_requests.user_input import UserInput

logger = logging.getLogger("agent.conversation")


class Execution:
    def __init__(self, owner: Conversation) -> None:
        self.run = RunScope(owner)
        self.usage = Usage(owner, self.run)
        self.pending = RequestCommit(owner, self.run, self.usage)
        self.skills = TurnSkills(owner, self.run)
        self.inputs = TurnInputs(owner, self.run, self.pending, self.skills)
        self.output = AssistantOutput(owner, self.run, self.usage)
        self.context = ContextBuilder(owner, self.run, self.usage, self.pending, self.skills)
        self.results = ToolResults(owner, self.run, self.usage)
        self.sampling = ModelStream(
            owner, self.run, self.usage, self.pending, self.output, self.context
        )
        self.trace = ModelTrace(
            owner, self.run, self.usage, self.pending, self.skills, self.context, self.sampling
        )
        self.calls = ToolProposals(
            owner, self.run, self.skills, self.inputs, self.context, self.results
        )
        self.tools = ToolBatch(owner, self.run, self.skills, self.results, self.calls)
        self.loop = TurnLoop(
            owner,
            self.run,
            self.usage,
            self.pending,
            self.inputs,
            self.output,
            self.context,
            self.trace,
            self.calls,
            self.tools,
        )
        self._input_accepted_callback = owner._input_accepted_callback
        self._memory = owner._memory
        self._post_turn_external = owner._post_turn_external
        self._run_latency_context = owner._run_latency_context
        self._run_usage_callback = owner._run_usage_callback
        self._session = owner._session
        self._session_file_inputs = owner._session_file_inputs
        self._session_model_history = owner._session_model_history
        self._store = owner._store
        self._tool_run_policy = owner._tool_run_policy
        self._validate_references_for_session = owner._validate_references_for_session
        self.publish_execution_snapshot = owner.publish_execution_snapshot

    def stream(
        self,
        user_input: str,
        *,
        attachments: list[AttachmentRef] | None = None,
        references: list[QuotedTextReference] | None = None,
        user_event_id: str | None = None,
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        interaction_destination_id: str | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
        skill_selections: tuple[SkillSelection, ...] = (),
        skill_turn_snapshot: SkillTurnSnapshot | None = None,
        turn_context: str | None = None,
        model_override: ModelRuntimeConfig | None = None,
        request_source: dict[str, Any] | None = None,
        approval_mode_override: SessionApprovalModeState | None = None,
        input_buffer: RunInputBuffer | None = None,
    ) -> Iterator[ConversationEvent]:
        from ..steering.conversation import ConversationInputs

        inputs = (
            ConversationInputs(self.inputs, input_buffer, cancel_check)
            if input_buffer is not None
            else None
        )
        events = self._execute(
            user_input,
            attachments=attachments,
            references=references,
            user_event_id=user_event_id,
            channel=channel,
            surface=surface,
            interaction_destination_id=interaction_destination_id,
            run_id=run_id,
            cancel_check=inputs.check if inputs else cancel_check,
            skill_selections=skill_selections,
            skill_turn_snapshot=skill_turn_snapshot,
            turn_context=turn_context,
            model_override=model_override,
            request_source=request_source,
            approval_mode_override=approval_mode_override,
        )
        if inputs is None:
            yield from events
            return
        self.run.inputs = inputs
        try:
            yield from inputs.stream(events)
        finally:
            self.run.inputs = None

    def _execute(
        self,
        user_input: str,
        *,
        attachments: list[AttachmentRef] | None = None,
        references: list[QuotedTextReference] | None = None,
        user_event_id: str | None = None,
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        interaction_destination_id: str | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
        skill_selections: tuple[SkillSelection, ...] = (),
        skill_turn_snapshot: SkillTurnSnapshot | None = None,
        turn_context: str | None = None,
        model_override: ModelRuntimeConfig | None = None,
        request_source: dict[str, Any] | None = None,
        approval_mode_override: SessionApprovalModeState | None = None,
        trigger: SystemTriggerEvent | None = None,
        rewrite_plan: _RewritePlan | None = None,
        resume_target: ContinuationTarget | None = None,
        resume_inputs: tuple[UserInput, ...] = (),
        recovery_mode: Literal["automatic", "compact_then_resume"] = "automatic",
    ) -> Iterator[ConversationEvent]:
        """Execute a tool-enabled turn, preserving the source of its initiating event."""
        autonomous = trigger is not None and trigger.source_kind == "companionship"
        skill_enabled = trigger is None or autonomous
        with observe_run_phase(logger, self._run_latency_context, "history_reconcile"):
            self._session_model_history.reconcile(self._session)
        with observe_run_phase(logger, self._run_latency_context, "tool_transaction_repair"):
            self.results.repair_incomplete_model_tool_transactions()
        turn_attachments = list(attachments or [])
        requested_references = parse_quoted_text_references(references or [])
        self.pending.compaction_control = CompactionControl(mode=recovery_mode)
        self.run.channel = channel
        self.run.surface = surface
        self.run.destination = interaction_destination_id
        self.run.run_id = run_id
        self.run.turn_context = _compose_turn_context(turn_context, turn_attachments)
        self.run.approval = approval_mode_override
        tool_run_context: ToolRunContext | None = None
        turn_start_idx: int | None = None
        try:
            with observe_run_phase(logger, self._run_latency_context, "model_snapshot"):
                self.run.prompt_builder = self.run.snapshot_prompt_builder()
                self.run.model = self.run.capture_run_model_snapshot(model_override)
            persona_name = self._session.current_persona_name
            persona_id = self._session.current_persona_id
            model_snapshot = self.run.model_id()

            existing_user_event = None
            selection_history = None
            if resume_target is not None:
                # Recheck eligibility after loading outstanding receipts. A raw journal
                # prefix can still contain user text and tool evidence removed by an edit.
                active = self._session.active_events
                target = continuation_target(
                    active, resume_target.source_run_id, current_run_id=run_id
                )
                existing_user_event = target.user_event
                original = self._session.raw_event_by_id(existing_user_event.uuid)
                positions = [i for i, event in enumerate(active) if event.uuid == user_event_id]
                if (
                    target != resume_target
                    or len(positions) != 1
                    or active[positions[0]] is not existing_user_event
                    or original != existing_user_event
                ):
                    raise AgentError("恢复目标已变化，请刷新后继续最新任务")
                selection_history = active[: positions[0]]
            elif rewrite_plan is not None:
                selection_history = rewrite_plan.prefix_events
            elif self._session.pending_delivery_events:
                # Freeze the view before a pending share is adopted. Ordinary
                # appends can use the session's existing incremental projections.
                selection_history = self._session.active_events
            with observe_run_phase(logger, self._run_latency_context, "reference_validation"):
                turn_references = (
                    self._validate_references_for_session(
                        requested_references,
                        events=selection_history
                        if selection_history is not None
                        else self._session.active_events,
                    )
                    if requested_references
                    else []
                )
            # Freeze the pre-turn model view before committing the durable user event.  The
            # first request still receives ``new_user_input`` separately, so reading live
            # session history after the append would send the same query twice.
            with observe_run_phase(logger, self._run_latency_context, "history_snapshot"):
                if rewrite_plan is None:
                    self.inputs.apply_received_deliveries(before=user_event_id)
                prefix_identities = self._session_model_history.active_event_uuids
                prefix_history = (
                    history_before_rewrite(
                        self._session,
                        rewrite_plan.target_user_uuid,
                        rewrite_plan.prefix_events,
                        history=self._session_model_history,
                        cancel_check=cancel_check,
                    )
                    if rewrite_plan is not None
                    else self._session_model_history.snapshot()
                )
            with observe_run_phase(logger, self._run_latency_context, "prior_summary"):
                prefix_prior_summary = (
                    self.context.derive_prior_summary(prefix_history)
                    if selection_history is None
                    else self.context.derive_prior_summary_from_events(
                        selection_history, prefix_history
                    )
                )
            with observe_run_phase(logger, self._run_latency_context, "recall_boundary"):
                prefix_recall_boundary = (
                    self.context.derive_business_recall_boundary(selection_history)
                    if self._memory is not None
                    else None
                )
            with observe_run_phase(logger, self._run_latency_context, "skill_selection"):
                if skill_turn_snapshot is not None:
                    effective_skill_selections = self.skills.intent.normalize(skill_selections)
                    activated_ids = tuple(
                        item.record.id for item in skill_turn_snapshot.activations
                    )
                    selected_ids = tuple(item.id for item in effective_skill_selections)
                    if skill_turn_snapshot.activation_issues or activated_ids != selected_ids:
                        raise ValueError(
                            "skill_turn_snapshot_conflict: frozen Skill snapshot 与选择不一致。"
                        )
                elif trigger is not None:
                    effective_skill_selections = ()
                elif resume_target is not None:
                    # Continuation reuses durable caller intent; catalog changes must
                    # not infer additional explicit selections from the old text.
                    effective_skill_selections = self.skills.intent.normalize(skill_selections)
                else:
                    effective_skill_selections = self.skills.intent.resolve(
                        user_input,
                        skill_selections,
                        history_events=selection_history,
                    )
                if existing_user_event is not None:
                    existing_attachments = existing_user_event.payload.get("attachments", [])
                    requested_attachments = [item.to_dict() for item in turn_attachments]
                    existing_references = existing_user_event.payload.get("references", [])
                    requested_reference_dicts = quoted_text_references_to_dicts(turn_references)
                    if (
                        existing_user_event.payload.get("content", "") != user_input
                        or existing_attachments != requested_attachments
                        or existing_references != requested_reference_dicts
                        or existing_user_event.payload.get("request_source") != request_source
                    ):
                        raise ValueError("user_event_id_conflict: 相同消息标识不能对应不同内容。")
                    if (
                        self.skills.intent.persisted(existing_user_event)
                        != effective_skill_selections
                    ):
                        raise ValueError(
                            "user_event_id_conflict: 相同消息标识不能对应不同 Skill 选择。"
                        )
            user_event_appended = existing_user_event is not None
            with observe_run_phase(logger, self._run_latency_context, "skill_activation"):
                self.skills.begin(effective_skill_selections, skill_turn_snapshot, skill_enabled)
                first_turn_catalog_message = self.skills.skill_catalog_message()
            with observe_run_phase(logger, self._run_latency_context, "tool_evidence"):
                evidence_input = (
                    trigger.system_prompt_addendum
                    if trigger is not None and not autonomous
                    else user_input
                )
                tool_run_context = self.skills.make_tool_run_context(
                    evidence_input, events=selection_history
                )
            self.run.tool_context = tool_run_context
            tool_run_state = ToolRunState(self._tool_run_policy)
            self.run.tool_state = tool_run_state
            no_progress = ToolProgressTracker(self._tool_run_policy.no_progress_advisory_threshold)
            turn_start_idx = len(self._session.events)
            if self.run.inputs is not None:
                self.run.inputs.pump()
                receipt = self._session.original_event(user_event_id) if user_event_id else None
                if receipt is not None and receipt[1].type == "user_input_received":
                    turn_start_idx = receipt[0]

            def prepare_first_turn() -> Generator[ConversationEvent, None, list[dict[str, Any]]]:
                if trigger is not None and not autonomous:
                    return (
                        yield from self.context.assemble_stream(
                            trailing_user=trigger.system_prompt_addendum,
                            cancel_check=cancel_check,
                        )
                    )
                if existing_user_event is not None:
                    return (
                        yield from self.context.assemble_stream(
                            pre_user_context=(
                                [first_turn_catalog_message]
                                if first_turn_catalog_message is not None
                                else None
                            ),
                            turn_context=self.skills.skill_context_messages() or None,
                            cancel_check=cancel_check,
                        )
                    )
                return (
                    yield from self.context.build_openai_messages_first_turn_stream(
                        user_input,
                        attachments=turn_attachments,
                        references=turn_references,
                        history_override=prefix_history,
                        prior_summary_override=prefix_prior_summary,
                        recall_boundary_override=prefix_recall_boundary,
                        catalog_message_override=first_turn_catalog_message,
                        trigger=trigger,
                        cancel_check=cancel_check,
                    )
                )

            # Once execution accepts the turn, the query is durable before cancellation,
            # memory/context assembly, or provider-specific attachment rendering can fail.
            with observe_run_phase(logger, self._run_latency_context, "input_persistence"):
                if trigger is not None:
                    self.run.check_cancel(cancel_check)
                    self.skills.append_skill_catalog_state_event()
                    self.inputs.append_system_trigger_event(
                        source_kind=trigger.source_kind,
                        system_prompt_addendum=trigger.system_prompt_addendum,
                        output_visibility=trigger.output_visibility,
                        presentation=trigger.presentation,
                        event_metadata=trigger.event_metadata,
                    )
                elif self.run.inputs is not None and resume_target is None:
                    self.skills.append_skill_catalog_state_event()
                    first = self.run.inputs.apply(first_only=True)
                    if not first or first[0].message_id != user_event_id:
                        raise AgentError("initial human input is missing from its run")
                    appended_user_id = first[0].message_id
                    # Receipt polling can run during turn setup after the prefix was frozen.
                    # Include any prepared facts adopted alongside the first human input.
                    applied = self._session.events[-1]
                    if applied.type == "input_applied" and applied.payload.get(
                        "delivery_event_ids"
                    ):
                        items = self._session_model_history.snapshot()
                        prefix_history = items[
                            : next(
                                i for i, item in enumerate(items) if item.uuid == appended_user_id
                            )
                        ]
                    user_event_appended = True
                    self.skills.append_skill_context_events(appended_user_id)
                    self.pending.commit_user_input(
                        prefix_history, appended_user_id, prefix_identities=prefix_identities
                    )
                    if self._input_accepted_callback is not None:
                        self._input_accepted_callback()
                elif rewrite_plan is not None:
                    self.run.check_cancel(cancel_check)
                    appended_user_id = self.inputs.commit_edited_input(
                        rewrite_plan,
                        prefix_history,
                        user_input,
                        turn_attachments,
                        turn_references,
                        cancel_check=cancel_check,
                    )
                    user_event_appended = True
                    if self._input_accepted_callback is not None:
                        self._input_accepted_callback()
                elif not user_event_appended:
                    if self._input_accepted_callback is not None:
                        self.run.check_cancel(cancel_check)
                    catalog = self.skills.append_skill_catalog_state_event()
                    if catalog is not None:
                        prefix_identities = (*prefix_identities, catalog.uuid)
                    appended_user_id = self.inputs.append_user_event(
                        user_input,
                        attachments=turn_attachments,
                        references=turn_references,
                        event_id=user_event_id,
                        request_source=request_source,
                    )
                    user_event_appended = True
                    if self._input_accepted_callback is not None:
                        self._input_accepted_callback()
                    self.skills.append_skill_context_events(appended_user_id)
                    with observe_run_phase(logger, self._run_latency_context, "accepted_rollout"):
                        self.pending.commit_user_input(
                            prefix_history, appended_user_id, prefix_identities=prefix_identities
                        )
                elif self._input_accepted_callback is not None:
                    self._input_accepted_callback()
            if resume_inputs:
                assert self.run.inputs is not None
                self.run.inputs.resume(resume_inputs)
                self.inputs.adopt(resume_inputs, tool_run_context, cancel_check)
            if resume_target is not None:
                self.inputs.apply_received_deliveries()
            self.run.check_cancel(cancel_check)
            if self._session_file_inputs is not None and trigger is None:
                accepted_event_id = (
                    existing_user_event.uuid if existing_user_event else appended_user_id
                )
                self._session_file_inputs.prepare(
                    accepted_event_id if turn_attachments else None, cancel_check
                )
            yield from self.loop.drive(
                prepare_first_turn=prepare_first_turn,
                first_turn_prelude=self.skills.skill_activation_status_events,
                persona_name=persona_name,
                persona_id=persona_id,
                model_snapshot=model_snapshot,
                runtime=tool_run_state,
                context=tool_run_context,
                progress=no_progress,
                current_turn_start_idx=turn_start_idx,
                user_turn=trigger is None,
                cancel_check=cancel_check,
            )
        finally:
            try:
                if turn_start_idx is not None and (rewrite_plan is None or user_event_appended):
                    exc_info = sys.exc_info()
                    if self._run_usage_callback is not None:
                        self._run_usage_callback(self.loop.done(tool_run_state))
                    interrupted = exc_info[0] is not None
                    if interrupted:
                        self.on_interrupt(
                            user_input=user_input,
                            user_event_appended=user_event_appended,
                            persona_name=persona_name,
                            persona_id=persona_id,
                            model_snapshot=model_snapshot,
                            persist_empty_partial=_is_explicit_run_cancellation(exc_info[1]),
                            interruption_reason=_interruption_reason_code(exc_info[1]),
                        )
                    if not self._post_turn_external:
                        # Runtime owns observation when installed. Direct/CLI callers
                        # also retain failed-turn facts without triggering extraction.
                        self.observe_turn(turn_start_idx, defer_extraction=interrupted)
                        if not interrupted:
                            self.publish_execution_snapshot()
            finally:
                self._close()

    def edit_resend_latest(
        self,
        user_input: str,
        *,
        attachments: list[AttachmentRef] | None = None,
        references: list[QuotedTextReference] | None = None,
        expected_user_uuid: str | None = None,
        expected_user_content: str | None = None,
        expected_reference_fingerprint: str | None = None,
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
        skill_selections: tuple[SkillSelection, ...] = (),
    ) -> Iterator[ConversationEvent]:
        with serialized_session(self._session.session_id):
            if run_id and any(
                event.type == "turn_rewrite" and event.meta.get("run_id") == run_id
                for event in reversed(self._session.events)
            ):
                raise AgentError("此操作已有编辑记录，请刷新会话核对结果")
            self._session_model_history.reconcile(self._session)
            self.results.repair_incomplete_model_tool_transactions()
            plan = self.inputs.latest_active_user_rewrite_plan(
                expected_user_uuid=expected_user_uuid,
                expected_user_content=expected_user_content,
                expected_reference_fingerprint=expected_reference_fingerprint,
                delivery_checkpoint=self.inputs.received_delivery_checkpoint(run_id=run_id),
            )
        replacement_attachments = (
            plan.target_user_attachments if attachments is None else list(attachments)
        )
        replacement_references = (
            plan.target_user_references
            if references is None
            else self._validate_references_for_session(
                parse_quoted_text_references(references),
                events=plan.prefix_events,
            )
        )
        if not user_input.strip() and not replacement_attachments and not replacement_references:
            raise AgentError("编辑后的文字、附件和引用不能同时为空")

        yield from self._execute(
            user_input,
            attachments=replacement_attachments,
            references=replacement_references,
            channel=channel,
            surface=surface,
            run_id=run_id,
            cancel_check=cancel_check,
            skill_selections=skill_selections,
            rewrite_plan=plan,
        )

    def continue_after_tool_error(
        self,
        *,
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        run_id: str | None = None,
        source_run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
        recovery_mode: Literal["automatic", "compact_then_resume"] = "automatic",
        input_buffer: RunInputBuffer | None = None,
    ) -> Iterator[ConversationEvent]:
        target = continuation_target(
            self._session.active_events,
            source_run_id,
            current_run_id=run_id,
        )
        user = target.user_event
        outstanding: list[UserInput] = []
        if user.type == "user_input_received" or input_buffer is not None:
            from ..sessions.reading.reader import session_reader

            reader = session_reader(self._store)
            after = -1
            while page := reader.unapplied_inputs(
                self._session.session_id, target.source_run_id, after=after
            ):
                outstanding.extend(restore_user_input(event) for _, event in page)
                after = page[-1][0]
        from ..runtime.steering import RunInputBuffer
        from ..steering.conversation import ConversationInputs

        if outstanding and input_buffer is None:
            run_id = run_id or str(uuid4())
            input_buffer = RunInputBuffer(self._session.session_id, run_id)
        inputs = (
            ConversationInputs(self.inputs, input_buffer, cancel_check)
            if input_buffer is not None
            else None
        )
        events = self._execute(
            str(user.payload.get("content", "")),
            user_event_id=user.uuid,
            attachments=[
                AttachmentRef.from_dict(item) for item in user.payload.get("attachments", [])
            ],
            references=parse_quoted_text_references(user.payload.get("references", [])),
            skill_selections=self.skills.intent.persisted(user),
            request_source=user.payload.get("request_source"),
            channel=channel,
            surface=surface,
            run_id=run_id,
            cancel_check=inputs.check if inputs else cancel_check,
            resume_target=target,
            resume_inputs=tuple(outstanding),
            recovery_mode=recovery_mode,
        )
        if inputs is None:
            yield from events
            return
        self.run.inputs = inputs
        try:
            yield from inputs.stream(events)
        finally:
            self.run.inputs = None

    def continue_after_external_action(
        self,
        *,
        source_kind: str,
        system_prompt_addendum: str,
        presentation: Literal["conversation", "none"],
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        interaction_destination_id: str | None = None,
        event_metadata: dict[str, Any] | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[ConversationEvent]:
        yield from self.dispatch_tool_enabled_system_turn(
            source_kind=source_kind,
            system_prompt_addendum=system_prompt_addendum,
            presentation=presentation,
            channel=channel,
            surface=surface,
            interaction_destination_id=interaction_destination_id,
            event_metadata=event_metadata,
            run_id=run_id,
            cancel_check=cancel_check,
        )

    def dispatch_tool_enabled_system_turn(
        self,
        *,
        source_kind: str,
        system_prompt_addendum: str,
        presentation: Literal["conversation", "none"],
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        interaction_destination_id: str | None = None,
        event_metadata: dict[str, Any] | None = None,
        recall_query: str | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[ConversationEvent]:
        from ..runtime.inbox import SystemTriggerEvent

        trigger = SystemTriggerEvent(
            self._session.session_id,
            source_kind,
            system_prompt_addendum,
            presentation=presentation,
            tool_mode="normal",
            event_metadata=event_metadata or {},
            recall_query=recall_query,
        )
        yield from self._execute(
            "",
            trigger=trigger,
            channel=channel,
            surface=surface,
            interaction_destination_id=interaction_destination_id,
            run_id=run_id,
            cancel_check=cancel_check,
        )

    def dispatch_system_turn(
        self,
        *,
        source_kind: str,
        system_prompt_addendum: str,
        output_visibility: Literal["user", "memory_only"] = "user",
        presentation: Literal["conversation", "ambient", "none"] = "ambient",
        tool_mode: Literal["disabled", "normal"] = "disabled",
        channel: PromptChannel | None = None,
        surface: InteractionSurfaceId | None = None,
        interaction_destination_id: str | None = None,
        event_metadata: dict[str, Any] | None = None,
        recall_query: str | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[ConversationEvent]:
        if tool_mode == "normal":
            if output_visibility != "user":
                raise ValueError("tool-enabled system turns must be user-visible")
            if presentation == "ambient":
                raise ValueError("tool-enabled system turns require conversation or none")
            yield from self.dispatch_tool_enabled_system_turn(
                source_kind=source_kind,
                system_prompt_addendum=system_prompt_addendum,
                presentation=presentation,
                channel=channel,
                surface=surface,
                interaction_destination_id=interaction_destination_id,
                event_metadata=event_metadata,
                recall_query=recall_query,
                run_id=run_id,
                cancel_check=cancel_check,
            )
            return

        self.run.model = self.run.capture_run_model_snapshot()
        try:
            self.run.tool_context = self.skills.make_tool_run_context(system_prompt_addendum)
            yield from self.dispatch_system_turn_impl(
                source_kind=source_kind,
                system_prompt_addendum=system_prompt_addendum,
                output_visibility=output_visibility,
                presentation=presentation,
                event_metadata=event_metadata,
                run_id=run_id,
                cancel_check=cancel_check,
            )
            if not self._post_turn_external:
                self.publish_execution_snapshot()
        finally:
            self._close()

    def dispatch_system_turn_impl(
        self,
        *,
        source_kind: str,
        system_prompt_addendum: str,
        output_visibility: Literal["user", "memory_only"] = "user",
        presentation: Literal["conversation", "ambient", "none"] = "ambient",
        event_metadata: dict[str, Any] | None = None,
        run_id: str | None = None,
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[ConversationEvent]:
        """系统级触发轮入口（014 R-4.4）。

        外部（:class:`agent.runtime.AgentRuntime`）按 ``SystemTriggerEvent`` 转译
        后调本方法，让"非 user 事件"翻译成 conversation 能消费的输入——无需伪装成
        ``user_message``。

        Args:
            source_kind: 触发源 kind，落入 ``system_trigger.payload.source_kind``
                （如 ``"cron:bedtime"`` / ``"idle_reflection"``）。
            system_prompt_addendum: 追加到 system message 末尾的引导话
                （如"现在是约定的休息时间……"）。
            output_visibility: ``"user"`` = 与 :meth:`stream` 同形 yield 事件，
                上游订阅者（bridge push subscriber）能看到；``"memory_only"`` =
                silent turn，**不 yield**任何 ConversationEvent；LLM 输出文本写
                ``memory_observation`` 事件并自构 :class:`memory.ConversationFragment`
                喂 :meth:`memory.Memory.observe`，``session.messages`` 派生不含
                此文本（历史天然干净）。

        Yields:
            ``output_visibility="user"`` 时：:class:`TextDelta` 增量 +
            :class:`TurnDone`；``output_visibility="memory_only"`` 时：什么都不 yield。

        Note:
            本实现只承载 ``tool_mode="disabled"`` 路径；显式选择 ``normal`` 的
            user-visible system turn 会在外层复用普通对话工具循环。
        """
        self.run.run_id = run_id
        self.run.check_cancel(cancel_check)
        persona_name = self._session.current_persona_name
        persona_id = self._session.current_persona_id
        model_snapshot = self.run.model_id()

        if self.run.model is not None:
            self.run.model.phase.visible = output_visibility == "user"
        # 1. 落 system_trigger marker。通常不参与 messages 派生；修复前缺少
        # todo_reminder 固定事件的 IM 历史会据此合成已投递状态裁决。
        self.inputs.append_system_trigger_event(
            source_kind=source_kind,
            system_prompt_addendum=system_prompt_addendum,
            output_visibility=output_visibility,
            presentation=presentation,
            event_metadata=event_metadata,
        )

        # 2. 跑 LLM stream（注入引导话作 trailing user，021：role=user 才是 turn 切换信号）
        if output_visibility == "user":
            openai_messages = yield from self.context.assemble_stream(
                trailing_user=system_prompt_addendum,
                tool_specs=None,
                cancel_check=cancel_check,
            )
        else:
            openai_messages = self.context.assemble(
                trailing_user=system_prompt_addendum,
                tool_specs=None,
                cancel_check=cancel_check,
            )
        openai_messages = self.pending.prepare_history(
            openai_messages,
            tools=None,
            settings={},
        )
        turn_done: LLMTurnDone | None = None
        for ev in self.sampling.stream(
            openai_messages,
            tools=None,
            trace_call_kind=f"system_turn:{source_kind}",
            cancel_check=cancel_check,
            recovery_builder=lambda: self.context.assemble_stream(
                trailing_user=system_prompt_addendum,
                tool_specs=None,
                cancel_check=cancel_check,
            ),
        ):
            self.run.check_cancel(cancel_check)
            if isinstance(
                ev,
                (
                    ContextCompactionStatus,
                    AssistantMessageStart,
                    AssistantMessageEnd,
                    AssistantMessageReset,
                    AssistantMessagePhase,
                    AssistantMessageMetadata,
                    AssistantImage,
                    AssistantImageStart,
                    AssistantPhaseStatus,
                ),
            ):
                if output_visibility == "user":
                    yield ev
            elif isinstance(ev, LLMTextDelta):
                if output_visibility == "user":
                    yield self.output.phase_text_delta(ev)
            elif isinstance(ev, LLMRetryScheduled):
                if output_visibility == "user":
                    yield ModelResponseStatus(
                        phase="retrying", attempt=ev.attempt, max_attempts=ev.max_attempts
                    )
            elif isinstance(ev, LLMTurnDone):
                self.usage.consume_usage(ev)
                turn_done = ev
            # silent / system 触发轮不开 tool，不处理 LLMToolCallDelta

        full_text = self.output.response_text

        # 3. 按 visibility 分支落事件
        if output_visibility == "user":
            assistant_event = self.output.append_assistant_event(
                full_text,
                partial=False,
                persona_name=persona_name,
                persona_id=persona_id,
                model=model_snapshot,
            )
            if turn_done is not None and turn_done.reasoning_state is not None:
                self.output.append_provider_reasoning_event(turn_done.reasoning_state)
            self.output.append_completed_provider_assistant(
                turn_done,
                text=full_text,
                event=assistant_event,
            )
            if turn_done is not None:
                self._session_model_history.note_provider_request()
            yield TurnDone(stop_reason="end_turn", total_tool_calls=0)
            return

        # output_visibility == "memory_only"：silent turn
        # - 落 memory_observation event（marker，不参与 messages 派生）
        # - 自构 ConversationFragment 喂 memory.observe（speaker="agent"，1 utterance）
        # - 不 yield TurnDone，对上游完全不可见
        obs_uuid = str(uuid4())
        now = datetime.now(UTC)
        self.inputs.append_memory_observation_event(
            uuid=obs_uuid,
            ts=now,
            text=full_text,
            source_kind=source_kind,
            persona_id=persona_id or "",
        )
        self.output.append_completed_provider_assistant(
            turn_done,
            text=full_text,
            event=None,
            timestamp=now,
        )
        if turn_done is not None:
            self._session_model_history.note_provider_request()
        if self._memory is not None and full_text:
            fragment = ConversationFragment(
                session_id=self._session.session_id,
                session_creation_identity=self._session.created_at.isoformat(),
                utterances=[
                    Utterance(
                        speaker="agent",
                        text=full_text,
                        ts=now,
                        source_ref=f"{self._session.session_id}#{obs_uuid}",
                    )
                ],
                persona_id=persona_id or "",
            )
            try:
                self._memory.observe(fragment)
            except Exception:
                import logging

                logging.getLogger(__name__).warning("silent turn observe 失败", exc_info=True)

    def observe_turn(self, start_idx: int, *, defer_extraction: bool = False) -> None:
        """投影本轮素材；失败轮仅持久化延后，不立即调用模型抽取。

        memory 未注入则跳过。投影 / 入队都不应影响对话主流程，出错只吞掉
        （抽取是旁路；observe 本身是非阻塞入队）。
        """
        if self._memory is None:
            return
        from ..memory_feed import project_post_turn_observation

        try:
            fragment = project_post_turn_observation(
                self._session,
                turn_start_idx=start_idx,
                persona_id=self._session.current_persona_id or "",
            )
            if defer_extraction:
                fragment = replace(fragment, defer_extraction=True)
            self._memory.observe(fragment)
        except Exception:
            import logging

            logging.getLogger(__name__).warning("observe 本轮对话失败", exc_info=True)

    def on_interrupt(
        self,
        *,
        user_input: str,
        user_event_appended: bool,
        persona_name: str,
        persona_id: str | None,
        model_snapshot: str,
        persist_empty_partial: bool = False,
        interruption_reason: str | None = None,
    ) -> None:
        """被异常 / KeyboardInterrupt 中断时的落盘策略。

        - 第一轮 LLM 还没出任何内容（``not user_event_appended`` 且 buffer 全空）：
          完全不落盘——下次重试干净（与 001 起的语义一致）
        - user event 已落盘且属于用户明确停止时，即使当前还没有文本，也落一个
          ``partial=True`` 的 assistant_event，使 UI 能在刷新后恢复“已停止回答”
          的终态；普通异常仍保持既有 ``user_message + run_error`` 契约
        - 已有文本时把当前轮累积内容落为 partial；已成功完成的前几轮 tool 调用
          事件不受影响
        """
        text = self.output.interrupted_text()
        if text is not None and (text or (persist_empty_partial and user_event_appended)):
            if not user_event_appended:
                self.inputs.append_user_event(user_input)
            self.output.append_assistant_event(
                text,
                partial=True,
                persona_name=persona_name,
                persona_id=persona_id,
                model=model_snapshot,
                interruption_reason=interruption_reason,
            )
        if persist_empty_partial and self.run.run_id:
            self.results.append_turn_aborted_history_fact(
                run_id=self.run.run_id,
                reason_code=interruption_reason or "explicit_request",
                result_origin="runtime_cancellation",
            )

    def _close(self) -> None:
        self.pending.discard()
        self.run.tool_state = None
        try:
            self.run.release_model()
        finally:
            if self.run.tool_context is not None:
                self.run.tool_context.close_commands("run_finished")
                self.run.tool_context = None
