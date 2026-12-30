"""Bounded execution of synchronous tools with deterministic result ordering."""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from ..tools.protocol import ToolResult
from ..tools.registry import ToolRegistry
from .control import (
    TOOL_INVOCATION_CONTROL_ARG,
    CommandWait,
    ToolInvocationCancelled,
    ToolInvocationControl,
)

ToolHookInvoker = Callable[[str, dict[str, Any], Callable[[], ToolResult]], ToolResult]
PreToolHook = Callable[[str, dict[str, Any]], ToolResult | None]
PostToolHook = Callable[[str, dict[str, Any], ToolResult], None]


class ToolExecutionKind(StrEnum):
    SERIAL = "serial"
    PARALLEL_READ = "parallel_read"


@dataclass(frozen=True)
class ExecutedToolCall:
    call: dict[str, Any]
    result: ToolResult
    duration_seconds: float


@dataclass(frozen=True)
class _Completed:
    result: ToolResult
    completed_at: float


@dataclass
class _Pending:
    call: dict[str, Any]
    public_args: dict[str, Any]
    future: Future[_Completed] | None
    started_at: float
    timeout_seconds: float
    immediate_result: ToolResult | None = None
    invoke: Callable[[], ToolResult] | None = None
    control: ToolInvocationControl | None = None


