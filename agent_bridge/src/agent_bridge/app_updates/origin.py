"""Check one applied command and the exact receipts needed for a safe restart."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from agent.approvals.origin import has_owner_route, matches_owner_receipt
from agent.runtime.models import RunOutcome, RunStatus, TurnStatus
from agent.sessions.errors import SessionHistoryChanged, SessionPersistError
from agent.sessions.events import USER_INPUT_EVENT_TYPES
from agent.sessions.reading import EventFilter

from ..session_requests import SessionRequestService

if TYPE_CHECKING:
    from agent.sessions.events import Event
    from agent.sessions.reading import SessionRead

    from ..assembly import BridgeRuntime
    from ..protocols.im.state import IMSessionBinding

logger = logging.getLogger(__name__)
OriginState = Literal["running", "waiting", "ready", "cancelled", "paused", "checking_input"]


@dataclass(frozen=True)
class UpdateOrigin:
    session_id: str
    run_id: str
    call_id: str
    message_id: str
    surface: str
    binding: IMSessionBinding | None = None
    destination: str = ""

    @classmethod
    def capture(cls, runtime: BridgeRuntime, args: dict[str, Any]) -> UpdateOrigin:
        def required(name: str) -> str:
            value = args.get(f"__agent_friend_{name}")
            if not isinstance(value, str) or not value.strip():
                raise ValueError("app_update_not_authorized")
            return value

        if args.get("__agent_friend_user_initiated") is not True:
            raise ValueError("app_update_not_authorized")
        session_id = required("current_session_id")
        message_id = required("user_event_id")
        surface = required("interaction_surface")
        destination = args.get("__agent_friend_interaction_destination_id")
        if not has_owner_route(surface, destination):
            raise ValueError("app_update_not_authorized")
        binding = None
        if destination:
            if runtime.im_runtime is None:
                raise ValueError("app_update_not_authorized")
            binding = runtime.im_runtime.router.update_binding(session_id, message_id, destination)
            if binding is None or f"im:{binding.key.im_type}" != surface:
                raise ValueError("app_update_not_authorized")
        return cls(
            session_id,
            required("run_id"),
            required("tool_call_id"),
            message_id,
            surface,
            binding,
            destination or "",
        )

    def state(
        self,
        runtime: BridgeRuntime,
        *,
        previously_ready: bool = False,
        inquiries: dict[str, UpdateOrigin] | None = None,
    ) -> OriginState:
        # Dispatch and claim have no next poll. Give only these pure reads a
        # short retry budget. After admission the host already polls with a deadline.
        for delay in (0, 0.01, 0.03):
            if delay:
                time.sleep(delay)
            try:
                return self._read_state(runtime, previously_ready, inquiries)
            except (SessionHistoryChanged, SessionPersistError, PermissionError):
                if inquiries is not None:
                    break
            except Exception as exc:
                logger.warning("Update source verification unavailable (%s)", type(exc).__name__)
                return "cancelled"
        return "waiting"

    def _applied(self, read: SessionRead, receipt: Event) -> bool:
        if not matches_owner_receipt(
            receipt,
            run_id=self.run_id,
            surface=self.surface,
            destination=self.destination,
            binding_version=self.binding.updated_at.isoformat() if self.binding else None,
        ):
            return False
        checkpoint = read.applied_checkpoint_id(self.message_id)
        applied = read.event(checkpoint) if checkpoint else None
        return applied is not None and applied.meta.get("run_id") == self.run_id

    def _read_state(
        self,
        runtime: BridgeRuntime,
        previously_ready: bool,
        inquiries: dict[str, UpdateOrigin] | None,
    ) -> OriginState:
        agent = runtime.agent_runtime
        if agent is None:
            return "cancelled"
        instance = runtime.runtime_identity.bridge_instance_id
        run = agent.get_run_snapshot(self.run_id)
        if run is None:
            # Recent terminal snapshots may be evicted during a long download.
            if not previously_ready:
                return "cancelled"
        elif (
            run.origin != "human_input"
            or run.session_id != self.session_id
            or run.runtime_instance_id != instance
            or run.input_accepted is not True
            or run.status not in (RunStatus.RUNNING, RunStatus.TERMINAL)
            or (
                run.status == RunStatus.TERMINAL
                and (run.outcome != RunOutcome.COMPLETED or run.turn_status != TurnStatus.COMPLETED)
            )
        ):
            return "cancelled"
        im = runtime.im_runtime
        if self.binding and (im is None or not im.is_current(self.binding)):
            return "cancelled"
        running = run is not None and run.status == RunStatus.RUNNING
        if inquiries is not None and running:
            # The host accepted this exact input. Its own tool result and reply
            # are still being appended. No restart can be granted before terminal.
            return "running"
        reader = runtime.persistent_session_manager.reader
        with reader.snapshot(self.session_id) as read:
            if read.diagnostics.unhandled_tail_corruption:
                return "cancelled"
            if inquiries is None:
                receipt = read.latest_editable_input()
                if (
                    running
                    and receipt is not None
                    and receipt.uuid == self.message_id
                    and self._applied(read, receipt)
                ):
                    return "running"
                return "cancelled"
            # Read the original active receipt by ID. A later input cannot
            # replace it, nor can a later status query erase an earlier veto.
            rows = read.events(EventFilter(ids=(self.message_id,)), limit=1)
            if not rows or not self._applied(read, rows[0][1]):
                return "cancelled"
            reply = self._reply(read)
            if reply is None:
                return "cancelled"
            subsequent = read.events(
                EventFilter(kinds=USER_INPUT_EVENT_TYPES, after=rows[0][0]),
                limit=len(inquiries) + 1,
            )
            pending: list[tuple[UpdateOrigin, Event]] = []
            following: OriginState = "ready"
            for _, later in subsequent:
                other = inquiries.get(later.uuid)
                later_run = agent.get_run_snapshot(str(later.meta.get("run_id") or ""))
                if later_run and later_run.status != RunStatus.TERMINAL:
                    following = "checking_input"
                    break
                if (
                    other is None
                    or not other._applied(read, later)
                    or (other.binding and (im is None or not im.is_current(other.binding)))
                    or not other._only_progress(read)
                ):
                    following = "paused"
                    break
                answer = other._reply(read)
                if answer is None:
                    following = "paused"
                    break
                pending.append((other, answer))
        original = self._delivery(runtime, reply)
        if original != "ready":
            return original
        for inquiry, answer in pending:
            delivered = inquiry._delivery(runtime, answer)
            if delivered != "ready":
                return "checking_input" if delivered == "waiting" else "paused"
        return following

    def _only_progress(self, read: SessionRead) -> bool:
        # A host-verified status command (including a coalesced install) must
        # not implicitly approve a turn that also asked for other side effects.
        seen = False
        for call in read.run_events(self.run_id, "tool_call_request"):
            if call.payload.get("tool_name") != "manage_app_update" or call.payload.get(
                "args"
            ) not in ({"action": "status"}, {"action": "install"}):
                return False
            seen = True
        return seen

    def _reply(self, read: SessionRead) -> Event | None:
        # Commentary emitted before the tool returned is not its final reply.
        reply = next(
            read.run_events(
                self.run_id,
                "assistant_message",
                reverse=True,
                after=read.latest_run_position(self.run_id, "tool_call_result"),
            ),
            None,
        )
        if (
            reply is None
            or reply.meta.get("reply_to_user_message_id") != self.message_id
            or reply.payload.get("partial")
            or reply.payload.get("phase") == "commentary"
            or not str(reply.payload.get("content") or "").strip()
        ):
            return None
        return reply

    def _delivery(self, runtime: BridgeRuntime, reply: Event) -> OriginState:
        terminal = SessionRequestService.persisted_terminal(
            runtime,
            self.session_id,
            self.run_id,
            runtime_instance_id=runtime.runtime_identity.bridge_instance_id,
        )
        if terminal is None:
            return "waiting"
        if terminal[0] != "completed":
            return "cancelled"
        if self.binding:
            im = runtime.im_runtime
            segment = reply.meta.get("assistant_segment_id")
            if im is None or not segment:
                return "cancelled"
            # Other QQ activity is checked separately by BridgeUpdateGuard.
            if not im.router.update_reply_confirmed(
                self.binding, self.run_id, self.message_id, segment
            ):
                return "waiting"
        return "ready"
