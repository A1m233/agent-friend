"""Bind a native operation to one applied, still-current human input."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from agent.runtime.models import RunOutcome, RunStatus, TurnStatus

from ..session_requests import SessionRequestService

if TYPE_CHECKING:
    from ..assembly import BridgeRuntime
    from ..protocols.im.state import IMSessionBinding

logger = logging.getLogger(__name__)
OriginState = Literal["running", "waiting", "ready", "cancelled"]


@dataclass(frozen=True)
class UpdateOrigin:
    session_id: str
    run_id: str
    call_id: str
    message_id: str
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
        destination = args.get("__agent_friend_interaction_destination_id") or ""
        binding = None
        if surface == "im:qq" and runtime.im_runtime is not None:
            binding = runtime.im_runtime.router.update_binding(session_id, message_id, destination)
            if binding is None or binding.key.im_type != "qq":
                raise ValueError("app_update_not_authorized")
        elif surface != "desktop_chat" or destination:
            raise ValueError("app_update_not_authorized")
        return cls(
            session_id,
            required("run_id"),
            required("tool_call_id"),
            message_id,
            binding,
            destination,
        )

    def state(self, runtime: BridgeRuntime, *, previously_ready: bool = False) -> OriginState:
        try:
            return self._read_state(runtime, previously_ready)
        except Exception as exc:
            # A missing journal, unresolved binding or ambiguous send cannot authorize handoff.
            logger.warning("Update source verification unavailable (%s)", type(exc).__name__)
            return "cancelled"

    def _read_state(self, runtime: BridgeRuntime, previously_ready: bool) -> OriginState:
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
        reader = runtime.persistent_session_manager.reader
        with reader.snapshot(self.session_id) as read:
            receipt = read.latest_editable_input()
            if (
                read.diagnostics.unhandled_tail_corruption
                or receipt is None
                or receipt.type != "user_input_received"
                or receipt.uuid != self.message_id
                or receipt.meta.get("run_id") != self.run_id
                or receipt.payload.get("request_source")
                or not str(receipt.payload.get("content") or "").strip()
            ):
                return "cancelled"
            route = receipt.meta.get("input_route") or {}
            source = receipt.meta.get("input_source") or {}
            if (route.get("interaction_destination_id") or "") != self.destination:
                return "cancelled"
            if self.binding is None:
                if route.get("surface") != "desktop_chat" or source.get("kind"):
                    return "cancelled"
            elif (
                route.get("surface") != "im:qq"
                or source.get("kind") != "im"
                or source.get("platform") != "qq"
                or source.get("binding_version") != self.binding.updated_at.isoformat()
            ):
                return "cancelled"
            checkpoint = read.applied_checkpoint_id(self.message_id)
            applied = read.event(checkpoint) if checkpoint else None
            if applied is None or applied.meta.get("run_id") != self.run_id:
                return "cancelled"
            if run is not None and run.status == RunStatus.RUNNING:
                return "running"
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
                return "cancelled"
            segment = reply.meta.get("assistant_segment_id")
        terminal = SessionRequestService.persisted_terminal(
            runtime, self.session_id, self.run_id, runtime_instance_id=instance
        )
        if terminal is None:
            return "waiting"
        if terminal[0] != "completed":
            return "cancelled"
        if self.binding and im is not None:
            if im.router.pending_for_update():
                return "waiting"
            if not segment or not im.router.update_reply_confirmed(
                self.binding, self.run_id, self.message_id, segment
            ):
                return "cancelled"
        return "ready"