class ToolBatchExecutor:
    def __init__(self, max_workers: int) -> None:
        self._max_workers = max_workers
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="agent-tool")

    def parallel_batch_count(
        self,
        calls: list[dict[str, Any]],
        *,
        registry: ToolRegistry | None,
        force_serial: bool = False,
    ) -> int:
        """Return the number of batches that will actually have parallel capacity."""

        if self._max_workers < 2:
            return 0
        return sum(
            len(batch) > 1 for batch in self._batches(calls, registry, force_serial=force_serial)
        )

    def execute(
        self,
        calls: list[dict[str, Any]],
        *,
        registry: ToolRegistry | None,
        default_timeout_seconds: float,
        invocation_args: Callable[[str, dict[str, Any], str], dict[str, Any]],
        cancel_check: Callable[[], None] | None = None,
        worker_check: Callable[[], None] | None = None,
        on_command_wait: Callable[[CommandWait, str], None] | None = None,
        collected: list[ExecutedToolCall] | None = None,
        legacy_hook_invoker: ToolHookInvoker | None = None,
        pre_hook: PreToolHook | None = None,
        post_hook: PostToolHook | None = None,
        result_transform: Callable[[ToolResult], ToolResult] | None = None,
        dispatch: Callable[[Callable[[], Future[_Completed]]], Future[_Completed] | None]
        | None = None,
    ) -> list[ExecutedToolCall]:
        # The caller also needs the confirmed prefix when a later call is stopped.
        results: list[ExecutedToolCall] = collected if collected is not None else []
        for batch in self._batches(calls, registry, force_serial=legacy_hook_invoker is not None):
            pending: list[_Pending] = []
            batch_start = len(results)
            try:
                for call in batch:
                    if cancel_check is not None:
                        cancel_check()
                    pending.append(
                        self._prepare(
                            call,
                            registry=registry,
                            default_timeout_seconds=default_timeout_seconds,
                            invocation_args=invocation_args,
                            worker_check=worker_check,
                            legacy_hook_invoker=legacy_hook_invoker,
                            pre_hook=pre_hook,
                        )
                    )
                # Hooks can outlive a cancel request. Recheck before submitting
                # each body, not only later while waiting for its result.
                for item in pending:
                    if cancel_check is not None:
                        cancel_check()
                    if item.immediate_result is None:
                        assert item.invoke is not None
                        item.started_at = time.monotonic()
                        invoke = item.invoke

                        def submit(invoke: Callable[[], ToolResult] = invoke) -> Future[_Completed]:
                            return self._pool.submit(self._invoke_completed, invoke)

                        item.future = dispatch(submit) if dispatch is not None else submit()
                        if item.future is None:
                            item.immediate_result = ToolResult(
                                text="用户补充了新信息，本次工具调用在派发前中止，尚未执行。",
                                is_error=True,
                                meta={
                                    "error_kind": "superseded_before_dispatch",
                                    "executed": False,
                                },
                            )
                        item.invoke = None
                for item in pending:
                    result = self._finish(item, cancel_check, on_command_wait)
                    if result_transform is not None:
                        result = replace(result, result=result_transform(result.result))
                    results.append(result)
                    if post_hook is not None and legacy_hook_invoker is None:
                        post_hook(item.call["name"], item.public_args, result.result)
            except BaseException as exc:
                cancellation = getattr(exc, "cancellation", None)
                first_uncollected = (
                    len(results) - batch_start
                    if collected is not None and cancellation
                    else len(pending)
                )
                # Freeze the set of completed calls before cancellation callbacks
                # can release a blocked worker and make a late success look timely.
                ready = {
                    index: self._finish(item, None)
                    for index, item in enumerate(pending)
                    if index >= first_uncollected
                    and item.future is not None
                    and item.future.done()
                    and not item.future.cancelled()
                    and item.future.exception() is None
                }
                # Cancel every in-flight sibling, including reads whose result
                # has not yet reached the ordered result collector.
                for index, item in enumerate(pending):
                    progress = (
                        item.control.cancel_and_snapshot("run_cancelled") if item.control else None
                    )
                    if item.future is not None:
                        item.future.cancel()
                    if index in ready:
                        results.append(ready[index])
                    elif index >= first_uncollected and progress is not None:
                        reason = str(getattr(cancellation, "reason", type(exc).__name__))
                        results.append(self._cancelled_result(item, progress, reason))
                raise
        return results

    def _prepare(
        self,
        call: dict[str, Any],
        *,
        registry: ToolRegistry | None,
        default_timeout_seconds: float,
        invocation_args: Callable[[str, dict[str, Any], str], dict[str, Any]],
        worker_check: Callable[[], None] | None,
        legacy_hook_invoker: ToolHookInvoker | None,
        pre_hook: PreToolHook | None,
    ) -> _Pending:
        name = call["name"]
        public_args = call["args"]
        started_at = time.monotonic()
        timeout = default_timeout_seconds
        tool: object | None = None
        if registry is not None:
            try:
                tool = registry.get(name)
                configured = getattr(tool, "timeout_seconds", timeout)
                if isinstance(configured, (int, float)) and configured > 0:
                    timeout = float(configured)
            except Exception:
                pass
        if pre_hook is not None and legacy_hook_invoker is None:
            blocked = pre_hook(name, public_args)
            if blocked is not None:
                return _Pending(call, public_args, None, started_at, timeout, blocked)

        control = ToolInvocationControl(worker_check)
        inject_control = getattr(tool, "supports_invocation_control", False) is True

        def invoke() -> ToolResult:
            def raw() -> ToolResult:
                if registry is None:
                    return ToolResult(
                        text=f"工具 {name!r} 不可用：当前会话未配置工具集",
                        is_error=True,
                        meta={"error_kind": "unavailable"},
                    )
                try:
                    control.check_cancelled()
                    tool_call_id = str(call.get("event_id") or call.get("id") or "")
                    args = invocation_args(name, public_args, tool_call_id)
                    if inject_control:
                        args[TOOL_INVOCATION_CONTROL_ARG] = control
                    with control.bind():
                        return registry.invoke(name, args)
                except Exception as exc:
                    if isinstance(exc, ToolInvocationCancelled) and worker_check is not None:
                        # Preserve the owning run's stop reason across the worker boundary.
                        worker_check()
                    return ToolResult(
                        text=f"工具 {name!r} 执行出错: {exc}",
                        is_error=True,
                        meta={"error_kind": "internal_error", "exception_type": type(exc).__name__},
                    )

            if worker_check is not None:
                worker_check()
            return legacy_hook_invoker(name, public_args, raw) if legacy_hook_invoker else raw()

        return _Pending(
            call, public_args, None, started_at, timeout, invoke=invoke, control=control
        )

    def _finish(
        self,
        pending: _Pending,
        cancel_check: Callable[[], None] | None,
        on_command_wait: Callable[[CommandWait, str], None] | None = None,
    ) -> ExecutedToolCall:
        if pending.immediate_result is not None:
            return ExecutedToolCall(
                pending.call, pending.immediate_result, time.monotonic() - pending.started_at
            )
        assert pending.future is not None
        while True:
            deadline = (
                pending.started_at
                + pending.timeout_seconds
                + (pending.control.recovery_wait_seconds if pending.control is not None else 0.0)
            )
            if cancel_check is not None:
                cancel_check()
            if (
                on_command_wait is not None
                and pending.control is not None
                and (wait := pending.control.command_wait) is not None
                and not pending.future.done()
                and time.monotonic() < deadline
            ):
                # The owner has just pumped input. The worker still owns the command
                # and may finish (or time out) while the owner responds.
                on_command_wait(wait, pending.call.get("event_id") or pending.call["id"])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if pending.future.done():
                    completed = pending.future.result()
                    if completed.completed_at <= deadline:
                        return ExecutedToolCall(
                            pending.call,
                            completed.result,
                            completed.completed_at - pending.started_at,
                        )
                return self._timeout_result(pending)
            try:
                completed = pending.future.result(timeout=min(remaining, 0.05))
                # Recovery may reserve its allowance while result() is waiting.
                deadline = (
                    pending.started_at
                    + pending.timeout_seconds
                    + (
                        pending.control.recovery_wait_seconds
                        if pending.control is not None
                        else 0.0
                    )
                )
                if completed.completed_at > deadline:
                    return self._timeout_result(pending)
                return ExecutedToolCall(
                    pending.call,
                    completed.result,
                    completed.completed_at - pending.started_at,
                )
            except TimeoutError:
                continue

    @staticmethod
    def _cancelled_result(pending: _Pending, progress: ToolResult, reason: str) -> ExecutedToolCall:
        result = replace(
            progress,
            meta={
                "executed": "unknown",
                "semantic_status": "unknown",
                **progress.meta,
                "error_kind": "run_cancelled",
                "transaction_status": "interrupted",
                "result_origin": "runtime_cancellation",
                "reason_code": reason,
            },
        )
        return ExecutedToolCall(pending.call, result, time.monotonic() - pending.started_at)

    @staticmethod
    def _timeout_result(pending: _Pending) -> ExecutedToolCall:
        assert pending.future is not None
        progress = pending.control.cancel_and_snapshot("tool_timeout") if pending.control else None
        pending.future.cancel()
        result = ToolResult(
            text=progress.text
            if progress is not None
            else "工具在限定时间内没有返回，未取得可用证据。",
            is_error=True,
            meta={
                **(progress.meta if progress is not None else {}),
                "error_kind": "timeout",
                "underlying_cancelled": pending.future.cancelled(),
            },
        )
        return ExecutedToolCall(pending.call, result, pending.timeout_seconds)

    @staticmethod
    def _invoke_completed(invoke: Callable[[], ToolResult]) -> _Completed:
        return _Completed(invoke(), time.monotonic())

    @staticmethod
    def _batches(
        calls: list[dict[str, Any]], registry: ToolRegistry | None, *, force_serial: bool
    ) -> list[list[dict[str, Any]]]:
        if force_serial:
            return [[call] for call in calls]
        batches: list[list[dict[str, Any]]] = []
        parallel: list[dict[str, Any]] = []
        for call in calls:
            kind = ToolExecutionKind.SERIAL
            if registry is not None:
                try:
                    kind = ToolExecutionKind(
                        getattr(registry.get(call["name"]), "execution_kind", "serial")
                    )
                except Exception:
                    kind = ToolExecutionKind.SERIAL
            if kind is ToolExecutionKind.PARALLEL_READ:
                parallel.append(call)
                continue
            if parallel:
                batches.append(parallel)
                parallel = []
            batches.append([call])
        if parallel:
            batches.append(parallel)
        return batches
