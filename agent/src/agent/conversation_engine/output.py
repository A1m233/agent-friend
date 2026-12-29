"""Track provider items, partial output and their durable message identities."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from llm_providers.assistant_content import content_metadata
from llm_providers.image_output import LLMImageResult, LLMImageStart
from llm_providers.stream_events import PhaseOrigin

from llm_providers import (
    LLMAssistantItemDone,
    LLMAssistantItemStart,
    LLMRetryScheduled,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ProviderAssistantTurn,
    ProviderReasoningState,
)

from ..assistant_phase import PhaseRun, normalize_phase
from ..conversation_events import (
    AssistantImage,
    AssistantImageStart,
    AssistantMessageEnd,
    AssistantMessageMetadata,
    AssistantMessagePhase,
    AssistantMessageReset,
    AssistantMessageStart,
    AssistantPhaseStatus,
    TextDelta,
)
from ..sessions import (
    Event,
)
from ..sessions.mutations import append_to_session
from .output_commit import OutputCommit
from .run import _interruption_reason_code

if TYPE_CHECKING:
    from ..conversation import Conversation
    from .run import RunScope
    from .usage import Usage


class AssistantOutput:
    def __init__(self, owner: Conversation, run: RunScope, usage: Usage) -> None:
        self.run = run
        self.usage = usage
        self._commit = OutputCommit(owner)
        self._generated_image_store = owner._generated_image_store
        self._session = owner._session
        self._store = owner._store
        self._response: PhaseRun | None = None
        self._settled = False

    def prepare_response(self) -> None:
        # Select before sampling checks whether the previous image batch
        # permits an empty continuation. New input needs its own response.
        if self.run.model and self.run.inputs and self.run.inputs.segment_id:
            self.run.model.phase.select_segment(self.run.inputs.segment_id)
        # Cancellation during request preparation cannot borrow the last reply.
        self._response = None
        self._settled = False

    @property
    def response_text(self) -> str:
        return self._response.arrival_text if self._response is not None else ""

    def settle_response(self) -> None:
        self._settled = True

    def interrupted_text(self) -> str | None:
        """None suppresses a second commit. Empty text may still mark an explicit stop."""
        if self._settled:
            return None
        return self.response_text

    def append_assistant_event(
        self,
        content: str,
        *,
        partial: bool,
        persona_name: str,
        persona_id: str | None,
        model: str,
        interruption_reason: str | None = None,
    ) -> Event:
        state = self.run.model.phase if self.run.model else None
        items = state.ordered_text() if state and content == state.arrival_text else []
        if items:
            assert state is not None
            first: Event | None = None
            for item in items:
                if item.persisted:
                    continue
                event = self.append_assistant_item_event(
                    item.text,
                    partial=partial,
                    persona_name=persona_name,
                    persona_id=persona_id,
                    model=model,
                    interruption_reason=interruption_reason,
                    message_id=item.message_id,
                    phase=item.phase,
                    phase_origin=item.phase_origin,
                    content_parts=content_metadata(item.content_parts),
                    item_index=state.response_offset + item.index
                    if item.source_id is not None
                    else None,
                )
                item.persisted = True
                if first is None:
                    first = event
            if first is not None:
                return first
            # A cancellation after commit must not append the same items twice.
            return next(ev for ev in self._session.events if ev.uuid == items[0].message_id)
        return self.append_assistant_item_event(
            content,
            partial=partial,
            persona_name=persona_name,
            persona_id=persona_id,
            model=model,
            interruption_reason=interruption_reason,
        )

    def append_assistant_item_event(
        self,
        content: str,
        *,
        partial: bool,
        persona_name: str,
        persona_id: str | None,
        model: str,
        interruption_reason: str | None = None,
        message_id: str | None = None,
        phase: Literal["commentary", "final_answer", "unknown"] = "unknown",
        phase_origin: PhaseOrigin | None = None,
        content_parts: list[dict[str, Any]] | None = None,
        item_index: int | None = None,
        image: AssistantImage | None = None,
        command_progress: bool = False,
    ) -> Event:
        meta: dict[str, Any] = self.run.event_meta(
            {
                "persona": persona_name,
                "model": model,
                "reasoning_preset": self.run.model_config().reasoning_preset,
            }
        )
        if persona_id is not None:
            meta["persona_id"] = persona_id
        self.usage.attach_once(meta)
        if self.run.tool_state is not None:
            meta["tool_run"] = self.run.tool_state.diagnostics()
        payload: dict[str, Any] = {"content": content, "partial": partial, "phase": phase}
        if command_progress:
            payload["command_progress"] = True
        if phase_origin is not None:
            payload["phase_origin"] = phase_origin
        if item_index is not None:
            payload["item_index"] = item_index
        if image is not None:
            payload["generated_image"] = {"error_code": image.error_code}
            payload["attachments"] = [ref.to_dict() for ref in image.images]
        if content_parts:
            payload["content_parts"] = content_parts
        if partial and interruption_reason:
            payload["interruption_reason"] = interruption_reason
        event = Event(
            type="assistant_message",
            uuid=message_id or str(uuid4()),
            ts=datetime.now(UTC),
            payload=payload,
            meta=meta,
        )
        append_to_session(self._store, self._session, event)
        return event

    def publish_assistant_phase(self, state: PhaseRun) -> AssistantPhaseStatus:
        state.run_id = self.run.run_id or state.run_id
        status = AssistantPhaseStatus(state.run_id, state.mode, state.validation)
        event = Event(
            type="assistant_phase",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={"mode": state.mode, "validation": state.validation},
            meta=self.run.event_meta({"run_id": state.run_id}),
        )
        if state.visible:
            append_to_session(self._store, self._session, event)
        state.published = True
        return status

    @staticmethod
    def phase_text_delta(event: LLMTextDelta) -> TextDelta:
        return TextDelta(
            text=event.text,
            message_id=event.item_id,
            phase=normalize_phase(event.phase),
            item_index=event.output_index,
        )

    def assistant_event_ids(self) -> dict[str, str]:
        return self.run.model.phase.event_ids() if self.run.model else {}

    def track_assistant_stream(
        self,
        stream: Iterator[Any],
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[Any]:
        """Keep all entrypoints on one identity/persistence/validation path."""
        snapshot = self.run.model
        if snapshot is None:
            yield from stream
            return
        state = snapshot.phase
        state.begin_response()
        self._response = state
        if not state.published:
            yield self.publish_assistant_phase(state)
        try:
            for event in stream:
                self.run.check_cancel(cancel_check)
                if isinstance(event, LLMImageStart):
                    state.start(LLMAssistantItemStart(event.item_id, event.output_index))
                    item = state.items[event.item_id]
                    item.is_image = True
                    yield AssistantImageStart(item.message_id, state.response_offset + item.index)
                elif isinstance(event, LLMImageResult):
                    if event.item_id not in state.items:
                        state.start(LLMAssistantItemStart(event.item_id, event.output_index))
                    item = state.items[event.item_id]
                    item.is_image = True
                    if not item.persisted:
                        from ..generated_images import save_generated_image

                        item.text, refs, error = save_generated_image(
                            event, self._generated_image_store, item.message_id
                        )
                        item.done = True
                        image = AssistantImage(
                            item.message_id, state.response_offset + item.index, refs, error
                        )
                        self.append_assistant_item_event(
                            item.text,
                            partial=False,
                            persona_name=self._session.current_persona_name,
                            persona_id=self._session.current_persona_id,
                            model=self.run.model_id(),
                            message_id=item.message_id,
                            item_index=image.item_index,
                            image=image,
                        )
                        item.persisted = True
                        yield image
                elif isinstance(event, LLMAssistantItemStart):
                    state.start(event)
                elif isinstance(event, LLMAssistantItemDone):
                    item = state.items[event.item_id]
                    phase = normalize_phase(event.phase)
                    if item.update_phase(phase) and item.text:
                        yield AssistantMessagePhase(item.message_id, phase)
                    item.done = True
                    if item.text:
                        yield AssistantMessageEnd(item.message_id)
                elif isinstance(event, LLMTextDelta):
                    item, first = state.text(replace(event, text=""))
                    if first and event.text:
                        yield AssistantMessageStart(
                            item.message_id, item.phase, state.response_offset + item.index
                        )
                    self.run.check_cancel(cancel_check)
                    state.text(event)
                    yield replace(
                        event,
                        item_id=item.message_id,
                        output_index=state.response_offset + item.index,
                        phase=None if item.phase == "unknown" else item.phase,
                    )
                elif isinstance(event, LLMRetryScheduled):
                    self.run.discard_response()
                    uncommitted = tuple(
                        item.message_id for item in state.ordered_text() if not item.persisted
                    )
                    # Reset is observable. A caller may cancel or close the stream
                    # here and never request the subsequent retry status.
                    state.begin_response()
                    if uncommitted:
                        yield AssistantMessageReset(uncommitted)
                    yield event
                elif isinstance(event, LLMTurnDone):
                    for item in state.reconcile_phases(event):
                        if item.text:
                            yield AssistantMessagePhase(item.message_id, item.phase)
                    for item in state.ordered_text():
                        if item.content_parts:
                            yield AssistantMessageMetadata(
                                item.message_id, content_metadata(item.content_parts)
                            )
                    state.finish(event)
                    for item in state.ordered_text():
                        if not item.done:
                            yield AssistantMessageEnd(item.message_id)
                    yield (
                        replace(
                            event,
                            assistant_turn=replace(
                                event.assistant_turn,
                                text_items=state.provider_items(),
                            ),
                        )
                        if event.assistant_turn is not None
                        else event
                    )
                    yield self.publish_assistant_phase(state)
                else:
                    if isinstance(event, LLMToolCallDelta):
                        state.tool_seen = True
                    yield event
        except BaseException as exc:
            self.run.discard_response()
            for item in state.items.values():
                if item.is_image and not item.persisted:
                    from ..generated_images import save_generated_image

                    item.text, refs, error = save_generated_image(
                        LLMImageResult(item.source_id or "", item.index, b"", "image_interrupted"),
                        self._generated_image_store,
                        item.message_id,
                    )
                    self.append_assistant_item_event(
                        item.text,
                        partial=False,
                        persona_name=self._session.current_persona_name,
                        persona_id=self._session.current_persona_id,
                        model=self.run.model_id(),
                        message_id=item.message_id,
                        item_index=state.response_offset + item.index,
                        image=AssistantImage(
                            item.message_id, state.response_offset + item.index, refs, error
                        ),
                    )
                    item.persisted = True
            if state.visible and any(not item.persisted for item in state.ordered_text()):
                self.append_assistant_event(
                    state.arrival_text,
                    partial=True,
                    persona_name=self._session.current_persona_name,
                    persona_id=self._session.current_persona_id,
                    model=self.run.model_id(),
                    interruption_reason=_interruption_reason_code(exc),
                )
            raise
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

    def append_provider_reasoning_event(self, state: ProviderReasoningState) -> None:
        event = Event(
            type="provider_reasoning_state",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload=state.to_event_payload(),
            meta=self.run.event_meta(
                {
                    "model": self.run.model_id(),
                    "reasoning_preset": self.run.model_config().reasoning_preset,
                }
            ),
        )
        append_to_session(self._store, self._session, event)

    def publish_interrupted_response(self) -> None:
        """Reuse cold projection for a partial reply, leaving any request candidate private."""
        with self._commit.stage("assistant_interrupted") as history:
            history.reconcile(self._session)

    def append_completed_provider_assistant(
        self,
        turn_done: LLMTurnDone | None,
        *,
        text: str,
        event: Event | None,
        timestamp: datetime | None = None,
        turn_terminal: bool = True,
        count_request: bool = False,
    ) -> None:
        assistant = (
            turn_done.assistant_turn
            if turn_done is not None and turn_done.assistant_turn is not None
            else ProviderAssistantTurn(
                content=text or None,
                reasoning_state=(turn_done.reasoning_state if turn_done is not None else None),
                text_items=(self.run.model.phase.provider_items() if self.run.model else ()),
            )
        )
        self.publish_assistant(
            assistant,
            event=event,
            timestamp=timestamp,
            turn_terminal=turn_terminal,
            count_request=count_request,
        )

    def publish_assistant(
        self,
        assistant: ProviderAssistantTurn,
        tool_event_uuids: tuple[str, ...] = (),
        *,
        event: Event | None,
        turn_terminal: bool,
        timestamp: datetime | None = None,
        count_request: bool = False,
        delivery_checkpoint: Event | None = None,
    ) -> None:
        """Publish a complete response group before its first tool may run."""
        has_tools = bool(assistant.tool_calls or tool_event_uuids)
        with self._commit.stage(
            "tool_call_received" if has_tools else "assistant_completed",
            terminal=turn_terminal and not has_tools,
        ) as history:
            if count_request:
                history.note_provider_request()
            history.append_provider_assistant(
                assistant,
                timestamp=event.ts if event is not None else timestamp or datetime.now(UTC),
                event_uuid=event.uuid if event is not None else None,
                item_event_uuids=self.assistant_event_ids(),
                tool_event_uuids=tool_event_uuids,
                run_id=self.run.event_meta().get("run_id"),
            )
            if delivery_checkpoint is not None:
                # Deliveries received during the request follow this reply. Do
                # not reconcile the live cursor before the terminal is durable.
                history.note_active_events(self._session)
                append_to_session(self._store, self._session, delivery_checkpoint)
                history.reconcile(self._session)
                logging.getLogger("agent.conversation").info(
                    "delivery_applied session_id=%s run_id=%s event_ids=%s",
                    self._session.session_id,
                    self.run.run_id,
                    delivery_checkpoint.payload["delivery_event_ids"],
                )
        # Accepting input (including the first text delta) is too early. Both
        # text and tool proposals must have passed the durable output boundary.
        if self.run.responses_run is not None:
            self.run.responses_run.commit()
