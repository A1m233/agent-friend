"""One submission path for desktop and scheduled inputs."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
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
    RunCancelResult,
    RunHandle,
    RunPriority,
    RunSnapshot,
    RunStatus,
    UserEvent,
)
from agent.runtime.models import ReplayCheck, RunOutcome, RunRequest, RunTerminal
from agent.runtime.steering import InputNotConfirmed, InputTicket, RunControl, RunInputBuffer
from agent.session_requests import RequestOptions, SessionRequestStore
from agent.session_requests.errors import InputTargetChanged, SessionRequestError
from agent.session_requests.target import DesktopInputTarget, require_creation
from agent.session_requests.user_input import InputReceipt, UserInput
from agent.sessions import SessionCorruptError, SessionNotFoundError
from agent.sessions.events import Event, run_terminal_event
from agent.sessions.input_receipts import (
    InputAlreadyReceivedError,
    confirm_journal_version,
    confirmed_input_event,
)
from agent.sessions.reading import InputRead
from agent.sessions.steering import platform_message_keys, received_user_input
from agent.skills import SkillSelection, SkillTurnSnapshot
from agent.system_prompt.surfaces import DESKTOP_CHAT_SURFACE, InteractionSurfaceId
from fastapi import HTTPException

from agent import Conversation

from ..attachment_inputs import (
    AttachmentInput,
    DraftAttachmentInput,
    ExistingAttachmentInput,
    prepare_attachment_input,
    prepare_run_attachment_input,
)
from ..errors import map_exception
from .human import (
    HumanInputAdmissions,
    HumanRunNotifications,
    OutputListener,
    TerminalListener,
    read_input_fact,
    receipt_for,
    verified_receipt,
)
from .scheduled import confirmed_outcome, matching_snapshot

if TYPE_CHECKING:
    from agent.scheduled_tasks import ScheduledOccurrence

    from ..assembly import BridgeRuntime
    from ..session_bridge import PersistentBootstrap

logger = logging.getLogger(__name__)


def _submitted_input(
    message_id: str,
    text: str,
    *,
    target: DesktopInputTarget | None,
    references: tuple[QuotedTextReference, ...],
    skills: tuple[SkillSelection, ...],
    draft_attachments: tuple[DraftAttachmentInput, ...],
    options: RequestOptions | None = None,
    source: dict[str, Any] | None = None,
    surface: InteractionSurfaceId | None = None,
    interaction_destination_id: str | None = None,
    turn_context: str | None = None,
    expected_session_created_at: datetime | None = None,
) -> UserInput:
    """Keep the same identity before draft consumption, during retries and after restart."""
    metadata = dict(source or {})
    if target is not None:
        metadata["desktop_input"] = target.request
        expected_session_created_at = target.created_at
    if draft_attachments:
        identity = json.dumps([(d.draft_id, d.kind) for d in draft_attachments])
        metadata["attachment_request_hash"] = hashlib.sha256(identity.encode()).hexdigest()
    return UserInput(
        message_id,
        text,
        options.attachments if options is not None else (),
        references,
        skills,
        metadata,
        surface or DESKTOP_CHAT_SURFACE,
        interaction_destination_id,
        turn_context,
        expected_session_created_at=expected_session_created_at,
    )


class SessionRequestService:
    def __init__(self, runtime: BridgeRuntime) -> None:
        self.runtime = runtime
        self.store = SessionRequestStore(
            runtime.settings.session_requests_db
            or session_requests_db_path(runtime.settings.sessions_dir.parent)
        )
        self.human_events = HumanRunNotifications()
        self.input_admission = HumanInputAdmissions()
        self.store.recover(self._terminal, scheduled_recovery=self._recover_scheduled)
        if runtime.agent_runtime is not None:
            runtime.agent_runtime.add_run_observer(self._observe_request)

    def add_output_listener(self, callback: OutputListener) -> None:
        self.human_events.outputs.append(callback)

    def add_terminal_listener(self, callback: TerminalListener) -> None:
        self.human_events.terminals.append(callback)

    def _read[T](
        self, sid: str, lookup: Callable[[], T], *, retry_publication: bool = False
    ) -> T | None:
        def wait_for_stop() -> bool:
            engine = self.runtime.agent_runtime
            return engine is not None and engine.wait_for_stopping_owner(sid, timeout=0.25)

        return read_input_fact(
            lookup, wait_for_stop, session_id=sid, retry_publication=retry_publication
        )

    def _input_event(
        self,
        session_id: str,
        message_id: str | None,
        *,
        expected_created_at: datetime | None = None,
        source_key: str | None = None,
    ) -> Event | None:
        def lookup(read: InputRead) -> Event | None:
            if expected_created_at is not None:
                require_creation(read, session_id, expected_created_at)
            if source_key is None:
                assert message_id is not None
                return read.event(message_id, active=False)
            found = read.received_input_by_source(source_key)
            if found is not None and source_key not in platform_message_keys(found):
                raise InputNotConfirmed("input_source_not_confirmed")
            if message_id is not None:
                if found is not None and found.uuid != message_id:
                    raise ValueError("user_input_id_conflict")
                if found is None and read.event(message_id, active=False) is not None:
                    raise ValueError("user_input_id_conflict")
            return found

        def check() -> Event | None:
            try:
                return confirmed_input_event(self.runtime.persistent_store, session_id, lookup)
            except SessionNotFoundError:
                if expected_created_at is not None:
                    raise InputTargetChanged() from None
                return None

        return self._read(session_id, check, retry_publication=source_key is not None)

    def lookup_human_input(self, session_id: str, message_id: str) -> InputReceipt | None:
        self.input_admission.wait_for_write(session_id, message_id)
        event = self._input_event(session_id, message_id)
        return (
            receipt_for(session_id, event)
            if event and event.type == "user_input_received"
            else None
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

        return self._read(session_id, check)

    def lookup_target_input(
        self,
        session_id: str,
        message_id: str,
        text: str,
        target: DesktopInputTarget,
        *,
        references: tuple[QuotedTextReference, ...] = (),
        skills: tuple[SkillSelection, ...] = (),
        draft_attachments: tuple[DraftAttachmentInput, ...] = (),
    ) -> InputReceipt | None:
        self.input_admission.wait_for_write(session_id, message_id)
        message = _submitted_input(
            message_id,
            text,
            target=target,
            references=references,
            skills=skills,
            draft_attachments=draft_attachments,
        )
        event = self._target_input_event(session_id, message, target)
        if event is not None:
            return verified_receipt(session_id, event, message)
        if target.created_at is not None:
            # Only an eligible, still-identical session may return a miss that
            # allows this client to resubmit. Archived receipts remain readable.
            self._read(
                session_id,
                lambda: self.validate_target(session_id, expected_created_at=target.created_at),
            )
        return None

    def lookup_human_source(
        self,
        session_id: str,
        source_key: str,
        *,
        expected_session_created_at: datetime | None = None,
        message_id: str | None = None,
    ) -> InputReceipt | None:
        """Check a component or its exact coalesced message against the original journal."""
        self.input_admission.wait_for_write(session_id, message_id, source_key=source_key)
        event = self._input_event(
            session_id,
            message_id,
            expected_created_at=expected_session_created_at,
            source_key=source_key,
        )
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
        expected_session_created_at: datetime | None = None,
    ) -> InputReceipt:
        """Return only the owner's durable acknowledgement. Never wait under the admission lock."""
        runtime = self.runtime
        agent_runtime = runtime.agent_runtime
        if agent_runtime is None:
            raise HTTPException(503, detail="runtime unavailable")
        options = options or RequestOptions()
        if draft_attachments and options.attachments:
            raise ValueError("mixed_input_attachment_modes")
        if expected_session_created_at is not None and (target is not None or allow_create):
            raise InputTargetChanged()
        sid = boot.thread_id
        submitted = _submitted_input(
            user_event_id,
            boot.new_user_input,
            target=target,
            references=references,
            skills=skills,
            draft_attachments=draft_attachments,
            options=options,
            source=source,
            surface=surface,
            interaction_destination_id=interaction_destination_id,
            turn_context=turn_context,
            expected_session_created_at=expected_session_created_at,
        )
        # The creation claim uses the request as received. The journal fingerprint
        # additionally binds the resolved attachments and authoritative quote roles.
        message = submitted

        def existing_event() -> Event | None:
            if target is not None:
                return self._target_input_event(sid, submitted, target)
            return self._input_event(
                sid, user_event_id, expected_created_at=expected_session_created_at
            )

        def wait_for_receipt(ticket: InputTicket) -> InputReceipt:
            try:
                return ticket.wait()
            except (InputNotConfirmed, AgentError, OSError) as exc:
                # A failed index refresh or a stop can race a successful append.
                if isinstance(exc, InputNotConfirmed) and not ticket.publication_finished:
                    raise InputNotConfirmed("input_receipt_not_confirmed") from exc
                existing = existing_event()
                if existing is not None:
                    return verified_receipt(sid, existing, message)
                raise InputNotConfirmed("input_receipt_not_confirmed") from exc

        with ExitStack() as preparing, self.input_admission.hold(sid, message) as pending:
            if pending is not None:
                message, known_ticket = pending
                return wait_for_receipt(known_ticket)
            submitted_fingerprint = submitted.fingerprint
            existing = existing_event()
            if existing is not None:
                return verified_receipt(sid, existing, message)
            for key in submitted.source.get("platform_message_keys", ()):
                source_event = self._input_event(
                    sid, None, expected_created_at=expected_session_created_at, source_key=key
                )
                if source_event is not None:
                    return verified_receipt(sid, source_event, message)
            # IM owns the original arrival time. Replaying its durable inbox after
            # a reconnect must not start another ten-minute observation period.
            if not submitted.source.get("platform_message_keys"):
                self.input_admission.record_new_input()
            if not allow_create or self._read(
                sid, lambda: runtime.persistent_session_manager.exists(sid)
            ):
                self._read(sid, lambda: self.validate_target(sid))
            if references:
                ids = tuple(
                    event_id
                    for ref in references
                    if ref.source.kind == "session_message"
                    for event_id in (ref.source.message_event_uuid, ref.source.text_block_id)
                    if event_id
                )
                events = self._read(
                    sid, lambda: runtime.persistent_session_manager.reader.events_by_id(sid, ids)
                )
                try:
                    references = tuple(validate_reference_sources(references, events or {}))
                except AgentError as exc:
                    raise SessionRequestError("invalid_message_reference", str(exc)) from exc
                message = replace(message, references=references)
            new_target = target is not None and target.created_at is None
            expected = target.created_at if target else expected_session_created_at
            try_steering = not new_target
            recheck_model = False
            if draft_attachments or options.attachments:
                from ..session_bridge import SessionBridge

                model = SessionBridge(runtime).persistent_model(sid, default=boot.default_model)
                if target and target.apply_model_config and model != boot.default_model:
                    # Only a new execution applies the draft's configuration. A
                    # steer into an existing owner must pass that owner's policy.
                    try_steering = try_steering and agent_runtime.can_offer_user_input(sid)
                    if try_steering:
                        recheck_model = True
                    else:
                        model = boot.default_model
                entries: list[AttachmentInput] = [*draft_attachments]
                entries.extend(ExistingAttachmentInput(item) for item in options.attachments)
                with (
                    runtime.attachment_store.reference_guard
                    if runtime.attachment_store
                    else nullcontext()
                ):
                    plan = prepare_attachment_input(
                        entries,
                        model_id=model,
                        store=runtime.attachment_store,
                        capability_resolver=runtime.attachment_capabilities,
                        session_files_available=runtime.session_files_available,
                    )
                    options = replace(
                        options, attachments=tuple(preparing.enter_context(plan.publishing()))
                    )
                    message = replace(message, attachments=options.attachments)
            buffer = None
            ticket = agent_runtime.offer_user_input(sid, message) if try_steering else None
            if ticket is None:
                # The previous owner can flush a receipt and retire while admission validates
                # attachments. Consult its journal again before scheduling a successor.
                existing = existing_event()
                if existing is not None:
                    return verified_receipt(sid, existing, message)
                if recheck_model:
                    # The previous owner closed while preparing this input.
                    prepare_attachment_input(
                        [ExistingAttachmentInput(item) for item in options.attachments],
                        model_id=boot.default_model,
                        store=runtime.attachment_store,
                        capability_resolver=runtime.attachment_capabilities,
                        session_files_available=runtime.session_files_available,
                    )
                try:
                    in_use = (
                        agent_runtime.get_run_snapshot(run_id) is not None
                        or self.store.get(run_id) is not None
                        or self._read(
                            sid,
                            lambda: runtime.persistent_session_manager.reader.input_run_exists(
                                sid, run_id
                            ),
                        )
                    )
                except sqlite3.Error as exc:
                    raise InputNotConfirmed("input_receipt_temporarily_unavailable") from exc
                if in_use:
                    run_id = uuid4().hex
                buffer = RunInputBuffer(sid, run_id)
                if new_target:
                    try:
                        expected = self.store.claim_input_creation(
                            sid, user_event_id, submitted_fingerprint
                        )
                    except sqlite3.Error as exc:
                        raise InputNotConfirmed("input_creation_not_confirmed") from exc
                    if expected is None:
                        raise InputNotConfirmed("input_creation_not_confirmed")
                ticket = buffer.offer(message)
                assert ticket is not None
            self.input_admission.track(sid, submitted_fingerprint, message, ticket)
            if message.attachments:
                ticket.release_after_publication(preparing.pop_all().close)
            if buffer is not None:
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
                except BaseException:
                    buffer.close("runtime_submit_failed")
                    raise
                if not handle.terminal or handle.terminal.reason_code != "duplicate_run_id":
                    self.human_events.follow(handle, consume=False)
        return wait_for_receipt(ticket)

    def _terminal(
        self, session_id: str, run_id: str, *, runtime_instance_id: str | None = None
    ) -> tuple[str, str] | None:
        return self.persisted_terminal(
            self.runtime, session_id, run_id, runtime_instance_id=runtime_instance_id
        )

    @staticmethod
    def persisted_terminal(
        runtime: BridgeRuntime,
        session_id: str,
        run_id: str,
        *,
        runtime_instance_id: str | None = None,
    ) -> tuple[str, str] | None:
        """The maintenance owner reads the original journal without starting request recovery."""
        try:
            with runtime.persistent_session_manager.reader.input_snapshot(session_id) as read:
                event = read.latest("run_terminal", run_id=run_id, active=False)
                if event is None and read.diagnostics.unhandled_tail_corruption:
                    raise SessionCorruptError("会话尾部需要恢复，暂时不能确认运行终态")
                version = read.source_version
        except SessionNotFoundError:
            return None
        if event is None:
            return None
        # A flushed terminal following a failed fsync is not yet a durable
        # result. The original writer can certify its own synced version cheaply.
        confirm_journal_version(runtime.persistent_store, session_id, version)
        owner = event.meta.get("owner_runtime_instance_id")
        status = event.payload.get("status")
        if (
            (owner and runtime_instance_id and owner != runtime_instance_id)
            or event.payload.get("run_id", run_id) != run_id
            or status not in ("completed", "interrupted", "failed")
        ):
            raise ValueError("invalid_request_terminal")
        return str(status), str(event.payload.get("reason_code", ""))

    def _observe_request(self, snapshot: RunSnapshot) -> None:
        # Ordinary input lives in the session journal. Even an UPDATE matching
        # no row would acquire a SQLite write lock on every unrelated change.
        if snapshot.origin == "session_request":
            self.store.observe(snapshot)

    def terminal_receipt(self, run_id: str) -> tuple[str, str] | None:
        receipt = self.store.get(run_id)
        if receipt and receipt["status"] == "terminal":
            return str(receipt["outcome"]), str(receipt["reason_code"])
        return None

    def _recover_scheduled(self, run_id: str, sid: str, occurrence_id: str) -> None:
        # Older versions could finish an occurrence before its request receipt.
        # The tracker only resumes open occurrences after startup recovery.
        tasks = self.runtime.scheduled_task_store
        if tasks is None:
            return
        occurrence = tasks.get_occurrence(occurrence_id)
        if (occurrence.session_id, occurrence.run_id) != (sid, run_id):
            raise ValueError("scheduled_request_identity_conflict")
        if occurrence.state == "terminal":
            self.scheduled_terminal(occurrence, restarted=True)

    def scheduled_terminal(
        self,
        occurrence: ScheduledOccurrence,
        *,
        restarted: bool = False,
        snapshot: RunSnapshot | None = None,
        admission_unconfirmed: bool = False,
    ) -> tuple[str, str] | None:
        """Confirm this occurrence's result, repairing only its missing receipt.

        The tracker retains a terminal snapshot across retries, even after the
        runtime evicts it. A conflict or read failure must keep the item pending.
        """
        run_id, sid = occurrence.run_id, occurrence.session_id
        if not run_id or not sid:
            raise ValueError("missing_run_identity")
        receipt = self.store.get(run_id)
        runtime = self.runtime.agent_runtime
        current = runtime.get_run_snapshot(run_id) if runtime else None
        observed = matching_snapshot(occurrence, receipt, snapshot, current)
        recorded = receipt is not None and receipt["status"] == "terminal"
        if observed is not None and observed.status is not RunStatus.TERMINAL:
            if restarted or recorded or occurrence.state == "terminal":
                raise ValueError("scheduled_run_still_active")
            return None
        journal = self._terminal(
            sid, run_id, runtime_instance_id=observed.runtime_instance_id if observed else None
        )
        result = confirmed_outcome(occurrence, receipt, observed, journal)
        if result is None and admission_unconfirmed and receipt is None:
            # Only the caller that stopped before runtime.submit can establish
            # rejection by absence. A missing reply after submission cannot.
            return "rejected", "request_admission_failed"
        if result is None and restarted and receipt:
            result = ("interrupted", "bridge_restarted_after_submit")
        if result is not None and receipt is not None and not recorded:
            if observed is not None:
                self.store.observe(observed)
            else:
                self.store.settle(run_id, *result)
            if self.terminal_receipt(run_id) != result:
                raise ValueError("scheduled_request_terminal_unconfirmed")
        return result

    def validate_target(
        self, session_id: str, *, expected_created_at: datetime | None = None
    ) -> None:
        manager = self.runtime.persistent_session_manager
        try:
            if not manager.exists(session_id):
                raise SessionNotFoundError(f"会话不存在: {session_id}")
            # A ready execution state already validated the journal under its
            # retained writer lease. Actual bind rechecks source ownership;
            # admission need not rebuild the full business history as well.
            if expected_created_at is not None:
                with manager.reader.input_snapshot(session_id) as read:
                    require_creation(read, session_id, expected_created_at)
            elif manager.preparation_status(session_id) != "ready":
                with manager.reader.input_snapshot(session_id):
                    pass  # Validated index certificate; no full business hydration.
        except SessionNotFoundError as exc:
            raise SessionRequestError(
                "target_session_missing", "目标会话已不存在，请选择其它会话。"
            ) from exc
        self._require_writable_target(session_id)

    def _require_writable_target(self, session_id: str) -> None:
        manager = self.runtime.persistent_session_manager
        if manager.is_archived(session_id):
            raise SessionRequestError(
                "target_session_archived", "目标会话已归档，请先取消归档再恢复任务。"
            )
        if manager.is_inner(session_id):
            raise SessionRequestError(
                "target_session_read_only", "内心活动会话只读，不能作为用户请求或定时任务目标。"
            )

    def _independent_target(
        self, sid: str, expected: datetime | None, message_id: str, run_id: str
    ) -> tuple[datetime, bool]:
        """Pin the creation and check for a possible replay on the same admission view."""
        manager = self.runtime.persistent_session_manager

        def inspect() -> tuple[datetime, bool]:
            with manager.reader.input_snapshot(sid) as read:
                head = read.event(sid, active=False)
                if head is None or head.type != "session_meta":
                    raise InputTargetChanged()
                if expected is not None and head.ts != expected:
                    raise InputTargetChanged()
                if (
                    read.latest(
                        "run_started",
                        "run_terminal",
                        "user_input_received",
                        run_id=run_id,
                        active=False,
                    )
                    is not None
                ):
                    raise ValueError("request_id_conflict")
                return head.ts, read.event(message_id, active=False) is not None

        facts = self._read(sid, inspect)
        if facts is None:
            raise SessionRequestError(
                "target_session_missing", "目标会话已不存在，请选择其它会话。"
            )
        self._require_writable_target(sid)
        return facts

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
        expected_created_at: datetime | None = None,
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
        # Only the transaction inserting the original receipt may submit. A
        # separate handle registry races runs that finish before submit returns.
        known_input = False
        try:
            existing = self.store.get(run_id)
            if existing is None:
                if agent_runtime.get_run_snapshot(run_id) is not None:
                    raise ValueError("request_id_conflict")
                if (
                    expected_created_at is not None
                    or not allow_create
                    or runtime.persistent_session_manager.exists(boot.thread_id)
                ):
                    expected_created_at, known_input = self._independent_target(
                        boot.thread_id, expected_created_at, user_event_id, run_id
                    )
            admitted = self.store.admit(run_id, boot.thread_id, user_event_id, payload)
        except (sqlite3.Error, InputNotConfirmed) as exc:
            raise SessionRequestError(
                "request_admission_unconfirmed", "暂时无法确认执行请求的登记状态。"
            ) from exc
        if not admitted:
            snapshot = agent_runtime.get_run_snapshot(run_id)
            finished = (existing is not None and existing["status"] == "terminal") or (
                snapshot is not None and snapshot.status is RunStatus.TERMINAL
            )
            error = "request_already_finished" if finished else "request_already_accepted"
            raise HTTPException(409, detail={"error": error, "run_id": run_id})

        # From here an exception cannot prove non-submission. The runtime's
        # observer projects each version, including immediate admission refusals.
        if source is None and not known_input:
            self.input_admission.record_new_input()
        return self._start_execution(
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
            supersede_background=supersede_background and not known_input,
            known_input=known_input,
            detached=detached,
            expected_created_at=expected_created_at,
        )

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
        known_input: bool = False,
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
                receipt = self._input_event(
                    boot.thread_id, user_event_id, expected_created_at=expected_created_at
                )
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
            except (InputNotConfirmed, InputTargetChanged, AgentError, OSError, ValueError):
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
                self.validate_target(boot.thread_id, expected_created_at=expected_created_at)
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
                    if message.message_id == user_event_id and expected_created_at is not None:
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

        def replay(
            conv: Conversation, check: Callable[[], None]
        ) -> Iterator[ConversationEvent] | None:
            return conv.replay_if_known(
                boot.new_user_input,
                user_event_id=user_event_id,
                attachments=list(options.attachments),
                references=list(references),
                run_id=run_id,
                cancel_check=check,
                skill_selections=skills,
                skill_turn_snapshot=skill_snapshot,
                request_source=source,
            )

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
            replay_check=ReplayCheck(known_input, replay) if human is None else None,
            error_callback=persist_error,
            unbound_terminal_callback=persist_unbound_terminal
            if input_buffer is not None
            else None,
            consumer_abandon_policy=ConsumerAbandonPolicy.DETACH,
            metadata={
                "protocol": "human_input" if human else "session_request",
                "detached": detached or human is not None,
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

    def cancel(self, session_id: str, run_id: str) -> tuple[RunCancelResult, RunSnapshot | None]:
        runtime = self.runtime
        assert runtime.agent_runtime is not None
        return runtime.agent_runtime.cancel_run(
            run_id, expected_session_id=session_id, required_control_scope="desktop_text"
        )
