"""Append-only reconciliation for tool transactions orphaned by runtime loss."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from threading import Event as ThreadEvent
from threading import Lock
from time import monotonic
from typing import Literal, Protocol
from uuid import uuid4

from .errors import SessionWriterConflictError
from .events import Event
from .query import CancelCheck, check_cancel
from .reading.maintenance import maintenance_session
from .reading.turns import RecoveredEvents
from .recovery_scan import RecoverySource
from .session import Session
from .store import SessionStore, acquire_session_writer_lease, recovery_sources
from .tool_execution_evidence import (
    ToolExecutionEvidenceError,
    ToolExecutionEvidenceStore,
    render_interrupted_evidence,
)

logger = logging.getLogger(__name__)


class _StartupRecoveryStopped(Exception):
    pass


class _DeferStartupRead(Exception):
    """Release the background read before waiting for a foreground binding."""


_BindingStatus = Callable[
    ["ToolTransactionReconciler", str, datetime], Literal["idle", "binding", "resident"]
]


class RecoveryProbeOutcome(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    LOST = "lost"
    UNKNOWN = "unknown"


class _MutationGuard(Protocol):
    def __call__(
        self, session_id: str, *, expected_created_at: datetime
    ) -> AbstractContextManager[Session | None]: ...


@dataclass(frozen=True)
class RecoveredToolResult:
    content: str
    is_error: bool
    process_status: str = "unknown"
    semantic_status: str = "unknown"
    executed: bool | None = None
    reason_code: str = "recovered_result"
    evidence_ref: str = ""


@dataclass(frozen=True)
class RecoveryProbe:
    outcome: RecoveryProbeOutcome
    result: RecoveredToolResult | None = None
    reason_code: str = ""


class ToolRecoveryAdapter(Protocol):
    def probe(
        self,
        *,
        session_id: str,
        run_id: str,
        request: Event,
        checkpoint: Event | None,
    ) -> RecoveryProbe: ...


@dataclass(frozen=True)
class ReconciliationReport:
    session: Session
    interrupted_tool_calls: int = 0
    recovered_tool_calls: int = 0
    reattachable_tool_calls: int = 0
    unknown_tool_calls: int = 0
    appended_run_terminals: int = 0


@dataclass(frozen=True)
class ReconciliationSummary:
    """Startup task result: never retain a Session or exception traceback."""

    session_id: str
    interrupted_tool_calls: int = 0
    recovered_tool_calls: int = 0
    reattachable_tool_calls: int = 0
    unknown_tool_calls: int = 0
    appended_run_terminals: int = 0
    failed: bool = False


@dataclass
class _Transactions:
    requests: dict[tuple[str, str], Event]
    results: set[tuple[str, str]]
    checkpoints: dict[tuple[str, str], Event]
    terminal_runs: set[str]
    prior_owner_runs: set[str]
    observed_runs: set[str]
    active: list[Event]

    def ready_to_close(self, touched_runs: set[str]) -> set[str]:
        """Exclude closed owners before checking for unpaired tools, in one pass."""
        closing = (touched_runs | self.prior_owner_runs) - self.terminal_runs
        if closing:
            closing.difference_update(key[0] for key in self.requests if key not in self.results)
        return closing

    def needs_recovery(self) -> bool:
        return bool(
            self.requests.keys() - self.results or self.prior_owner_runs - self.terminal_runs
        )


class ToolTransactionReconciler:
    """Close only transactions that have decisive loss or recovered results."""

    def __init__(
        self,
        store: SessionStore,
        *,
        runtime_instance_id: str,
        adapters: dict[str, ToolRecoveryAdapter] | None = None,
        tool_execution_evidence_store: ToolExecutionEvidenceStore | None = None,
    ) -> None:
        self._store = store
        self._runtime_instance_id = runtime_instance_id
        self._adapters = dict(adapters or {})
        self._tool_execution_evidence_store = tool_execution_evidence_store
        self._locks_guard = Lock()
        self._session_locks: dict[str, Lock] = {}
        self._terminal_observers: list[Callable[[Session, Event], None]] = []
        self._turn_observers: list[Callable[[Session, Event, RecoveredEvents], None]] = []

    def add_recovered_turn_observer(
        self, observer: Callable[[Session, Event, RecoveredEvents], None]
    ) -> None:
        self._turn_observers.append(observer)

    def add_terminal_observer(self, observer: Callable[[Session, Event], None]) -> None:
        self._terminal_observers.append(observer)

    def reconcile_session(
        self,
        session_id: str,
        *,
        cancel_check: CancelCheck = None,
        loaded_session: Session | None = None,
    ) -> ReconciliationReport:
        lock = self._session_lock(session_id)
        while True:
            check_cancel(cancel_check)
            if lock.acquire(timeout=0.05):
                break
        try:
            return self._reconcile_session_once(
                session_id, cancel_check=cancel_check, loaded_session=loaded_session
            )
        finally:
            lock.release()

    def reconcile_known_sessions(
        self,
        *,
        mutation: _MutationGuard | None = None,
        stopping: ThreadEvent | None = None,
        binding_status: _BindingStatus | None = None,
    ) -> tuple[ReconciliationSummary, ...]:
        """Best-effort startup scan sharing the same per-session idempotency guard."""

        def check_stopping() -> None:
            if stopping is not None and stopping.is_set():
                raise _StartupRecoveryStopped

        cancel_check = check_stopping if stopping is not None else None
        reports: list[ReconciliationSummary] = []
        deferred: list[RecoverySource] = []

        def inspect(source: RecoverySource, *, allow_defer: bool) -> None:
            try:
                if binding_status is not None:
                    state = binding_status(self, source.session_id, source.created_at)
                    if state == "resident":
                        reports.append(ReconciliationSummary(source.session_id))
                        return
                    if state == "binding" and allow_defer:
                        deferred.append(source)
                        return
                reports.append(
                    self._reconcile_summary(
                        source, mutation, cancel_check, binding_status if allow_defer else None
                    )
                )
            except _DeferStartupRead:
                deferred.append(source)
            except _StartupRecoveryStopped:
                raise
            except Exception:
                reports.append(ReconciliationSummary(source.session_id, failed=True))
                logger.exception(
                    "tool transaction background reconciliation failed session_id=%s",
                    source.session_id,
                )

        try:
            check_stopping()
            # Stream one journal at a time; recovery does not need navigation order or activity.
            for source in recovery_sources(self._store, cancel_check):
                inspect(source, allow_defer=True)
            # No reader or lease is retained here. Drain other sessions first,
            # then give all concurrent bindings one bounded grace period.
            deadline = monotonic() + 30
            stop = stopping or ThreadEvent()
            while deferred:
                pending, deferred = deferred, []
                for source in pending:
                    check_stopping()
                    inspect(source, allow_defer=monotonic() < deadline)
                if deferred and stop.wait(0.05):
                    break
        except _StartupRecoveryStopped:
            pass
        return tuple(reports)

    def _reconcile_summary(
        self,
        source: RecoverySource,
        mutation: _MutationGuard | None,
        cancel_check: CancelCheck,
        binding_status: _BindingStatus | None = None,
    ) -> ReconciliationSummary:
        # Scope the full result to this call, including the last scanned session.
        session_id = source.session_id
        check_cancel(cancel_check)
        if source.already_checked():
            return ReconciliationSummary(session_id)
        next_check = monotonic() + 0.025

        def check_reader() -> None:
            nonlocal next_check
            check_cancel(cancel_check)
            now = monotonic()
            if binding_status is not None and now >= next_check:
                next_check = now + 0.025
                if binding_status(self, session_id, source.created_at) != "idle":
                    raise _DeferStartupRead

        # Deferral applies only to the speculative read. Once mutation begins
        # only shutdown can interrupt reconciliation.
        reader_check = check_reader if binding_status is not None else cancel_check
        session = maintenance_session(
            self._store,
            session_id,
            purpose="tool_transaction_recovery",
            verify_source=True,
            cancel_check=reader_check,
        )
        if session.session_id != session_id or session.created_at != source.created_at:
            raise SessionWriterConflictError("会话已重建，旧恢复任务不能继续")
        work = self._transactions(session, reader_check)
        if not work.needs_recovery():
            if (
                not session.load_diagnostics.parse_error_count
                and work.observed_runs <= work.terminal_runs
            ):
                source.remember(session)
            return ReconciliationSummary(session_id)
        check_cancel(cancel_check)
        with ExitStack() as owner:
            if mutation is not None:
                resident = owner.enter_context(
                    mutation(session_id, expected_created_at=session.created_at)
                )
                if resident is not None:
                    # Runtime binding already reconciled the previous owner.
                    # Let the live executor finish its own pending operations.
                    return ReconciliationSummary(session_id)
            else:
                lease = acquire_session_writer_lease(self._store, session_id)
                owner.callback(lease.release)
            if source.journal is not None and not source.still_current():
                # The writer may have replaced an earlier view while preserving size and mtime.
                session = maintenance_session(
                    self._store,
                    session_id,
                    purpose="tool_transaction_recovery",
                    verify_source=True,
                    cancel_check=cancel_check,
                )
                if session.created_at != source.created_at or session.session_id != session_id:
                    raise SessionWriterConflictError("会话已重建，旧恢复任务不能继续")
            report = self.reconcile_session(
                session_id, loaded_session=session, cancel_check=cancel_check
            )
        return ReconciliationSummary(
            session_id=session_id,
            interrupted_tool_calls=report.interrupted_tool_calls,
            recovered_tool_calls=report.recovered_tool_calls,
            reattachable_tool_calls=report.reattachable_tool_calls,
            unknown_tool_calls=report.unknown_tool_calls,
            appended_run_terminals=report.appended_run_terminals,
        )

    def _session_lock(self, session_id: str) -> Lock:
        with self._locks_guard:
            return self._session_locks.setdefault(session_id, Lock())

    def needs_reconciliation(self, session: Session, cancel_check: CancelCheck = None) -> bool:
        return self._transactions(session, cancel_check).needs_recovery()

    def _transactions(self, session: Session, cancel_check: CancelCheck) -> _Transactions:
        requests: dict[tuple[str, str], Event] = {}
        results: set[tuple[str, str]] = set()
        checkpoints: dict[tuple[str, str], Event] = {}
        terminal_runs: set[str] = set()
        request_aliases: dict[tuple[str, str], tuple[str, str]] = {}
        prior_owner_runs: set[str] = set()
        observed_runs: set[str] = set()

        active = session.active_events
        for event in active:
            check_cancel(cancel_check)
            run_id = self._run_id(event)
            if event.type == "run_started":
                started = event.payload.get("run_id")
                owner = event.meta.get("owner_runtime_instance_id")
                if isinstance(started, str) and started:
                    observed_runs.add(started)
                    if owner and owner != self._runtime_instance_id:
                        prior_owner_runs.add(started)
                continue
            if event.type == "run_terminal":
                payload_run_id = event.payload.get("run_id")
                if isinstance(payload_run_id, str) and payload_run_id:
                    terminal_runs.add(payload_run_id)
                continue
            if event.type != "tool_call_request" or not run_id:
                continue
            provider_call_id = event.payload.get("tool_call_id")
            event_call_id = event.payload.get("event_tool_call_id")
            transaction_id = event_call_id or provider_call_id
            if not isinstance(transaction_id, str) or not transaction_id:
                continue
            key = (run_id, transaction_id)
            requests[key] = event
            if isinstance(provider_call_id, str) and provider_call_id:
                request_aliases[(run_id, provider_call_id)] = key

        for event in active:
            check_cancel(cancel_check)
            if event.type not in {"tool_call_result", "tool_execution_checkpoint"}:
                continue
            run_id = self._run_id(event)
            transaction_id = (
                event.payload.get("event_tool_call_id")
                if event.type == "tool_call_result"
                else None
            ) or event.payload.get("tool_call_id")
            if not run_id or not isinstance(transaction_id, str) or not transaction_id:
                continue
            raw_key = (run_id, transaction_id)
            key = raw_key if raw_key in requests else request_aliases.get(raw_key, raw_key)
            if event.type == "tool_call_result":
                results.add(key)
            else:
                checkpoints[key] = event

        for (run_id, _), request in requests.items():
            observed_runs.add(run_id)
            owner = request.meta.get("owner_runtime_instance_id")
            if owner and owner != self._runtime_instance_id:
                prior_owner_runs.add(run_id)
        return _Transactions(
            requests, results, checkpoints, terminal_runs, prior_owner_runs, observed_runs, active
        )

    def _reconcile_session_once(
        self,
        session_id: str,
        *,
        cancel_check: CancelCheck = None,
        loaded_session: Session | None = None,
    ) -> ReconciliationReport:
        can_reuse = getattr(self._store, "can_reuse_loaded", None)
        # Check inside the reconciliation guard, after the manager's writer lease.
        if (
            loaded_session is not None
            and loaded_session.session_id == session_id
            and callable(can_reuse)
            and can_reuse(loaded_session)
        ):
            session = loaded_session
        else:
            session = maintenance_session(
                self._store,
                session_id,
                purpose="tool_transaction_recovery",
                raw=True,
                cancel_check=cancel_check,
            )
            if loaded_session is not None and session.created_at != loaded_session.created_at:
                raise SessionWriterConflictError("会话已重建，旧恢复任务不能继续")
        work = self._transactions(session, cancel_check)
        requests, results = work.requests, work.results
        interrupted = 0
        recovered = 0
        reattachable = 0
        unknown = 0
        touched_runs: set[str] = set()

        for key, request in requests.items():
            check_cancel(cancel_check)
            if key in results:
                continue
            run_id, _tool_call_id = key
            checkpoint = work.checkpoints.get(key)
            adapter = self._adapters.get(str(request.payload.get("tool_name") or ""))
            probe = (
                adapter.probe(
                    session_id=session_id,
                    run_id=run_id,
                    request=request,
                    checkpoint=checkpoint,
                )
                if adapter is not None
                else self._default_probe(request, checkpoint)
            )
            check_cancel(cancel_check)
            if probe.outcome is RecoveryProbeOutcome.RUNNING:
                reattachable += 1
                continue
            if probe.outcome is RecoveryProbeOutcome.UNKNOWN:
                unknown += 1
                continue
            if probe.outcome is RecoveryProbeOutcome.COMPLETED and probe.result is not None:
                event = self._result_event(
                    request,
                    probe.result,
                    result_origin="host_recovered_result",
                )
                self._append(session, event)
                results.add(key)
                touched_runs.add(run_id)
                recovered += 1
                continue
            if probe.outcome is RecoveryProbeOutcome.LOST:
                result = self._interrupted_result_from_evidence(
                    session_id,
                    request,
                    checkpoint,
                )
                if result is None:
                    result = RecoveredToolResult(
                        content=(
                            "原宿主运行实例已丢失，无法继续该工具事务；"
                            "工具是否产生副作用及其领域结果均未知。"
                        ),
                        is_error=True,
                        process_status=(
                            "runtime_lost"
                            if checkpoint is not None
                            and checkpoint.payload.get("recovery_mode") == "resident_only"
                            else "unknown"
                        ),
                        semantic_status="unknown",
                        executed=None,
                        reason_code=probe.reason_code or "computer_or_owner_runtime_lost",
                    )
                event = self._result_event(
                    request,
                    result,
                    result_origin="host_reconciliation",
                    transaction_status="interrupted",
                )
                self._append(session, event)
                results.add(key)
                touched_runs.add(run_id)
                interrupted += 1

        appended_terminals = 0
        closing = work.ready_to_close(touched_runs)
        # Only tool results and terminal markers can be appended during this
        # reconciliation. They cannot change the source inputs of a lost run.
        turns = (
            RecoveredEvents.for_runs(
                work.active, closing, include_replies=False, cancel_check=cancel_check
            )
            if closing and self._turn_observers
            else {}
        )
        for run_id in sorted(closing):
            check_cancel(cancel_check)
            terminal = Event(
                type="run_terminal",
                uuid=str(uuid4()),
                ts=datetime.now(UTC),
                payload={
                    "run_id": run_id,
                    "status": "interrupted",
                    "reason_code": "computer_or_owner_runtime_lost",
                    "source": "startup_reconciliation",
                    "recovered": True,
                },
                meta={
                    "run_id": run_id,
                    "owner_runtime_instance_id": self._runtime_instance_id,
                },
            )
            self._append(session, terminal)
            for observer in tuple(self._terminal_observers):
                try:
                    observer(session, terminal)
                except Exception:
                    logger.exception("recovered terminal observer failed: %s", run_id)
            for observe_turn in tuple(self._turn_observers):
                try:
                    observe_turn(session, terminal, turns[run_id])
                except Exception:
                    logger.exception("recovered turn observer failed: %s", run_id)
            work.terminal_runs.add(run_id)
            appended_terminals += 1

        report = ReconciliationReport(
            session=session,
            interrupted_tool_calls=interrupted,
            recovered_tool_calls=recovered,
            reattachable_tool_calls=reattachable,
            unknown_tool_calls=unknown,
            appended_run_terminals=appended_terminals,
        )
        if any(
            (
                report.interrupted_tool_calls,
                report.recovered_tool_calls,
                report.reattachable_tool_calls,
                report.unknown_tool_calls,
                report.appended_run_terminals,
            )
        ):
            logger.info(
                "[RuntimeContinuity] orphan_reconciliation session_id=%s "
                "interrupted=%d recovered=%d reattachable=%d unknown=%d run_terminals=%d",
                session_id,
                report.interrupted_tool_calls,
                report.recovered_tool_calls,
                report.reattachable_tool_calls,
                report.unknown_tool_calls,
                report.appended_run_terminals,
            )
        return report

    def _default_probe(self, request: Event, checkpoint: Event | None) -> RecoveryProbe:
        owner = (
            str(checkpoint.meta.get("owner_runtime_instance_id") or "")
            if checkpoint is not None
            else str(request.meta.get("owner_runtime_instance_id") or "")
        )
        if owner == self._runtime_instance_id:
            return RecoveryProbe(RecoveryProbeOutcome.UNKNOWN, reason_code="current_owner_unknown")
        if checkpoint is not None and checkpoint.payload.get("recovery_mode") in {
            "queryable",
            "reattachable",
        }:
            return RecoveryProbe(
                RecoveryProbeOutcome.UNKNOWN,
                reason_code="recovery_adapter_unavailable",
            )
        return RecoveryProbe(
            RecoveryProbeOutcome.LOST,
            reason_code="computer_or_owner_runtime_lost",
        )

    def _interrupted_result_from_evidence(
        self,
        session_id: str,
        request: Event,
        checkpoint: Event | None,
    ) -> RecoveredToolResult | None:
        evidence_store = self._tool_execution_evidence_store
        if evidence_store is None or checkpoint is None:
            return None
        evidence_ref = checkpoint.payload.get("evidence_ref")
        operation_id = checkpoint.payload.get("operation_id")
        tool_name = request.payload.get("tool_name")
        run_id = self._run_id(request)
        tool_call_ids = {
            value
            for value in (
                request.payload.get("event_tool_call_id"),
                request.payload.get("tool_call_id"),
            )
            if isinstance(value, str) and value
        }
        if (
            not isinstance(evidence_ref, str)
            or not isinstance(operation_id, str)
            or not isinstance(tool_name, str)
            or tool_name not in {"exec_command", "host_process_start", "launch_desktop_application"}
            or not run_id
        ):
            return None
        try:
            evidence = evidence_store.load_for_transaction(
                session_id=session_id,
                evidence_ref=evidence_ref,
                run_id=run_id,
                tool_call_ids=tool_call_ids,
                operation_id=operation_id,
                tool_name=tool_name,
            )
        except ToolExecutionEvidenceError:
            logger.warning(
                "startup tool evidence rejected run_id=%s tool_call_id=%s evidence_ref=%s",
                run_id,
                next(iter(tool_call_ids), ""),
                evidence_ref,
                exc_info=True,
            )
            return None
        rendered = render_interrupted_evidence(evidence) if evidence is not None else None
        if rendered is None:
            return None
        if evidence is not None and evidence.kind == "application_launch":
            value = json.loads(rendered)
            accepted = value.get("status") == "accepted"
            return RecoveredToolResult(
                content=rendered,
                is_error=not accepted,
                process_status="not_managed",
                semantic_status="not_verified",
                executed=True if accepted else None,
                reason_code="persisted_application_launch",
                evidence_ref=evidence_ref,
            )
        return RecoveredToolResult(
            content=rendered,
            is_error=True,
            process_status="runtime_lost",
            semantic_status="unknown",
            executed=None,
            reason_code="computer_or_owner_runtime_lost",
            evidence_ref=evidence_ref,
        )

    def _result_event(
        self,
        request: Event,
        result: RecoveredToolResult,
        *,
        result_origin: str,
        transaction_status: str = "completed",
    ) -> Event:
        executed: bool | str = result.executed if result.executed is not None else "unknown"
        payload: dict[str, object] = {
            "tool_call_id": request.payload.get("tool_call_id", ""),
            "event_tool_call_id": request.payload.get("event_tool_call_id", ""),
            "tool_name": request.payload.get("tool_name", ""),
            "content": result.content,
            "is_error": result.is_error,
            "executed": executed,
            "authorization_requested": False,
            "error_code": result.reason_code if result.is_error else "",
            "transaction_status": transaction_status,
            "process_status": result.process_status,
            "semantic_status": result.semantic_status,
            "execution_state": executed,
            "result_origin": result_origin,
            "reason_code": result.reason_code,
        }
        if result.evidence_ref:
            payload["evidence_ref"] = result.evidence_ref
        return Event(
            type="tool_call_result",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload=payload,
            meta={
                "run_id": self._run_id(request),
                "result_origin": result_origin,
                "owner_runtime_instance_id": self._runtime_instance_id,
            },
        )

    def _append(self, session: Session, event: Event) -> None:
        self._store.append_event(session.session_id, event)
        session.append(event)

    @staticmethod
    def _run_id(event: Event) -> str:
        run_id = event.meta.get("run_id")
        return run_id if isinstance(run_id, str) else ""


__all__ = [
    "ReconciliationReport",
    "RecoveredToolResult",
    "RecoveryProbe",
    "RecoveryProbeOutcome",
    "ToolRecoveryAdapter",
    "ToolTransactionReconciler",
]
