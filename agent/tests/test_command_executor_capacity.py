"""Windows executor limits, reuse and RPC provenance with isolated fixture servers."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from agent.command_runtime import CommandRuntime, CommandRuntimeError, executors
from agent.command_runtime.exec_server import ExecServerClient
from agent.command_runtime.models import CommandProcessSnapshot
from agent.command_runtime.runtime import sandbox_context

from .test_workspace_command_integration import SESSION, _Harness

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Job ownership")


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Harness]:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(executors, "MAX_EXECUTORS_PER_DOMAIN", 2)
    harness = _Harness(tmp_path, monkeypatch)
    try:
        yield harness
    finally:
        harness.close()


def _start(
    runtime: CommandRuntime, name: str, *, host: bool = True, network: bool = False
) -> CommandProcessSnapshot:
    workdir = runtime.execution_root.parent
    return runtime.start_process(
        process_id=f"proc_{name}",
        argv=("fake:streaming",),
        workdir=workdir,
        env={},
        mode="streaming",
        session_id=name,
        run_id=name,
        tool_call_id=name,
        sandbox=None
        if host
        else sandbox_context(
            workdir=workdir, writable=False, additional_roots=(), network_enabled=network
        ),
    )


def _stop(runtime: CommandRuntime, process: CommandProcessSnapshot) -> None:
    final = runtime.terminate(
        process.process_id, session_id=process.session_id, run_id=process.run_id
    )
    assert (final.status, final.resource_state) == ("cancelled", "closed")
    # Join the observer after the terminal notification, before attempting another loan.
    runtime._observe_executor_resources()


@pytest.mark.parametrize("host", [True, False], ids=["host", "sandbox"])
def test_full_domain_keeps_control_and_other_domain_available(tools: _Harness, host: bool) -> None:
    rt = tools.runtime
    first = _start(rt, "one", host=host)
    second = _start(rt, "two", host=host)
    assert first.executor_instance_id != second.executor_instance_id
    blocked = tools.invoke(host=host)
    payload = json.loads(blocked.text)
    assert blocked.is_error and payload["process_status"] == "not_started"
    (rejected,) = rt.snapshots(session_id=SESSION)
    assert (rejected.execution_result, rejected.resource_state) == ("not_started", "not_created")
    scope = tools.workspaces.ensure(tools.workspaces.plan(SESSION))
    assert not tools.workspaces.store.snapshot(scope.key, scope.binding).uses
    assert not tools.workspaces.store.unbounded_host_uses()
    other = _start(rt, "other", host=not host)
    assert other.executor_instance_id not in {
        first.executor_instance_id,
        second.executor_instance_id,
    }
    _stop(rt, first)
    renewed = _start(rt, "renewed", host=host)
    assert renewed.executor_instance_id == first.executor_instance_id
    rt.write(second.process_id, b"retained", session_id="two", run_id="two")
    assert (
        rt.wait(second.process_id, session_id="two", run_id="two", timeout_seconds=5).stdout_tail
        == b"input:retained"
    )
    _stop(rt, other)
    _stop(rt, renewed)
    assert (payload["error"], payload["stage"]) == ("process_start_failed", "dispatch")
    assert "required_action" not in payload


def test_opening_counts_towards_capacity_and_cannot_dispatch_after_shutdown(
    tools: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = tools.runtime
    monkeypatch.setattr(executors, "MAX_EXECUTORS_PER_DOMAIN", 1)
    opening, closing, resume = Event(), Event(), Event()
    original_open = rt._open_client
    seal = rt._executors.close_admission
    clients: list[ExecServerClient] = []

    def pause_open() -> ExecServerClient:
        client = original_open()
        clients.append(client)
        opening.set()
        assert resume.wait(10)
        return client

    def close_admission() -> None:
        seal()
        closing.set()

    monkeypatch.setattr(rt, "_open_client", pause_open)
    monkeypatch.setattr(rt._executors, "close_admission", close_admission)
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(_start, rt, "opening")
        try:
            assert opening.wait(5)
            with pytest.raises(CommandRuntimeError) as duplicate:
                _start(rt, "opening")
            assert duplicate.value.code == "duplicate_process_id"
            with pytest.raises(CommandRuntimeError) as full:
                _start(rt, "excess")
            assert full.value.code == "process_start_failed"
            shutdown = pool.submit(rt.close)
            assert closing.wait(5)
        finally:
            resume.set()
        with pytest.raises(CommandRuntimeError) as denied:
            pending.result(timeout=10)
        assert denied.value.code == "command_runtime_closed"
        shutdown.result(timeout=10)
    assert len(clients) == 1 and clients[0].resources_closed
    assert not rt.snapshots()


def test_callbacks_are_bound_to_the_dispatching_executor(tools: _Harness) -> None:
    rt = tools.runtime
    first = _start(rt, "one", host=False, network=True)
    other = _start(rt, "two", host=False, network=True)
    owner = rt._processes[first.process_id].client
    peer = rt._processes[other.process_id].client
    assert owner and peer and owner is not peer

    def decision(client: ExecServerClient, process_id: str) -> str:
        assert client._server_request
        result = client._server_request(
            "network/policyRequest",
            {
                "processId": process_id,
                "request": {"host": "example.com", "port": 443, "protocol": "https_connect"},
            },
        )
        return str(result["decision"]["type"])

    assert decision(owner, first.process_id) == decision(peer, other.process_id) == "allow"
    assert decision(peer, first.process_id) == "deny"
    peer._notification("process/exited", {"processId": first.process_id, "exitCode": 9})
    peer._notification("process/closed", {"processId": first.process_id})
    (live,) = rt.snapshots(session_id="one")
    assert live.status == "running" and live.exit_code is None
    assert decision(owner, first.process_id) == "allow"
    _stop(rt, first)
    assert decision(owner, first.process_id) == "deny"
    reused = _start(rt, "next", host=False)
    assert reused.executor_instance_id == first.executor_instance_id
    assert decision(owner, reused.process_id) == "deny"
    assert decision(peer, other.process_id) == "allow"
    _stop(rt, reused)
    _stop(rt, other)


def test_disconnected_idle_service_does_not_permanently_exhaust_the_domain(
    tools: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = tools.runtime
    monkeypatch.setattr(executors, "MAX_EXECUTORS_PER_DOMAIN", 1)
    first = _start(rt, "first")
    client = rt._processes[first.process_id].client
    assert client
    _stop(rt, first)
    client._mark_disconnected("fixture_idle_disconnect")
    other = _start(rt, "next")
    assert other.executor_instance_id != first.executor_instance_id
    _stop(rt, other)
    assert client.resources_closed


def test_failed_retirement_keeps_its_slot_until_cleanup_is_confirmed(
    tools: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = tools.runtime
    first = _start(rt, "first")
    second = _start(rt, "second")
    client = rt._processes[second.process_id].client
    assert client
    _stop(rt, first)
    attempted = Event()

    def fail_close() -> None:
        attempted.set()
        raise OSError("fixture service still owned")

    with monkeypatch.context() as patch:
        patch.setattr(client, "close", fail_close)
        _stop(rt, second)
        assert attempted.wait(5) and not client.resources_closed
        live = _start(rt, "live")
        assert live.executor_instance_id == first.executor_instance_id
        with pytest.raises(CommandRuntimeError) as full:
            _start(rt, "full")
        assert full.value.code == "process_start_failed"
    # Once cleanup works again, admission itself has to retry the idle
    # retirement. The still-running command will produce no more events.
    recovered = _start(rt, "recovered")
    assert client.resources_closed
    assert recovered.executor_instance_id not in {
        first.executor_instance_id,
        second.executor_instance_id,
    }
    _stop(rt, recovered)
    _stop(rt, live)


def test_unconfirmed_start_keeps_its_slot_and_workspaces_protected(
    tools: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = tools.runtime
    monkeypatch.setattr(executors, "MAX_EXECUTORS_PER_DOMAIN", 1)
    result = tools.invoke(host=True, argv=[sys.executable, "fake:disconnect"])
    assert result.is_error and json.loads(result.text)["process_status"] == "unknown"
    (lost,) = rt.snapshots(session_id=SESSION)
    assert (lost.execution_result, lost.resource_state) == ("unknown", "unverified")
    rt._observe_executor_resources()
    with pytest.raises(CommandRuntimeError) as full:
        _start(rt, "replacement")
    assert full.value.code == "process_start_failed"
    # A lost business dispatch cannot be reaped like an idle service.
    _stop(rt, _start(rt, "unrelated", host=False))
    scope = tools.workspaces.ensure(tools.workspaces.plan(SESSION))
    writers = tools.workspaces.store.snapshot(scope.key, scope.binding).uses
    assert [w.operation_id for w in writers] == [lost.process_id]
    assert [u.operation_id for u in tools.workspaces.store.unbounded_host_uses()] == [
        lost.process_id
    ]


def test_late_write_response_keeps_connection_out_of_reuse(
    tools: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = tools.runtime
    first = _start(rt, "first")
    owner = rt._processes[first.process_id].client
    assert owner is not None
    dispatch = owner._dispatch
    response: list[dict[str, Any]] = []

    def delay_write_ack(frame: dict[str, Any]) -> None:
        if frame.get("result") == {"status": "accepted"}:
            response.append(frame)
        else:
            dispatch(frame)

    monkeypatch.setattr(owner, "_dispatch", delay_write_ack)
    with ThreadPoolExecutor(1) as pool:
        writing = pool.submit(
            rt.write, first.process_id, b"done", session_id="first", run_id="first"
        )
        try:
            result = rt.wait(
                first.process_id, session_id="first", run_id="first", timeout_seconds=5
            )
            assert result.exit_code == 0 and result.stdout_tail == b"input:done"
            assert len(response) == 1 and not writing.done()
            rt._observe_executor_resources()
            # Fail immediately rather than wait at the occupied ordinary RPC lane.
            request = owner.request

            def guard(method: str, params: dict[str, Any], **kwargs: Any) -> Any:
                assert method != "process/start", "executor reused with a pending write"
                return request(method, params, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(owner, "request", guard)
                other = _start(rt, "other")
            assert other.executor_instance_id != first.executor_instance_id
        finally:
            if response:
                dispatch(response[0])
        writing.result(timeout=5)
    rt._observe_executor_resources()
    after = _start(rt, "after-ack")
    assert after.executor_instance_id != other.executor_instance_id
    _stop(rt, after)
    _stop(rt, other)
