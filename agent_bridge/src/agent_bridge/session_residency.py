"""Connect idle retention to authoritative scheduler, approval and command state."""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext

from agent.runtime import SessionBusyError

from .assembly import BridgeRuntime

logger = logging.getLogger(__name__)


def sweep(runtime: BridgeRuntime) -> tuple[str, ...]:
    manager = runtime.persistent_session_manager
    agent_runtime = runtime.agent_runtime
    policy = runtime.session_residency
    reserved = manager.trim_recovery_caches(policy.budget)
    if runtime.session_search_service is not None:
        reserved += runtime.session_search_service.trim(max(0, policy.budget - reserved))
    residents = manager.resident_states()
    revisions = {sid: manager.resident_revision(state) for sid, state in residents.items()}

    def protected(sid: str) -> bool:
        if agent_runtime is not None and agent_runtime.list_run_snapshots(
            session_ids=(sid,),
            include_recent_terminal=False,
        ):
            return True
        if runtime.approval_broker is not None and runtime.approval_broker.pending_for_session(sid):
            return True
        if runtime.command_runtime is not None and any(
            not process.terminal() for process in runtime.command_runtime.snapshots(session_id=sid)
        ):
            return True
        return manager.has_unresolved_tool_transactions(sid)

    def release(sid: str, expected: object) -> bool:
        try:
            with (
                agent_runtime.try_reserve_session_mutation(sid) if agent_runtime else nullcontext(),
                runtime.turn_coordinator.try_hold(sid),
            ):
                if protected(sid):
                    return False
                # The scheduler may have completed while its wake record is still
                # being finalized. Do not retire the inner session in that gap.
                if (
                    manager.resident_is_background(expected)
                    and runtime.companionship is not None
                    and not runtime.companionship.update_idle()
                ):
                    return False
                return manager.release_idle_runtime(sid, expected, revision=revisions[sid])
        except SessionBusyError:
            return False

    return policy.sweep(
        residents,
        protected=protected,
        size=manager.resident_size,
        release=release,
        revision=manager.resident_revision,
        extra_bytes=reserved,
        retire=lambda state: manager.retire_on_idle(state) or manager.resident_is_background(state),
    )


async def maintain(runtime: BridgeRuntime, stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            await asyncio.wait_for(stopping.wait(), timeout=5)
        except TimeoutError:
            try:
                await asyncio.to_thread(sweep, runtime)
            except Exception:
                logger.exception("idle session reclamation failed")
