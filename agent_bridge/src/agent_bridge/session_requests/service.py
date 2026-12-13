"""One submission path for desktop and scheduled inputs."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import ExitStack, nullcontext
from dataclasses import asdict, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from agent.conversation_events import ConversationEvent
from agent.errors import AgentError
from agent.message_references import QuotedTextReference
from agent.message_references.validation import validate_reference_sources
from agent.paths import session_requests_db_path
from agent.runtime import (
    ConsumerAbandonPolicy,
    RunHandle,
    RunPriority,
    RunStatus,
    UserEvent,
)
from agent.runtime.models import RunOutcome, RunRequest, RunTerminal
from agent.runtime.steering import InputNotConfirmed, RunControl, RunInputBuffer
from agent.session_requests import RequestOptions, SessionRequestStore
from agent.session_requests.errors import InputTargetChanged, SessionRequestError
from agent.session_requests.target import DesktopInputTarget, require_creation
from agent.session_requests.user_input import InputReceipt, UserInput
from agent.sessions import SessionNotFoundError
from agent.sessions.events import Event, run_terminal_event
from agent.sessions.input_receipts import InputAlreadyReceivedError, confirmed_input_event
from agent.sessions.reading import InputRead
from agent.sessions.steering import received_user_input
from agent.skills import SkillSelection, SkillTurnSnapshot
from agent.system_prompt.surfaces import DESKTOP_CHAT_SURFACE, InteractionSurfaceId
from fastapi import HTTPException

from agent import AttachmentRef, Conversation

from ..attachment_inputs import (
    AttachmentInput,
    DraftAttachmentInput,
    ExistingAttachmentInput,
    prepare_attachment_input,
    prepare_run_attachment_input,
)
from ..errors import map_exception
from ..session_turns import SessionTurnCoordinator
from .human import (
    HumanRunNotifications,
    OutputListener,
    TerminalListener,
    read_input_fact,
    receipt_for,
    verified_receipt,
)

if TYPE_CHECKING:
    from ..assembly import BridgeRuntime
    from ..session_bridge import PersistentBootstrap

logger = logging.getLogger(__name__)


class SessionRequestService:
    def __init__(self, runtime: BridgeRuntime) -> None:
        self.runtime = runtime
        self.store = SessionRequestStore(
            runtime.settings.session_requests_db
            or session_requests_db_path(runtime.settings.sessions_dir.parent)
        )
        self._lock = threading.RLock()
        self._handles: dict[str, RunHandle] = {}
        self.human_events = HumanRunNotifications()
        self._input_admission = SessionTurnCoordinator()
        self.store.recover(self._terminal)
        if runtime.agent_runtime is not None:
            runtime.agent_runtime.add_run_observer(self.store.observe)
            runtime.agent_runtime.add_terminal_observer(self._finished)

    def add_output_listener(self, callback: OutputListener) -> None:
        self.human_events.outputs.append(callback)

    def add_terminal_listener(self, callback: TerminalListener) -> None:
        self.human_events.terminals.append(callback)

    def _input_event(self, session_id: str, message_id: str) -> Event | None:
        return read_input_fact(
            lambda: confirmed_input_event(
                self.runtime.persistent_store,
                session_id,
                lambda read: read.event(message_id, active=False),
            )
        )

    def lookup_human_input(self, session_id: str, message_id: str) -> InputReceipt | None:
        event = self._input_event(session_id, message_id)
        return (
            receipt_for(session_id, event)
            if event and event.type == "user_input_received"
            else None
        )

    def _source_event(self, session_id: str, source_key: str) -> Event | None:
        return read_input_fact(
            lambda: confirmed_input_event(
                self.runtime.persistent_store,
                session_id,
                lambda read: read.received_input_by_source(source_key),
            )
        )

    def _target_input_event(
        self, session_id: str, message: UserInput, target: DesktopInputTarget
    ) -> Event | None:
        expected = target.created_at
        if expected is None:
            try:
                expected = self.store.input_creation(
                    session_id, message.message_id, message.fingerprint
                )
            except sqlite3.Error as exc:
                raise InputNotConfirmed("input_creation_not_confirmed") from exc

        def lookup(read: InputRead) -> Event | None:
            if expected is None:
                # A new draft cannot claim a pre-existing session.
                raise InputTargetChanged()
            require_creation(read, session_id, expected)
            return read.event(message.message_id, active=False)

        def check() -> Event | None:
            try:
                return confirmed_input_event(self.runtime.persistent_store, session_id, lookup)
            except SessionNotFoundError:
                if target.created_at is not None:
                    raise InputTargetChanged() from None
                if expected is not None:
                    # A previous creation may have failed before its receipt or been deleted.
                    raise InputNotConfirmed("input_creation_not_confirmed") from None
                return None

        return read_input_fact(check)

    def lookup_target_input(
        self, session_id: str, message_id: str, text: str, target: DesktopInputTarget
    ) -> InputReceipt | None:
        message = UserInput(
            message_id, text, source={"desktop_input": target.request}, surface=DESKTOP_CHAT_SURFACE
        )
        event = self._target_input_event(session_id, message, target)
        return verified_receipt(session_id, event, message) if event is not None else None

    def lookup_human_source(self, session_id: str, source_key: str) -> InputReceipt | None:
        event = self._source_event(session_id, source_key)
        return receipt_for(session_id, event) if event else None

    def receive_human(
        self,
        *,
        boot: PersistentBootstrap,
        run_id: str,
        user_event_id: str,
        options: RequestOptions | None = None,
        source: dict[str, Any] | None = None,
        references: tuple[QuotedTextReference, ...] = (),
        skills: tuple[SkillSelection, ...] = (),
        skill_snapshot: SkillTurnSnapshot | None = None,
        allow_create: bool = False,
        surface: InteractionSurfaceId | None = None,
        interaction_destination_id: str | None = None,
        turn_context: str | None = None,
        latency_started_ms: int | None = None,
        draft_attachments: tuple[DraftAttachmentInput, ...] = (),
        target: DesktopInputTarget | None = None,
    ) -> InputReceipt:
        """Return only the owner's durable acknowledgement. Never wait under the admission lock."""
        runtime = self.runtime
        agent_runtime = runtime.agent_runtime
        if agent_runtime is None:
            raise HTTPException(503, detail="runtime unavailable")
        options = options or RequestOptions()
        if draft_attachments and options.attachments:
            raise ValueError("mixed_input_attachment_modes")
        sid = boot.thread_id
        surface = surface or DESKTOP_CHAT_SURFACE
        source = dict(source or {})
        if target is not None:
            source["desktop_input"] = target.request
        if draft_attachments:
            # Keep stable request identity even after the temporary draft leases expire.
            identity = json.dumps([(d.draft_id, d.kind) for d in draft_attachments])
            source["attachment_request_hash"] = hashlib.sha256(identity.encode()).hexdigest()
        message = UserInput(
            user_event_id,
            boot.new_user_input,
            options.attachments,
            references,
            skills,
            source,
            surface,
            interaction_destination_id,
            turn_context,
        )

        def existing_event() -> Event | None:
            if target is not None:
                return self._target_input_event(sid, message, target)
            return self._input_event(sid, user_event_id)

        with ExitStack() as preparing, self._input_admission.hold(sid):
            existing = existing_event()
            if existing is not None:
                if draft_attachments:
                    # Reconstruct only from the confirmed receipt. No access to expired drafts.
                    message = replace(
                        message,
                        attachments=tuple(
                            AttachmentRef.from_dict(item)
                            for item in existing.payload.get("attachments", ())
                        ),
                    )
                return verified_receipt(sid, existing, message)
            for key in source.get("platform_message_keys", ()):
                source_event = self._source_event(sid, key)
                if source_event is not None:
                    return verified_receipt(sid, source_event, message)
            if not allow_create or read_input_fact(
                lambda: runtime.persistent_session_manager.exists(sid)
            ):
                read_input_fact(lambda: self.validate_target(sid))
            if references:
                ids = tuple(
                    event_id
                    for ref in references
                    if ref.source.kind == "session_message"
                    for event_id in (ref.source.message_event_uuid, ref.source.text_block_id)
                    if event_id
                )
                events = read_input_fact(
                    lambda: runtime.persistent_session_manager.reader.events_by_id(sid, ids)
                )
                try:
                    references = tuple(validate_reference_sources(references, events or {}))
                except AgentError as exc:
                    raise SessionRequestError("invalid_message_reference", str(exc)) from exc
                message = replace(message, references=references)
            if draft_attachments or options.attachments:
                from ..session_bridge import SessionBridge

                entries: list[AttachmentInput] = [*draft_attachments]
                entries.extend(ExistingAttachmentInput(item) for item in options.attachments)
                with (
                    runtime.attachment_store.reference_guard
                    if runtime.attachment_store
                    else nullcontext()
                ):
                    plan = prepare_attachment_input(
                        entries,
                        model_id=SessionBridge(runtime).persistent_model(
                            sid, default=boot.default_model
                        ),
                        store=runtime.attachment_store,
                        capability_resolver=runtime.attachment_capabilities,
                        session_files_available=runtime.session_files_available,
                    )
                    options = replace(
                        options, attachments=tuple(preparing.enter_context(plan.publishing()))
                    )
                    message = replace(message, attachments=options.attachments)
            new_target = target is not None and target.created_at is None
            expected = target.created_at if target else None
            ticket = None if new_target else agent_runtime.offer_user_input(sid, message)
            if ticket is None:
                # The previous owner can flush a receipt and retire while admission validates
                # attachments. Consult its journal again before scheduling a successor.
                existing = existing_event()
                if existing is not None:
                    return verified_receipt(sid, existing, message)
                if (
                    agent_runtime.get_run_snapshot(run_id) is not None
                    or self.store.get(run_id) is not None
                    or read_input_fact(
                        lambda: runtime.persistent_session_manager.reader.input_run_exists(
                            sid, run_id
                        )
                    )
                ):
                    run_id = uuid4().hex
                buffer = RunInputBuffer(sid, run_id)
                if new_target:
                    try:
                        expected = self.store.claim_input_creation(
                            sid, user_event_id, message.fingerprint
                        )
                    except sqlite3.Error as exc:
                        raise InputNotConfirmed("input_creation_not_confirmed") from exc
                    if expected is None:
                        raise InputNotConfirmed("input_creation_not_confirmed")
                ticket = buffer.offer(message)
                assert ticket is not None
                if message.attachments:
                    ticket.release_after_publication(preparing.pop_all().close)
                try:
                    handle = self._start_execution(
                        boot=boot,
                        run_id=run_id,
                        user_event_id=user_event_id,
                        options=options,
                        references=references,
                        skills=skills,
                        skill_snapshot=skill_snapshot,
                        allow_create=allow_create,
                        latency_started_ms=latency_started_ms,
                        human=message,
                        input_buffer=buffer,
                        input_target=target,
                        expected_created_at=expected,
                    )
                    self.human_events.follow(handle, consume=True)
                except BaseException:
                    buffer.close("runtime_submit_failed")
                    raise
            elif message.attachments:
                ticket.release_after_publication(preparing.pop_all().close)
        try:
            return ticket.wait()
        except (InputNotConfirmed, AgentError, OSError) as exc:
            # A failing index refresh or cancellation can race the successful JSONL append.
            # A retry must recover that receipt, never enqueue a second execution.
            existing = existing_event()
            if existing is not None:
                return verified_receipt(sid, existing, message)
            raise InputNotConfirmed("input_receipt_not_confirmed") from exc

    def _terminal(self, session_id: str, run_id: str) -> tuple[str, str] | None:
        try:
            event = self.runtime.persistent_session_manager.reader.latest(
                session_id, "run_terminal", run_id=run_id, active=False
            )
        except SessionNotFoundError:
            return None
        if event is not None:
            return str(event.payload.get("status", "interrupted")), str(
                event.payload.get("reason_code", "")
            )
        return None

    def _finished(self, snapshot: Any) -> None:
        # Never take admission lock from the scheduler's callback thread.
        self._handles.pop(snapshot.run_id, None)

    def terminal_receipt(self, run_id: str) -> tuple[str, str] | None:
        receipt = self.store.get(run_id)
        if receipt and receipt["status"] == "terminal":
            return str(receipt["outcome"]), str(receipt["reason_code"])
        return None

    def validate_target(self, session_id: str) -> None:
        manager = self.runtime.persistent_session_manager
        try:
            if not manager.exists(session_id):
                raise SessionNotFoundError(f"会话不存在: {session_id}")
            # A ready execution state already validated the journal under its
            # retained writer lease. Actual bind rechecks source ownership;
            # admission need not rebuild the full business history as well.
            if manager.preparation_status(session_id) != "ready":
                with manager.reader.input_snapshot(session_id):
                    pass  # Validated index certificate; no full business hydration.
        except SessionNotFoundError as exc:
            raise SessionRequestError(
                "target_session_missing", "目标会话已不存在，请选择其它会话。"
            ) from exc
        if manager.is_archived(session_id):
            raise SessionRequestError(
                "target_session_archived", "目标会话已归档，请先取消归档再恢复任务。"
            )
        if manager.is_inner(session_id):
            raise SessionRequestError(
                "target_session_read_only", "内心活动会话只读，不能作为用户请求或定时任务目标。"
            )

    def submit(
        self,
        *,
        boot: PersistentBootstrap,
        run_id: str,
        user_event_id: str,
        options: RequestOptions | None = None,
        source: dict[str, Any] | None = None,
        references: tuple[QuotedTextReference, ...] = (),
        skills: tuple[SkillSelection, ...] = (),
        skill_snapshot: SkillTurnSnapshot | None = None,
        allow_create: bool = False,
        latency_started_ms: int | None = None,
        supersede_background: bool = True,
        detached: bool = False,
    ) -> RunHandle:
        options = options or RequestOptions()
        runtime = self.runtime
        agent_runtime = runtime.agent_runtime
        if agent_runtime is None:
            raise HTTPException(503, detail="runtime unavailable")
        payload = {
            "text": boot.new_user_input,
            "options": options.to_dict(),
            "source": source,
            "references": [asdict(ref) for ref in references],
            "skills": [asdict(skill) for skill in skills],
        }
        with self._lock:
            existing = self.store.get(run_id)
            if existing is not None:
                self.store.admit(run_id, boot.thread_id, user_event_id, payload)
                handle = self._handles.get(run_id)
                if handle is not None:
                    raise HTTPException(
                        409, detail={"error": "request_already_accepted", "run_id": run_id}
                    )
                raise HTTPException(
                    409, detail={"error": "request_already_finished", "run_id": run_id}
                )
            if not allow_create or runtime.persistent_session_manager.exists(boot.thread_id):
                self.validate_target(boot.thread_id)
            self.store.admit(run_id, boot.thread_id, user_event_id, payload)

            try:
                handle = self._start_execution(
                    boot=boot,
                    run_id=run_id,
                    user_event_id=user_event_id,
                    options=options,
                    source=source,
                    references=references,
                    skills=skills,
                    skill_snapshot=skill_snapshot,
                    allow_create=allow_create,
                    latency_started_ms=latency_started_ms,
                    supersede_background=supersede_background,
                    detached=detached,
                )
            except BaseException:
                self.store.settle(run_id, "rejected", "runtime_submit_failed")
                raise
            if handle.status is not RunStatus.TERMINAL:
                self._handles[run_id] = handle
            self.store.observe(handle.snapshot())
            return handle

    def _start_execution(
        self,
        *,
        boot: PersistentBootstrap,
        run_id: str,
        user_event_id: str,
        options: RequestOptions,
        source: dict[str, Any] | None = None,
        references: tuple[QuotedTextReference, ...] = (),
        skills: tuple[SkillSelection, ...] = (),
        skill_snapshot: SkillTurnSnapshot | None = None,
        allow_create: bool = False,
        latency_started_ms: int | None = None,
        supersede_background: bool = True,
        detached: bool = False,
        human: UserInput | None = None,
        input_buffer: RunInputBuffer | None = None,
        input_target: DesktopInputTarget | None = None,
        expected_created_at: datetime | None = None,
    ) -> RunHandle:
        """Start the session's one execution owner, shared by both submission protocols."""
        runtime = self.runtime
        agent_runtime = runtime.agent_runtime
        assert agent_runtime is not None
        first_input_attempted = False

        def persist_unbound_terminal(terminal: RunTerminal) -> None:
            if not first_input_attempted:
                return
            try:
                receipt = self._input_event(boot.thread_id, user_event_id)
                if (
                    receipt is None
                    or receipt.type != "user_input_received"
                    or receipt.meta.get("run_id") != run_id
                    or receipt.meta.get("owner_runtime_instance_id")
                    != agent_runtime.runtime_identity.bridge_instance_id
                ):
                    return
                event = run_terminal_event(
                    run_id=run_id,
                    status="failed" if terminal.outcome is RunOutcome.FAILED else "interrupted",
                    reason_code=terminal.reason_code,
                    owner_runtime_instance_id=agent_runtime.runtime_identity.bridge_instance_id,
                    finished_at=terminal.finished_at,
                )
                runtime.persistent_session_manager.append_unbound_input_terminal(
                    boot.thread_id, user_event_id, event
                )
            except (InputNotConfirmed, AgentError, OSError, ValueError):
                # The owner could not certify an append. Keep the original failure and
                # leave any receipt without an application/terminal as unresolved evidence.
                logger.warning("Unconfirmed pre-bind terminal for run %s", run_id, exc_info=True)

        def prepare(cancel_check: Any) -> Conversation:
            # An ACK can return before binding. Keep ownership on the worker
            # across every receipt-driven restart, including cancellation.
            with runtime.persistent_session_manager.foreground_execution(boot.thread_id):
                return prepare_conversation(cancel_check)

        def prepare_conversation(cancel_check: Any) -> Conversation:
            cancel_check()
            runtime.persistent_session_manager.retire_unconfirmed_writer(boot.thread_id)
            if not allow_create or runtime.persistent_session_manager.exists(boot.thread_id):
                self.validate_target(boot.thread_id)
            from ..session_bridge import SessionBridge

            bridge = SessionBridge(runtime)
            manager = runtime.persistent_session_manager

            def persist(message: UserInput) -> InputReceipt:
                nonlocal first_input_attempted
                if message.message_id == user_event_id:
                    first_input_attempted = True
                event = received_user_input(message, run_id)
                event = replace(
                    event,
                    meta={
                        **event.meta,
                        "owner_runtime_instance_id": agent_runtime.runtime_identity.bridge_instance_id,
                    },
                )
                try:
                    if message.message_id == user_event_id and input_target is not None:
                        stored = manager.append_received_input(
                            boot.thread_id,
                            event,
                            require_new=True,
                            expected_created_at=expected_created_at,
                        )
                    else:
                        stored = manager.append_received_input(
                            boot.thread_id, event, require_new=True
                        )
                except InputAlreadyReceivedError:
                    if message.message_id == user_event_id:
                        first_input_attempted = False
                    raise
                return receipt_for(boot.thread_id, stored)

            def receive_inputs() -> None:
                if input_buffer is not None:
                    input_buffer.receive(persist)

            if input_target is not None and input_target.created_at is None:
                if manager.exists(boot.thread_id):
                    raise InputTargetChanged()
                bridge.create_persistent(boot, created_at=expected_created_at)
            elif input_target is not None and input_target.apply_model_config:
                manager.update_model_config(
                    boot.thread_id,
                    model=boot.default_model,
                    reasoning_preset=boot.default_reasoning_preset,
                    expected_created_at=expected_created_at,
                )
            elif input_buffer is not None and allow_create and not manager.exists(boot.thread_id):
                bridge.create_persistent(boot)

            def bind(check: Any) -> Conversation:
                if expected_created_at is not None:
                    return bridge.bind_persistent(
                        boot,
                        post_turn_external=True,
                        cancel_check=check,
                        expected_created_at=expected_created_at,
                    )
                return bridge.bind_persistent(boot, post_turn_external=True, cancel_check=check)

            if isinstance(cancel_check, RunControl):
                conv = cancel_check.prepare_with_receipts(
                    bind,
                    receive_inputs,
                    input_buffer.has_unreceived if input_buffer is not None else lambda: False,
                )
            else:
                receive_inputs()
                conv = bind(cancel_check)
            receive_inputs()
            prepare_run_attachment_input(
                [ExistingAttachmentInput(ref) for ref in options.attachments],
                model_id=options.model.model_id if options.model else conv.current_model,
                store=runtime.attachment_store,
                capability_resolver=runtime.attachment_capabilities,
                session_files_available=runtime.session_files_available,
                cancel_check=cancel_check,
            )
            return conv

        def run(conv: Conversation, request: RunRequest, token: Any) -> Iterator[ConversationEvent]:
            broker = runtime.approval_broker
            scope = (
                broker.run_mode(boot.thread_id, run_id, options.approval_mode)
                if broker
                else nullcontext()
            )
            with scope:
                if human is None:
                    self.store.record_effective_options(
                        run_id,
                        RequestOptions(
                            attachments=options.attachments,
                            model=options.model or conv.current_model_config,
                            approval_mode=broker.mode_state(boot.thread_id, run_id).mode
                            if broker
                            else "per_request",
                        ).to_dict(),
                    )
                steering: dict[str, Any] = (
                    {
                        "input_buffer": input_buffer,
                        "interaction_destination_id": human.interaction_destination_id,
                        "turn_context": human.turn_context,
                    }
                    if human
                    else {}
                )
                stream = conv.stream(
                    boot.new_user_input,
                    attachments=list(options.attachments),
                    references=list(references),
                    user_event_id=user_event_id,
                    channel=request.channel,
                    surface=request.surface,
                    run_id=run_id,
                    cancel_check=token.raise_if_cancelled,
                    skill_selections=skills,
                    skill_turn_snapshot=skill_snapshot,
                    model_override=options.model,
                    request_source=source,
                    approval_mode_override=(
                        broker.mode_state(boot.thread_id, run_id)
                        if broker and options.approval_mode
                        else None
                    ),
                    **steering,
                )
                yield from (
                    self.human_events.observe(boot.thread_id, request.run_id, stream)
                    if input_buffer is not None
                    else stream
                )

        def persist_error(conv: Conversation, exc: BaseException, request: RunRequest) -> None:
            err = map_exception(exc)
            conv.append_run_error_event(
                code=err.code,
                message=err.message,
                recoverable=err.recoverable,
                source="session_request",
                run_id=request.run_id,
                sanitize_failed_model_call=err.sanitize_failed_model_call,
                reason=err.reason,
                recovery_action=err.recovery_action,
            )

        return agent_runtime.submit(
            UserEvent(session_id=boot.thread_id, user_input=boot.new_user_input),
            run_id=run_id,
            priority=RunPriority.INTERACTIVE,
            replaceable=False,
            supersede_lower_priority=supersede_background,
            channel="text",
            surface=human.surface if human else DESKTOP_CHAT_SURFACE,
            latency_started_ms=latency_started_ms,
            conversation_preparer=prepare,
            conversation_runner=run,
            error_callback=persist_error,
            unbound_terminal_callback=persist_unbound_terminal
            if input_buffer is not None
            else None,
            consumer_abandon_policy=ConsumerAbandonPolicy.DETACH,
            metadata={
                "protocol": "human_input" if human else "session_request",
                "detached": detached,
                **(
                    {"interaction_destination_id": human.interaction_destination_id}
                    if human and human.interaction_destination_id
                    else {}
                ),
            },
            control_scope="desktop_text",
            input_accepted=False,
            input_buffer=input_buffer,
            control_event_callback=(
                (lambda event: self.human_events.publish(boot.thread_id, run_id, event))
                if human is not None
                else None
            ),
        )

    def cancel(self, session_id: str, run_id: str) -> Any:
        runtime = self.runtime
        assert runtime.agent_runtime is not None
        result, snapshot = runtime.agent_runtime.cancel_run(
            run_id, expected_session_id=session_id, required_control_scope="desktop_text"
        )
        if (
            snapshot is not None
            and snapshot.session_id == session_id
            and snapshot.control_scope == "desktop_text"
        ):
            if runtime.approval_broker:
                runtime.approval_broker.cancel_run(session_id, run_id)
            if runtime.command_runtime:
                runtime.command_runtime.terminate_run(session_id, run_id)
        return result, snapshot
