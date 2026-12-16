"""Independent commands must retain only their own Windows resources."""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from agent.command_runtime import CommandRuntime
from agent.command_runtime.exec_server import ExecServerClient
from agent.command_runtime.lifecycle.store import LifecycleRecord
from agent.command_runtime.models import CommandProcessSnapshot
from agent.command_runtime.runtime import CommandRuntimeError

pytestmark = pytest.mark.skipif(os.name != "nt", reason="owned Windows Job boundaries")
SERVER = Path(__file__).parent / "fixtures" / "fake_exec_server.py"


@pytest.fixture
def runtime(tmp_path: Path) -> Iterator[CommandRuntime]:
    rt = CommandRuntime(
        None,
        codex_home=tmp_path / "home",
        execution_root=tmp_path / "exec",
        lifecycle_dir=tmp_path / "lifecycle",
        exec_server_command=[sys.executable, str(SERVER)],
    )
    try:
        yield rt
    finally:
        rt.close()


def _start(rt: CommandRuntime, name: str, *, host: bool, live: bool) -> str:
    return rt.start_process(
        argv=("fake:streaming" if live else "fake:buffered",),
        workdir=rt.execution_root.parent,
        env={},
        mode="streaming" if live else "buffered",
        session_id=name,
        run_id=name,
        tool_call_id=name,
        sandbox=None if host else {"permissions": {"type": "managed"}},
    ).process_id


@pytest.mark.parametrize("host", [True, False], ids=["host", "sandbox"])
def test_timeout_settles_while_another_session_is_still_interactive(
    runtime: CommandRuntime, host: bool
) -> None:
    first = _start(runtime, "other", host=host, live=True)
    target = _start(runtime, "target", host=host, live=True)
    ended = runtime.terminate(
        target, session_id="target", run_id="target", reason="timeout", wait_for_terminal_seconds=2
    )
    assert (ended.status, ended.execution_result, ended.resource_state) == (
        "timed_out",
        "exited",
        "closed",
    )
    runtime.write(first, b"kept", session_id="other", run_id="other")
    kept = runtime.wait(first, session_id="other", run_id="other", timeout_seconds=3)
    assert kept.stdout_tail == b"input:kept" and kept.exit_code == 0


@pytest.mark.parametrize("host", [True, False], ids=["host", "sandbox"])
def test_unsettled_descendant_does_not_hold_later_commands(
    runtime: CommandRuntime, monkeypatch: pytest.MonkeyPatch, host: bool
) -> None:
    prior_gone = threading.Event()
    prior_closed = threading.Event()
    active = _start(runtime, "prior", host=host, live=True)
    owner = runtime._processes[active].client
    assert owner is not None
    idle = ExecServerClient.owned_scope_idle

    def observed(client: ExecServerClient) -> bool:
        if client is owner and not prior_gone.is_set():
            return False
        return idle(client)

    monkeypatch.setattr(ExecServerClient, "owned_scope_idle", observed)
    released: dict[str, threading.Event] = {"prior": prior_closed}

    def observe(snapshot: CommandProcessSnapshot) -> None:
        if snapshot.resource_state == "closed":
            released[snapshot.session_id].set()

    runtime.add_evidence_listener(observe)
    runtime.write(active, b"done", session_id="prior", run_id="prior")
    prior = runtime.wait(active, session_id="prior", run_id="prior", timeout_seconds=3)
    assert prior.exit_code == 0 and prior.resource_state == "unverified"
    executors = set()
    for i in range(12):
        name = f"later-{i}"
        settled = threading.Event()
        released[name] = settled
        pid = _start(runtime, name, host=host, live=False)
        result = runtime.wait(pid, session_id=name, run_id=name, timeout_seconds=3)
        assert result.exit_code == 0
        assert settled.wait(2), "successful command retained another job's descendant"
        executors.add(result.executor_instance_id)
        assert not prior_closed.is_set()
    assert prior.executor_instance_id not in executors
    assert len(executors) <= 2
    prior_gone.set()
    assert prior_closed.wait(4)


def test_host_stop_before_late_start_reaches_original_executor(
    runtime: CommandRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = runtime._ensure_host_client()
    request = client.request
    calls: list[tuple[str, str]] = []
    closed = threading.Event()

    def trace(method: str, params: dict[str, Any], **options: Any) -> Any:
        calls.append((method, params["processId"]))
        if method == "process/start":
            options["timeout_seconds"] = 0.05
        return request(method, params, **options)

    def observe(snapshot: CommandProcessSnapshot) -> None:
        if snapshot.process_id == "proc_late" and snapshot.resource_state == "closed":
            closed.set()

    runtime.add_evidence_listener(observe)
    monkeypatch.setattr(client, "request", trace)
    with pytest.raises(CommandRuntimeError) as unknown:
        runtime.start_process(
            process_id="proc_late",
            argv=("fake:delayed-rejection",),
            workdir=runtime.execution_root.parent,
            env={},
            mode="buffered",
            session_id="s",
            run_id="r",
            tool_call_id="t",
            sandbox=None,
        )
    assert unknown.value.code == "process_start_outcome_unknown"
    runtime.terminate("proc_late", session_id="s", run_id="r")
    assert not closed.is_set()
    client.notify("fixture/release-rejections", {"started": True})
    assert closed.wait(3), calls
    assert calls.count(("process/start", "proc_late")) == 1
    assert calls.count(("process/terminate", "proc_late")) == 2
    result = runtime.wait("proc_late", session_id="s", run_id="r", timeout_seconds=0)
    assert (result.execution_result, result.exit_code) == ("exited", 1)


@pytest.mark.parametrize("concurrency", [1, 2, 4, 8])
def test_observation_and_shutdown_do_not_rescan_history_for_each_executor(
    runtime: CommandRuntime, monkeypatch: pytest.MonkeyPatch, concurrency: int
) -> None:
    jobs = [_start(runtime, f"job-{i}", host=True, live=True) for i in range(concurrency)]
    records = runtime._lifecycle.records
    reads = 0

    def count(*, scope: str | None = None) -> tuple[LifecycleRecord, ...]:
        nonlocal reads
        reads += 1
        return records(scope=scope)

    monkeypatch.setattr(runtime._lifecycle, "records", count)
    runtime._observe_executor_resources()
    assert reads == 0
    runtime.close()
    # One pass seals dispatch, one reconciles the jobs confirmed closed.
    assert reads <= 2
    for job in jobs:
        record = runtime.command_resource_record(job)
        assert record and record.resource_state == "closed"
