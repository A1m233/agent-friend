from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, ClassVar, cast

import pytest
from agent.tool_runtime import (
    TOOL_INVOCATION_CONTROL_ARG,
    ToolBatchExecutor,
    ToolInvocationControl,
)
from agent.tools import Tool, ToolRegistry, ToolResult


@dataclass
class _SleepTool:
    tool_access: ClassVar[str] = "query"
    name: str
    delay: float
    execution_kind: str = "parallel_read"
    timeout_seconds: float = 1.0
    start_log: list[str] | None = None
    description: ClassVar[str] = "test"
    parameters_schema: ClassVar[dict[str, Any]] = {"type": "object"}

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        if self.start_log is not None:
            self.start_log.append(f"body:{self.name}")
        time.sleep(self.delay)
        return ToolResult(str(args["value"]))


@dataclass
class _ControlledTool:
    tool_access: ClassVar[str] = "service"
    cancelled: threading.Event
    name: str = "controlled"
    execution_kind: str = "serial"
    timeout_seconds: float = 0.02
    supports_invocation_control: bool = True
    description: ClassVar[str] = "test"
    parameters_schema: ClassVar[dict[str, Any]] = {"type": "object"}

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        control = args[TOOL_INVOCATION_CONTROL_ARG]
        assert isinstance(control, ToolInvocationControl)
        control.add_cancel_callback(lambda _reason: self.cancelled.set())
        self.cancelled.wait(1)
        return ToolResult("cancelled")


def _call(name: str, value: str) -> dict[str, Any]:
    return {"id": value, "event_id": f"event-{value}", "name": name, "args": {"value": value}}


