"""Force a resource observation across transitions normally separated by a few instructions."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest
from agent.command_runtime.lifecycle.store import LifecycleRecord
from agent.command_runtime.models import CommandProcessSnapshot

from .test_workspace_command_integration import SESSION, _Harness

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows executor and workspace leases")


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Harness]:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    harness = _Harness(tmp_path, monkeypatch)
    try:
        yield harness
    finally:
        harness.close()


def _stream(tools: _Harness, *, host: bool) -> str:
    result = tools.invoke(host=host, argv=[sys.executable, "fake:streaming"], mode="streaming")
    assert not result.is_error, result.text
    return str(json.loads(result.text)["process_id"])


@pytest.mark.parametrize("observe", [False, True], ids=["control", "during-publication"])
def test_timeout_finishes_even_if_job_becomes_idle_during_evidence_publication(
    tools: _Harness, observe: bool
) -> None:
    runtime = tools.runtime
    scope = tools.workspaces.ensure(tools.workspaces.plan(SESSION))
    operation = _stream(tools, host=True)
    publishing, resume, expired = Event(), Event(), Event()

    def pause(snapshot: CommandProcessSnapshot) -> None:
        if (
            snapshot.process_id == operation
            and snapshot.phase == "stopping"
            and snapshot.execution_result == "exited"
            and snapshot.resource_state == "unverified"
            and not publishing.is_set()
        ):
            # The journal has the exit. The RPC reader has not published the new snapshot yet.
            publishing.set()
            if not resume.wait(10):
                expired.set()

    runtime.add_evidence_listener(pause)
    with ThreadPoolExecutor(1) as pool:
        stopped = pool.submit(
            runtime.terminate,
            operation,
            session_id=SESSION,
            run_id="run-call",
            reason="timeout",
            wait_for_terminal_seconds=3,
        )
        try:
            assert publishing.wait(5)
            if observe:
                # Equivalent to the poll already active for an unrelated command's descendant.
                runtime._observe_executor_resources()
        finally:
            resume.set()
        final = stopped.result(timeout=8)
    assert not expired.is_set()
    assert (final.status, final.phase, final.resource_state) == ("timed_out", "finished", "closed")
    assert not tools.workspaces.store.unbounded_host_uses()
    assert not tools.workspaces.store.snapshot(scope.key, scope.binding).uses


@pytest.mark.parametrize("observe", [False, True], ids=["control", "during-reopen"])
def test_old_rejection_cannot_release_executor_of_same_operation_retry(
    tools: _Harness, monkeypatch: pytest.MonkeyPatch, observe: bool
) -> None:
    runtime = tools.runtime
    scope = tools.workspaces.ensure(tools.workspaces.plan(SESSION))
    runtime._ensure_client().notify(
        "fixture/next-start-reply",
        {
            "reply": {
                "error": {
                    "code": -32603,
                    "message": "windows sandbox failed: orchestrator_helper_launch_canceled: 1223",
                }
            }
        },
    )
    reopening, resume = Event(), Event()
    reopen = runtime._lifecycle.reopen_unstarted
    attempts: list[str] = []

    def pause(operation_id: str) -> LifecycleRecord:
        attempts.append(operation_id)
        reopening.set()
        assert resume.wait(10)
        return reopen(operation_id)

    monkeypatch.setattr(runtime._lifecycle, "reopen_unstarted", pause)
    with ThreadPoolExecutor(1) as pool:
        started = pool.submit(_stream, tools, host=False)
        try:
            assert reopening.wait(5)
            if observe:
                runtime._observe_executor_resources()
            held = tools.workspaces.store.snapshot(scope.key, scope.binding).uses
            assert [use.operation_id for use in held] == attempts
        finally:
            resume.set()
        operation = started.result(timeout=8)
    assert attempts == [operation] and len(tools.approvals) == 1
    other = runtime.start_process(
        argv=("fake:streaming",),
        workdir=runtime.execution_root.parent,
        env={},
        mode="streaming",
        session_id="other",
        run_id="other",
        tool_call_id="other",
        sandbox={"permissions": {"type": "managed"}},
    )
    (first,) = runtime.snapshots(session_id=SESSION)
    assert first.status == other.status == "running"
    assert first.executor_instance_id != other.executor_instance_id
    runtime.write(operation, b"first", session_id=SESSION, run_id="run-call")
    assert (
        runtime.wait(
            operation, session_id=SESSION, run_id="run-call", timeout_seconds=3
        ).stdout_tail
        == b"input:first"
    )
    runtime.write(other.process_id, b"second", session_id="other", run_id="other")
    assert (
        runtime.wait(
            other.process_id, session_id="other", run_id="other", timeout_seconds=3
        ).stdout_tail
        == b"input:second"
    )
