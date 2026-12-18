"""AgentRuntime 的运行身份、状态与 primary event stream。"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..latency import monotonic_ms
from ..system_prompt.sections import PromptChannel
from ..system_prompt.surfaces import InteractionSurfaceId
from .cancellation import CancellationToken, CancelReason
from .errors import run_failure_reason_code
from .inbox import AgentEvent
from .output import RunOutput
from .steering import RunControl

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..conversation import Conversation
    from ..conversation_events import ConversationEvent, TurnDone
    from .steering import RunInputBuffer


class RunPriority(IntEnum):
    INTERACTIVE = 0
    PROACTIVE = 10
    BACKGROUND = 20


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    TERMINAL = "terminal"


class RunOutcome(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    EXPIRED = "expired"
    REJECTED = "rejected"


class TurnStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


class ConsumerAbandonPolicy(StrEnum):
    """Primary event consumer disappears before the run reaches terminal."""

    CANCEL = "cancel"
    DETACH = "detach"


class InteractiveBusyPolicy(StrEnum):
    """Admission behavior when the same session already has interactive work."""

    QUEUE = "queue"
    REJECT_IF_INTERACTIVE_BUSY = "reject_if_interactive_busy"


class RunCancelResult(StrEnum):
    ACCEPTED = "accepted"
    ALREADY_REQUESTED = "already_requested"
    FINALIZING = "finalizing"
    ALREADY_TERMINAL = "already_terminal"
    NOT_FOUND = "not_found"
    SESSION_MISMATCH = "session_mismatch"
    SCOPE_MISMATCH = "scope_mismatch"


@dataclass(frozen=True)
class RunTerminal:
    outcome: RunOutcome
    turn_status: TurnStatus | None = None
    reason_code: str = ""
    total_tool_calls: int = 0
    tool_call_items: int = 0
    model_calls: int = 0
    model_continuations: int = 0
    budget_dimension: str | None = None
    error: BaseException | None = None
    finished_at: datetime = field(default_factory=lambda: datetime.now(UTC))


ConversationFactory = Callable[[], "Conversation"]
ConversationPreparer = Callable[[Callable[[], None]], "Conversation"]


@dataclass(frozen=True)
class ReplayCheck:
    """Admission can suppress known duplicates. The session owner makes the final decision."""

    known_input: bool
    resolve: Callable[[Conversation, Callable[[], None]], Iterator[ConversationEvent] | None]


RunErrorCallback = Callable[["Conversation", BaseException, "RunRequest"], None]
ConversationRunner = Callable[
    ["Conversation", "RunRequest", CancellationToken], Iterator["ConversationEvent"]
]


@dataclass(frozen=True)
class RunExecutionResult:
    turn_status: TurnStatus
    reason_code: str
    total_tool_calls: int = 0
    tool_call_items: int = 0
    model_calls: int = 0
    model_continuations: int = 0
    budget_dimension: str | None = None


@dataclass(frozen=True)
class RunRequest:
    event: AgentEvent
    run_id: str = field(default_factory=lambda: uuid4().hex)
    runtime_instance_id: str = ""
    priority: RunPriority = RunPriority.INTERACTIVE
    supersede_lower_priority: bool = True
    replaceable: bool = True
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    expires_at: datetime | None = None
    dedupe_key: str | None = None
    channel: PromptChannel | None = None
    surface: InteractionSurfaceId | None = None
    conversation_factory: ConversationFactory | None = None
    conversation_preparer: ConversationPreparer | None = None
    conversation_runner: ConversationRunner | None = None
    error_callback: RunErrorCallback | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    consumer_abandon_policy: ConsumerAbandonPolicy = ConsumerAbandonPolicy.CANCEL
    interactive_busy_policy: InteractiveBusyPolicy = InteractiveBusyPolicy.QUEUE
    control_scope: str | None = None
    input_accepted: bool | None = None
    latency_started_ms: int = field(default_factory=monotonic_ms)
    scheduler_submitted_ms: int = field(default_factory=monotonic_ms)
    input_buffer: RunInputBuffer | None = None
    control_event_callback: Callable[[ConversationEvent], None] | None = None
    unbound_terminal_callback: Callable[[RunTerminal], None] | None = None
    replay_check: ReplayCheck | None = None

    @property
    def session_id(self) -> str:
        return self.event.session_id


@dataclass(frozen=True)
class RunSnapshot:
    run_id: str
    session_id: str
    status: RunStatus
    outcome: RunOutcome | None
    reason_code: str
    channel: str | None
    origin: str | None
    control_scope: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    version: int
    runtime_instance_id: str = ""
    input_accepted: bool | None = None
    source_kind: str | None = None
    presentation: str | None = None
    output_visibility: str | None = None
    turn_status: TurnStatus | None = None
    total_tool_calls: int = 0
    tool_call_items: int = 0
    model_calls: int = 0
    model_continuations: int = 0
    budget_dimension: str | None = None

    source_run_id: str | None = None
    root_run_id: str | None = None


class RequestSnapshot(RunSnapshot):
    """Scheduler receipt only. Keep the wire shape for polling and cancellation."""


RunChangeCallback = Callable[[RunSnapshot], None]


class RunHandle:
    """一次运行的线程安全句柄；terminal transition 只允许成功一次。"""

    def __init__(
        self,
        request: RunRequest,
        *,
        event_queue_size: int = 128,
        primary_consumer: bool = True,
        on_change: RunChangeCallback | None = None,
        on_cancel: Callable[[RunHandle, CancelReason], bool] | None = None,
    ) -> None:
        self.request = request
        self.token = RunControl()
        self._status = RunStatus.QUEUED
        self._terminal: RunTerminal | None = None
        self._started_at: datetime | None = None
        self._input_accepted = request.input_accepted
        self._request_only = request.replay_check is not None and request.replay_check.known_input
        self._version = 1
        self._lock = threading.Lock()
        self._terminal_event = threading.Event()
        self._output = RunOutput(event_queue_size, attached=primary_consumer)
        self._on_change = on_change
        self._on_cancel = on_cancel
        self._changes: deque[RunSnapshot] = deque()
        self._publishing = False
        self._before_finish: Callable[[RunTerminal], RunTerminal | None] | None = (
            request.unbound_terminal_callback
        )
        self._finishing = False
        self._retained_usage: TurnDone | None = None

    def retain_turn_usage(self, usage: TurnDone) -> None:
        """Store counts without declaring the turn complete or emitting TurnDone."""
        with self._lock:
            if self._terminal is not None or self._finishing:
                return
            self._retained_usage = usage
            self._version += 1
            self._changes.append(self._snapshot_locked())
        self.publish_changes()

    def set_terminal_callback(self, callback: Callable[[RunTerminal], RunTerminal | None]) -> None:
        """Bind durable finalization before publishing the unique terminal snapshot."""
        with self._lock:
            if self._finishing or self._terminal is not None:
                raise RuntimeError("run is already finishing")
            self._before_finish = callback

    @property
    def run_id(self) -> str:
        return self.request.run_id

    @property
    def status(self) -> RunStatus:
        with self._lock:
            return self._status

    @property
    def terminal(self) -> RunTerminal | None:
        with self._lock:
            return self._terminal

    def snapshot(self) -> RunSnapshot:
        with self._lock:
            return self._snapshot_locked()

    def publish_initial(self, *, defer: bool = False) -> None:
        with self._lock:
            self._changes.append(self._snapshot_locked())
        if not defer:
            self.publish_changes()

    def mark_running(self, *, defer: bool = False) -> bool:
        with self._lock:
            if self._status is not RunStatus.QUEUED or self._finishing or self.token.is_cancelled:
                return False
            self._status = RunStatus.RUNNING
            self._started_at = datetime.now(UTC)
            self._version += 1
            self._changes.append(self._snapshot_locked())
        if not defer:
            self.publish_changes()
        return True

    def begin_cancel(
        self, reason: CancelReason
    ) -> tuple[RunCancelResult, Callable[[], None] | None]:
        """Decide under the same lock as finish_once. Release attachments outside locks."""
        with self._lock:
            if self._terminal is not None:
                return RunCancelResult.ALREADY_TERMINAL, None
            if self._finishing:
                return RunCancelResult.FINALIZING, None
            if not self.token.cancel(reason):
                return RunCancelResult.ALREADY_REQUESTED, None
            inputs = self.request.input_buffer
            release = inputs.stop_admission(str(reason)) if inputs is not None else None
        self._output.wake_writer()
        return RunCancelResult.ACCEPTED, release

    def cancel(self, reason: CancelReason = CancelReason.EXPLICIT_REQUEST) -> bool:
        if self._on_cancel is not None:
            return self._on_cancel(self, reason)
        result, release = self.begin_cancel(reason)
        if release is not None:
            release()
        return result is RunCancelResult.ACCEPTED

    def mark_input_accepted(self) -> None:
        """Publish only after the user event has been durably appended."""
        with self._lock:
            if self._input_accepted is not False or self._terminal is not None:
                return
            self._input_accepted = True
            self._version += 1
            self._changes.append(self._snapshot_locked())
        self.publish_changes()

    @property
    def request_only(self) -> bool:
        with self._lock:
            return self._request_only

    def restrict_to_receipt(self, *, accepted: bool) -> None:
        """No execution can start after the owner identifies an earlier message."""
        with self._lock:
            self._request_only = True
            self._input_accepted = accepted
            self._version += 1

    def emit(self, event: object, *, timeout: float = 0.1) -> None:
        self._output.emit(event, self.token, timeout)

    def finish_once(
        self,
        outcome: RunOutcome,
        *,
        reason_code: str = "",
        error: BaseException | None = None,
        turn_status: TurnStatus | None = None,
        total_tool_calls: int | None = None,
        tool_call_items: int | None = None,
        model_calls: int | None = None,
        model_continuations: int | None = None,
        budget_dimension: str | None = None,
    ) -> bool:
        with self._lock:
            if self._status is RunStatus.TERMINAL or self._finishing:
                return False
            self._finishing = True
            cancellation = self.token.cancellation
            if cancellation is not None and outcome is RunOutcome.COMPLETED:
                outcome = RunOutcome.CANCELLED
                turn_status = TurnStatus.INTERRUPTED
                reason_code = str(cancellation.reason)
            inputs = self.request.input_buffer
            release = None
            if inputs is not None:
                if outcome is RunOutcome.COMPLETED and not inputs.try_seal():
                    # The worker must reconcile inputs before publishing TurnDone.
                    # Fail visibly if an execution adapter violates that contract.
                    outcome = RunOutcome.FAILED
                    turn_status = TurnStatus.FAILED
                    reason_code = "unconsumed_user_input"
                release = inputs.stop_admission(reason_code or outcome.value)
            usage = self._retained_usage
            terminal = RunTerminal(
                outcome=outcome,
                turn_status=turn_status,
                reason_code=reason_code,
                total_tool_calls=total_tool_calls
                if total_tool_calls is not None
                else (usage.total_tool_calls if usage else 0),
                tool_call_items=tool_call_items
                if tool_call_items is not None
                else (usage.tool_call_items if usage else 0),
                model_calls=model_calls
                if model_calls is not None
                else (usage.model_calls if usage else 0),
                model_continuations=model_continuations
                if model_continuations is not None
                else (usage.model_continuations if usage else 0),
                budget_dimension=budget_dimension
                if budget_dimension is not None
                else (usage.budget_dimension if usage else None),
                error=error,
            )
            before_finish = self._before_finish
        # Do not hold the handle lock during I/O or listener callbacks.
        if release is not None:
            try:
                release()
            except Exception:
                logger.exception("could not release pending input for %s", self.run_id)
        try:
            if before_finish is not None:
                terminal = before_finish(terminal) or terminal
        except BaseException as exc:
            terminal = replace(
                terminal,
                outcome=RunOutcome.FAILED,
                turn_status=TurnStatus.FAILED,
                reason_code=run_failure_reason_code(exc, default="run_terminal_persist_failed"),
                error=exc,
            )
        with self._lock:
            self._terminal = terminal
            self._before_finish = None
            self._on_cancel = None
            self._status = RunStatus.TERMINAL
            self._version += 1
            self._terminal_event.set()
            self._changes.append(self._snapshot_locked())
        self._output.close()
        self.publish_changes()
        return True

    def events(self) -> Iterator[object]:
        try:
            yield from self._output.read(block=True)
        finally:
            self.abandon_consumer()

    def poll_events(self) -> Iterator[object | None]:
        """Yield None when a network reader should await wait_readable()."""
        try:
            yield from self._output.read(block=False)
        finally:
            self.abandon_consumer()

    async def wait_readable(self) -> None:
        await self._output.wait_readable()

    def consumer_stall_seconds(self) -> float | None:
        return self._output.stall_seconds()

    def abandon_consumer(self) -> None:
        if (
            self._output.detach()
            and self.request.consumer_abandon_policy is ConsumerAbandonPolicy.CANCEL
        ):
            self.cancel(CancelReason.CONSUMER_ABANDONED)

    def wait(self, timeout: float | None = None) -> RunTerminal | None:
        if not self._terminal_event.wait(timeout):
            return None
        return self.terminal

    def _snapshot_locked(self) -> RunSnapshot:
        terminal = self._terminal
        usage = terminal or self._retained_usage
        origin = self.request.metadata.get("protocol")
        if origin is None and self.request.event.__class__.__name__ == "SystemTriggerEvent":
            origin = "system_trigger"
        snapshot_type = RequestSnapshot if self._request_only else RunSnapshot
        return snapshot_type(
            run_id=self.request.run_id,
            session_id=self.request.session_id,
            status=self._status,
            outcome=terminal.outcome if terminal is not None else None,
            reason_code=terminal.reason_code if terminal is not None else "",
            channel=str(self.request.channel) if self.request.channel is not None else None,
            origin=origin if isinstance(origin, str) else None,
            control_scope=self.request.control_scope,
            created_at=self.request.created_at,
            started_at=self._started_at,
            finished_at=terminal.finished_at if terminal is not None else None,
            version=self._version,
            runtime_instance_id=self.request.runtime_instance_id,
            input_accepted=(
                True
                if self.request.input_buffer is not None
                and self.request.input_buffer.first_confirmed
                else self._input_accepted
            ),
            source_run_id=self.request.metadata.get("source_run_id"),
            root_run_id=self.request.metadata.get("root_run_id"),
            source_kind=getattr(self.request.event, "source_kind", None),
            presentation=getattr(self.request.event, "presentation", "conversation"),
            output_visibility=getattr(self.request.event, "output_visibility", "user"),
            turn_status=terminal.turn_status if terminal is not None else None,
            total_tool_calls=usage.total_tool_calls if usage is not None else 0,
            tool_call_items=usage.tool_call_items if usage is not None else 0,
            model_calls=usage.model_calls if usage is not None else 0,
            model_continuations=usage.model_continuations if usage is not None else 0,
            budget_dimension=usage.budget_dimension if usage is not None else None,
        )

    def publish_changes(self) -> None:
        """Drain versioned transitions in order, including changes made by a callback."""
        with self._lock:
            if self._publishing:
                return
            self._publishing = True
        while True:
            with self._lock:
                if not self._changes:
                    self._publishing = False
                    return
                snapshot = self._changes.popleft()
            if self._on_change is not None:
                try:
                    self._on_change(snapshot)
                except Exception:
                    logger.exception(
                        "failed to publish run %s version %s", self.run_id, snapshot.version
                    )