def test_parallel_read_bodies_finish_faster_but_results_keep_call_order() -> None:
    registry = ToolRegistry(cast(list[Tool], [_SleepTool("a", 0.12), _SleepTool("b", 0.12)]))
    executor = ToolBatchExecutor(max_workers=2)
    started = time.monotonic()
    invocation_ids: list[str] = []

    def invocation_args(_name: str, args: dict[str, Any], tool_call_id: str) -> dict[str, Any]:
        invocation_ids.append(tool_call_id)
        return args

    results = executor.execute(
        [_call("a", "first"), _call("b", "second")],
        registry=registry,
        default_timeout_seconds=1,
        invocation_args=invocation_args,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.22
    assert [item.result.text for item in results] == ["first", "second"]
    assert sorted(invocation_ids) == ["event-first", "event-second"]


def test_serial_tool_is_a_barrier() -> None:
    registry = ToolRegistry(
        cast(
            list[Tool],
            [
                _SleepTool("a", 0.06),
                _SleepTool("serial", 0.06, execution_kind="serial"),
                _SleepTool("b", 0.06),
            ],
        )
    )
    executor = ToolBatchExecutor(max_workers=3)
    started = time.monotonic()
    executor.execute(
        [_call("a", "a"), _call("serial", "s"), _call("b", "b")],
        registry=registry,
        default_timeout_seconds=1,
        invocation_args=lambda _name, args, _tool_call_id: args,
    )
    assert time.monotonic() - started >= 0.16


def test_hooks_are_ordered_around_parallel_bodies() -> None:
    seen: list[str] = []
    registry = ToolRegistry(
        cast(
            list[Tool],
            [_SleepTool("a", 0.03, start_log=seen), _SleepTool("b", 0.01, start_log=seen)],
        )
    )
    executor = ToolBatchExecutor(max_workers=2)
    executor.execute(
        [_call("a", "a"), _call("b", "b")],
        registry=registry,
        default_timeout_seconds=1,
        invocation_args=lambda _name, args, _tool_call_id: args,
        pre_hook=lambda name, _args: seen.append(f"pre:{name}"),
        post_hook=lambda name, _args, _result: seen.append(f"post:{name}"),
    )
    assert seen[:2] == ["pre:a", "pre:b"]
    assert set(seen[2:4]) == {"body:a", "body:b"}
    assert seen[4:] == ["post:a", "post:b"]


def test_timeout_returns_error_and_discards_late_result() -> None:
    registry = ToolRegistry(cast(list[Tool], [_SleepTool("slow", 0.15, timeout_seconds=0.02)]))
    result = ToolBatchExecutor(max_workers=1).execute(
        [_call("slow", "late")],
        registry=registry,
        default_timeout_seconds=1,
        invocation_args=lambda _name, args, _tool_call_id: args,
    )[0]
    assert result.result.is_error
    assert result.result.meta["error_kind"] == "timeout"


def test_timeout_signals_cooperative_tool_control() -> None:
    cancelled = threading.Event()
    registry = ToolRegistry(cast(list[Tool], [_ControlledTool(cancelled)]))
    result = ToolBatchExecutor(max_workers=1).execute(
        [_call("controlled", "value")],
        registry=registry,
        default_timeout_seconds=1,
        invocation_args=lambda _name, args, _tool_call_id: args,
    )[0]
    assert result.result.meta["error_kind"] == "timeout"
    assert cancelled.wait(0.2)


@pytest.mark.parametrize("mode", ["partial", "broken", "success"])
def test_timeout_keeps_only_error_progress(mode: str) -> None:
    reasons: list[str] = []

    def progress(reason: str) -> ToolResult:
        reasons.append(reason)
        assert not tool.cancelled.is_set()
        if mode == "broken":
            raise ValueError("snapshot failed")
        return ToolResult("one dispatched", is_error=mode == "partial", meta={"sent_count": 1})

    class Partial(_ControlledTool):
        def invoke(self, args: dict[str, Any]) -> ToolResult:
            args[TOOL_INVOCATION_CONTROL_ARG].set_interruption_result(progress)
            return super().invoke(args)

    tool = Partial(threading.Event(), timeout_seconds=0.1)
    (item,) = ToolBatchExecutor(max_workers=1).execute(
        [_call(tool.name, "batch")],
        registry=ToolRegistry(cast(list[Tool], [tool])),
        default_timeout_seconds=1,
        invocation_args=lambda _name, args, _id: args,
    )
    result = item.result
    assert reasons == ["tool_timeout"]
    assert tool.cancelled.is_set()
    assert result.is_error and result.meta["error_kind"] == "timeout"
    if mode == "partial":
        assert result.text == "one dispatched"
        assert result.meta["sent_count"] == 1
    else:
        assert "one dispatched" not in result.text
        assert "sent_count" not in result.meta


def test_recovery_continues_original_tool_without_timeout_or_extra_invocation() -> None:
    calls: list[str] = []

    class Recovering(_ControlledTool):
        def invoke(self, args: dict[str, Any]) -> ToolResult:
            calls.append("original")
            control = args[TOOL_INVOCATION_CONTROL_ARG]
            control.reserve_recovery_wait()
            time.sleep(0.06)
            control.check_cancelled()
            return ToolResult("continued")

    registry = ToolRegistry(cast(list[Tool], [Recovering(threading.Event())]))
    result = ToolBatchExecutor(max_workers=1).execute(
        [_call("controlled", "value")],
        registry=registry,
        default_timeout_seconds=1,
        invocation_args=lambda _name, args, _id: args,
    )[0]
    assert result.result.text == "continued"
    assert calls == ["original"]


def test_parallel_completed_result_survives_wait_for_earlier_call() -> None:
    registry = ToolRegistry(
        cast(
            list[Tool],
            [
                _SleepTool("slow_first", 0.12, timeout_seconds=0.5),
                _SleepTool("fast_second", 0.01, timeout_seconds=0.05),
            ],
        )
    )
    results = ToolBatchExecutor(max_workers=2).execute(
        [_call("slow_first", "slow"), _call("fast_second", "fast")],
        registry=registry,
        default_timeout_seconds=1,
        invocation_args=lambda _name, args, _tool_call_id: args,
    )
    assert [item.result.text for item in results] == ["slow", "fast"]
    assert not results[1].result.is_error
    assert results[1].duration_seconds < 0.05


def test_parallel_late_result_still_times_out_when_observed_after_earlier_call() -> None:
    registry = ToolRegistry(
        cast(
            list[Tool],
            [
                _SleepTool("slow_first", 0.12, timeout_seconds=0.5),
                _SleepTool("late_second", 0.06, timeout_seconds=0.02),
            ],
        )
    )
    results = ToolBatchExecutor(max_workers=2).execute(
        [_call("slow_first", "slow"), _call("late_second", "late")],
        registry=registry,
        default_timeout_seconds=1,
        invocation_args=lambda _name, args, _tool_call_id: args,
    )
    assert results[1].result.is_error
    assert results[1].result.meta == {
        "error_kind": "timeout",
        "underlying_cancelled": False,
    }
    assert results[1].duration_seconds == pytest.approx(0.02)


def test_cancel_check_interrupts_waiting_for_a_tool() -> None:
    registry = ToolRegistry(cast(list[Tool], [_SleepTool("slow", 0.15)]))
    checks = 0

    def cancel_check() -> None:
        nonlocal checks
        checks += 1
        if checks >= 2:
            raise RuntimeError("cancelled-by-user")

    with pytest.raises(RuntimeError, match="cancelled-by-user"):
        ToolBatchExecutor(max_workers=1).execute(
            [_call("slow", "waiting")],
            registry=registry,
            default_timeout_seconds=1,
            invocation_args=lambda _name, args, _tool_call_id: args,
            cancel_check=cancel_check,
        )


def test_parallel_batch_diagnostic_counts_only_real_parallel_groups() -> None:
    registry = ToolRegistry(
        cast(
            list[Tool],
            [
                _SleepTool("a", 0),
                _SleepTool("serial", 0, execution_kind="serial"),
                _SleepTool("b", 0),
                _SleepTool("c", 0),
            ],
        )
    )
    calls = [_call("a", "a"), _call("serial", "s"), _call("b", "b"), _call("c", "c")]
    assert ToolBatchExecutor(max_workers=2).parallel_batch_count(calls, registry=registry) == 1
    assert ToolBatchExecutor(max_workers=1).parallel_batch_count(calls, registry=registry) == 0


def test_cancel_during_pre_hook_prevents_tool_body_start() -> None:
    cancelled = False
    bodies: list[str] = []
    registry = ToolRegistry(cast(list[Tool], [_SleepTool("a", 0, start_log=bodies)]))

    def pre_hook(name: str, args: dict[str, Any]) -> None:
        nonlocal cancelled
        cancelled = True

    def check() -> None:
        if cancelled:
            raise InterruptedError("cancelled")

    with pytest.raises(InterruptedError):
        ToolBatchExecutor(max_workers=1).execute(
            [_call("a", "a")],
            registry=registry,
            default_timeout_seconds=1,
            invocation_args=lambda _name, args, _id: args,
            pre_hook=pre_hook,
            cancel_check=check,
        )
    assert bodies == []


def test_cancellation_signals_all_parallel_tool_controls() -> None:
    started = threading.Barrier(3)
    stopped = [threading.Event(), threading.Event()]

    class Controlled(_ControlledTool):
        def invoke(self, args: dict[str, Any]) -> ToolResult:
            control = args[TOOL_INVOCATION_CONTROL_ARG]
            control.add_cancel_callback(lambda _reason: self.cancelled.set())
            started.wait(timeout=2)
            assert self.cancelled.wait(2)
            return ToolResult("cancelled")

    registry = ToolRegistry(
        cast(
            list[Tool],
            [
                Controlled(stopped[0], name="a", execution_kind="parallel_read", timeout_seconds=3),
                Controlled(stopped[1], name="b", execution_kind="parallel_read", timeout_seconds=3),
            ],
        )
    )

    def check() -> None:
        if started.n_waiting == 2:
            started.wait(timeout=2)
            raise InterruptedError("cancelled")

    with pytest.raises(InterruptedError):
        ToolBatchExecutor(max_workers=2).execute(
            [_call("a", "a"), _call("b", "b")],
            registry=registry,
            default_timeout_seconds=3,
            invocation_args=lambda _name, args, _id: args,
            cancel_check=check,
        )
    assert all(event.wait(1) for event in stopped)


def test_stop_keeps_parallel_result_already_waiting_for_collection() -> None:
    from agent.runtime.cancellation import CancellationToken, CancelReason, RunCancelled
    from agent.tool_runtime import ExecutedToolCall

    token = CancellationToken()
    entered = threading.Event()
    released = threading.Event()
    completed = threading.Event()
    collected: list[ExecutedToolCall] = []

    class Started(_ControlledTool):
        def invoke(self, args: dict[str, Any]) -> ToolResult:
            entered.set()
            return super().invoke(args)

    class Finished(_SleepTool):
        supports_invocation_control = True

        def invoke(self, args: dict[str, Any]) -> ToolResult:
            args[TOOL_INVOCATION_CONTROL_ARG].set_interruption_result(
                lambda reason: ToolResult(reason, is_error=True)
            )
            return super().invoke(args)

    submitted = 0

    def dispatch[T](submit: Callable[[], Future[T]]) -> Future[T]:
        nonlocal submitted
        future = submit()
        submitted += 1
        if submitted == 1:
            assert entered.wait(2)
        else:
            future.add_done_callback(lambda _: completed.set())
        return future

    registry = ToolRegistry(
        cast(
            list[Tool],
            [
                Started(released, execution_kind="parallel_read", timeout_seconds=3),
                Finished("finished", 0),
            ],
        )
    )
    executor = ToolBatchExecutor(max_workers=2)

    def check() -> None:
        if completed.is_set():
            token.cancel(CancelReason.EXPLICIT_REQUEST)
        token.raise_if_cancelled()

    with pytest.raises(RunCancelled):
        executor.execute(
            [_call("controlled", "a"), _call("finished", "b")],
            registry=registry,
            default_timeout_seconds=3,
            invocation_args=lambda _name, args, _tool_id: args,
            cancel_check=check,
            collected=collected,
            dispatch=dispatch,
        )
    assert released.wait(1)
    assert [(item.call["id"], item.result.text) for item in collected] == [("b", "b")]
