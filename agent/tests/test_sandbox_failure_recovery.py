"""Windows journal, real pipe and owned Job regressions; the RPC peer is a fixture."""

from __future__ import annotations

import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from agent.command_runtime.exec_server import ExecServerError
from agent.command_runtime.runtime import CommandRuntime, CommandRuntimeError, sandbox_context
from agent.tool_runtime.control import ToolInvocationCancelled

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows sandbox lifecycle")

_PEER = Path(__file__).parent / "fixtures/fake_exec_server.py"
_WRAPPED_1223 = {
    "error": {
        "code": -32603,
        "message": (
            "fs sandbox helper failed with status exit code: 1: windows sandbox failed: "
            "orchestrator_helper_launch_canceled: ShellExecuteExW failed to launch setup helper: 1223"
        ),
    }
}
_MISSING = {"error": {"code": -32004, "message": "No such file or directory"}}
_UNKNOWN = {"error": {"code": -32603, "message": "unexpected helper failure: 1223"}}
_DIRECTORY = {"result": {"isDirectory": True}}


def _runtime(root: Path) -> CommandRuntime:
    return CommandRuntime(
        None,
        codex_home=root / "home",
        execution_root=root / "execution",
        lifecycle_dir=root / "journal",
        exec_server_command=[sys.executable, str(_PEER)],
    )


def _register(runtime: CommandRuntime, process_id: str) -> None:
    runtime.register_preparing_process(
        process_id=process_id,
        session_id="s",
        run_id="r",
        tool_call_id=process_id,
        mode="buffered",
        sandboxed=True,
    )


def _sandbox(workdir: Path) -> dict[str, Any]:
    return sandbox_context(
        workdir=workdir, writable=False, additional_roots=(), network_enabled=False
    )


def _start(
    runtime: CommandRuntime, workdir: Path, process_id: str, command: str, *, host: bool = False
) -> None:
    runtime.start_process(
        process_id=process_id,
        argv=(command,),
        workdir=workdir,
        env={},
        mode="streaming" if command == "fake:streaming" else "buffered",
        session_id="s",
        run_id="r",
        tool_call_id=process_id,
        sandbox=None if host else _sandbox(workdir),
    )


def _explicit_recovery(runtime: CommandRuntime) -> str:
    operation = runtime.start_sandbox_recovery("manual-repair", recheck=True)
    with runtime._recovery._condition:
        assert runtime._recovery._condition.wait_for(lambda: runtime._recovery._flight is None, 5)
    result = runtime.sandbox_recovery(operation["recovery_id"])
    assert result is not None
    return str(result["result"])


def test_wrapped_1223_allows_one_repair_and_independent_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(_runtime(tmp_path)) as runtime:
        client = runtime._ensure_client()
        client.notify("fixture/next-metadata-reply", {"reply": _WRAPPED_1223})
        repairs = []

        def repair(**_: Any) -> None:
            assert runtime._sandbox_idle()
            repairs.append("entered")

        monkeypatch.setattr(runtime, "_setup_windows_sandbox", repair)
        _register(runtime, "proc_first")
        runtime.prepare_owned_read_only_workdir(
            tmp_path, _sandbox(tmp_path), operation_id="proc_first"
        )
        assert repairs == ["entered"]
        children = [
            r for r in runtime._lifecycle.records() if r.parent_operation_id == "proc_first"
        ]
        assert len(children) == 2  # the failed preparation and its bounded in-call retry
        failed, resumed = children
        assert failed.resource_state == resumed.resource_state == "closed"
        assert failed.first_failure and not resumed.first_failure
        assert not runtime._lifecycle.blockers(maintenance=True)
        _start(runtime, tmp_path, "proc_first", "fake:buffered")
        assert (
            runtime.wait("proc_first", session_id="s", run_id="r", timeout_seconds=3).exit_code == 0
        )
        _start(runtime, tmp_path, "proc_independent", "fake:buffered")
        independent = runtime.wait(
            "proc_independent", session_id="s", run_id="r", timeout_seconds=3
        )
        assert independent.exit_code == 0 and independent.stdout_tail == b"buffered output"
        assert repairs == ["entered"]


@pytest.mark.parametrize(
    ("reply", "blocks"), [(_MISSING, False), (_UNKNOWN, True)], ids=["not-found", "unknown-1223"]
)
def test_immediate_file_error_only_blocks_repair_when_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any], blocks: bool
) -> None:
    with closing(_runtime(tmp_path)) as runtime:
        _start(runtime, tmp_path, "proc_host", "fake:streaming", host=True)
        runtime._ensure_client().notify("fixture/next-metadata-reply", {"reply": reply})
        repair_entered = threading.Event()
        monkeypatch.setattr(runtime, "_setup_windows_sandbox", lambda **_: repair_entered.set())
        _register(runtime, "proc_file")
        with pytest.raises(CommandRuntimeError):
            runtime.prepare_owned_read_only_workdir(
                tmp_path, _sandbox(tmp_path), operation_id="proc_file"
            )
        runtime.finish_unstarted_process("proc_file", cancelled=False)
        parent = runtime._lifecycle.get("proc_file")
        assert parent is not None and parent.execution_result == "not_started"
        children = [r for r in runtime._lifecycle.records() if r.parent_operation_id == "proc_file"]
        assert len(children) == 1 and children[0].first_failure
        assert bool(runtime._lifecycle.blockers(maintenance=True)) is blocks
        assert _explicit_recovery(runtime) == ("blocked" if blocks else "succeeded")
        assert repair_entered.is_set() is (not blocks)
        runtime.write("proc_host", b"healthy", session_id="s", run_id="r")
        host = runtime.wait("proc_host", session_id="s", run_id="r", timeout_seconds=3)
        assert host.exit_code == 0 and host.stdout_tail == b"input:healthy"


@pytest.mark.parametrize(
    ("reply", "blocks"),
    [
        (_WRAPPED_1223, False),
        (_MISSING, False),
        (_DIRECTORY, False),
        (None, True),
        (_UNKNOWN, True),
    ],
    ids=["wrapped-rejection", "not-found", "directory", "no-result", "unknown-1223"],
)
def test_shutdown_keeps_late_preparation_facts_without_manual_recheck(
    tmp_path: Path, reply: dict[str, Any] | None, blocks: bool
) -> None:
    workdir = tmp_path / "delay-metadata"
    with closing(_runtime(tmp_path)) as runtime:
        client = runtime._ensure_client()
        pending, released, cancelled = threading.Event(), threading.Event(), threading.Event()
        original_notify = client._notification

        def notify(method: str, params: dict[str, Any]) -> None:
            original_notify(method, params)
            if method == "fixture/metadata-pending":
                pending.set()
            elif method == "fixture/preparations-released":
                released.set()

        client._notification = notify
        _register(runtime, "proc_parent")

        def check() -> None:
            if cancelled.is_set():
                raise ToolInvocationCancelled("cancelled")

        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(
                runtime.prepare_owned_read_only_workdir,
                workdir,
                _sandbox(workdir),
                operation_id="proc_parent",
                check_cancelled=check,
            )
            assert pending.wait(3)
            cancelled.set()
            with pytest.raises(ToolInvocationCancelled):
                future.result(3)
        runtime.finish_unstarted_process("proc_parent", cancelled=True)
        assert {r.kind for r in runtime._lifecycle.blockers()} == {"command", "prepare"}
        if reply is not None:
            client.notify("fixture/release-preparations", {"reply": reply})
            assert released.wait(3)
    with closing(_runtime(tmp_path)) as reopened:
        parent = reopened._lifecycle.get("proc_parent")
        assert parent is not None and parent.execution_result == "not_started"
        resources = reopened._lifecycle.blockers(maintenance=True)
        assert {r.kind for r in resources} == ({"command", "prepare"} if blocks else set())
        assert not reopened.snapshots()


def test_shutdown_preserves_never_submitted_and_owned_closed_without_fabricating_exit(
    tmp_path: Path,
) -> None:
    with closing(_runtime(tmp_path)) as runtime:
        _register(runtime, "proc_unsubmitted")
        _start(runtime, tmp_path, "proc_owned_stream", "fake:streaming")
    with closing(_runtime(tmp_path)) as reopened:
        pending = reopened._lifecycle.get("proc_unsubmitted")
        assert pending is not None and pending.execution_result == "not_started"
        assert pending.resource_state == "not_created"
        stream = reopened._lifecycle.get("proc_owned_stream")
        assert stream is not None and stream.resource_state == "closed"
        assert stream.execution_result == "unknown" and stream.exit_code is None
        assert not reopened._lifecycle.blockers(maintenance=True)
        assert not reopened.snapshots()
        _start(reopened, tmp_path, "proc_new", "fake:buffered")
        assert (
            reopened.wait("proc_new", session_id="s", run_id="r", timeout_seconds=3).exit_code == 0
        )
        assert [s.process_id for s in reopened.snapshots()] == ["proc_new"]


@pytest.mark.parametrize(
    "reply",
    [
        {"result": {"sandboxType": "unrecognized"}},
        {
            "result": {"sandboxType": "windowsRestrictedToken"},
            "error": {
                "code": -32603,
                "message": "windows sandbox failed: orchestrator_helper_launch_canceled: 1223",
            },
        },
    ],
    ids=["unknown-type", "result-and-error"],
)
def test_invalid_start_reply_cannot_prove_execution_or_release_an_owned_guard(
    tmp_path: Path, reply: dict[str, Any]
) -> None:
    with closing(_runtime(tmp_path)) as runtime:
        client = runtime._ensure_client()
        client.notify("fixture/next-start-reply", {"reply": reply})
        with pytest.raises(CommandRuntimeError):
            _start(runtime, tmp_path, "proc_bad_reply", "fake:streaming")
        record = runtime._lifecycle.get("proc_bad_reply")
        assert record is not None and record.execution_result == "unknown"
        assert record.reconciliation_required
    with closing(_runtime(tmp_path)) as reopened:
        (blocker,) = reopened._lifecycle.blockers(maintenance=True)
        assert blocker.operation_id == "proc_bad_reply" and blocker.execution_result == "unknown"


def test_cancellation_before_launcher_creation_leaves_no_blocker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with closing(_runtime(tmp_path)) as runtime:

        def check() -> None:
            # Only cancel after the durable intent exists, before CreateProcess.
            if runtime._lifecycle.records():
                raise ToolInvocationCancelled("cancelled")

        monkeypatch.setattr(runtime._recovery, "checkpoint", check)
        with pytest.raises(ToolInvocationCancelled):
            runtime._run_elevated_helper([str(tmp_path / "unstarted.exe")], timeout_seconds=2)
        (guard,) = runtime._lifecycle.records()
        assert guard.kind == "setup" and guard.resource_state == "not_created"
        assert not runtime._lifecycle.blockers(maintenance=True)


@pytest.mark.parametrize("order", ["caller_first", "finalizing", "disconnect_first"])
def test_start_eof_preserves_unknown_dispatch_across_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    """Release the RPC caller before, during or after the reader finalizes the lost connection."""
    with closing(_runtime(tmp_path)) as runtime:
        client = runtime._ensure_client()
        actual_request, actual_notify = client.request, client._notification
        caller_ready = threading.Event()
        resume_reader = threading.Event()
        disconnected = threading.Event()
        starts = []
        timed_out = threading.Event()

        def pause_reader() -> None:
            caller_ready.set()
            if not resume_reader.wait(5):
                timed_out.set()

        def notify(method: str, params: dict[str, Any]) -> None:
            if method != "connection/lost":
                actual_notify(method, params)
                return
            if order == "caller_first":
                pause_reader()
            actual_notify(method, params)
            disconnected.set()
            if order == "disconnect_first":
                caller_ready.set()

        def evidence(snapshot: Any) -> None:
            # The journal is sealed here, before _finish publishes its terminal snapshot.
            if order == "finalizing" and snapshot.terminal_reason == "exec_server_eof":
                pause_reader()

        def request(method: str, params: dict[str, Any], **kwargs: Any) -> Any:
            if method != "process/start":
                return actual_request(method, params, **kwargs)
            starts.append(params["processId"])
            try:
                return actual_request(method, params, **kwargs)
            except ExecServerError as exc:
                assert "exec_server_eof" in str(exc)
                assert caller_ready.wait(5)
                raise

        runtime.add_evidence_listener(evidence)
        monkeypatch.setattr(client, "_notification", notify)
        monkeypatch.setattr(client, "request", request)
        try:
            with pytest.raises(CommandRuntimeError) as error:
                _start(runtime, tmp_path, "proc_disconnect", "fake:disconnect")
            assert error.value.code == "process_start_outcome_unknown"
            assert not error.value.safe_to_retry
        finally:
            resume_reader.set()
            assert disconnected.wait(5)
        assert not timed_out.is_set()
        assert starts == ["proc_disconnect"]
        (snapshot,) = runtime.snapshots()
        assert snapshot.status == "runtime_lost" and snapshot.phase == "finished"
        assert snapshot.execution_result == "unknown" and snapshot.resource_state == "unverified"
        (record,) = runtime._lifecycle.blockers(maintenance=True)
        assert record.phase == "finished" and record.reconciliation_required
        assert record.dispatch_sealed and record.start_disposition == "may_have_started"
        assert record.first_failure == "start_unconfirmed"
    with closing(_runtime(tmp_path)) as reopened:
        (blocker,) = reopened._lifecycle.blockers(maintenance=True)
        assert blocker.operation_id == "proc_disconnect" and blocker.execution_result == "unknown"
        assert blocker.resource_state == "unverified" and not reopened.snapshots()


@pytest.mark.parametrize("case", ["start_rejected", "start_acknowledged", "metadata_rejected"])
def test_peer_reply_between_caller_timeout_and_error_handling_is_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Force the reader callback to finish after timeout but before runtime catches it."""
    with closing(_runtime(tmp_path)) as runtime:
        client = runtime._ensure_client()
        actual_request, actual_notify = client.request, client._notification
        released = threading.Event()
        sent = []
        method_to_delay = "fs/getMetadata" if case == "metadata_rejected" else "process/start"

        def notify(method: str, params: dict[str, Any]) -> None:
            actual_notify(method, params)
            if method in {"fixture/rejections-released", "fixture/preparations-released"}:
                released.set()

        def request(method: str, params: dict[str, Any], **kwargs: Any) -> Any:
            if method != method_to_delay:
                return actual_request(method, params, **kwargs)
            sent.append(method)
            kwargs["timeout_seconds"] = 0.05
            try:
                return actual_request(method, params, **kwargs)
            except ExecServerError as exc:
                assert "request_timeout" in str(exc)
                if case == "metadata_rejected":
                    client.notify("fixture/release-preparations", {"reply": _WRAPPED_1223})
                else:
                    client.notify(
                        "fixture/release-rejections", {"started": case == "start_acknowledged"}
                    )
                assert released.wait(3)
                raise

        monkeypatch.setattr(client, "_notification", notify)
        monkeypatch.setattr(client, "request", request)
        # Exercise one attempt in isolation. The peer reply can settle the existing operation.
        with runtime._recovery.bypass(), pytest.raises(CommandRuntimeError):
            if case == "metadata_rejected":
                workdir = tmp_path / "delay-metadata"
                _register(runtime, "proc_racing")
                runtime.prepare_owned_read_only_workdir(
                    workdir, _sandbox(workdir), operation_id="proc_racing"
                )
            else:
                _start(runtime, tmp_path, "proc_racing", "fake:delayed-rejection")
        assert sent == [method_to_delay]
        if case == "metadata_rejected":
            runtime.finish_unstarted_process("proc_racing", cancelled=True)
        parent = runtime._lifecycle.get("proc_racing")
        assert parent is not None
        if case == "start_acknowledged":
            assert parent.execution_result == "unknown"
            assert parent.resource_state in {"active", "unverified"}
        else:
            assert parent.execution_result == "not_started"
            assert not runtime._lifecycle.blockers(maintenance=True)
    with closing(_runtime(tmp_path)) as reopened:
        durable = reopened._lifecycle.get("proc_racing")
        assert durable is not None
        if case == "start_acknowledged":
            assert durable.execution_result == "unknown"
            assert durable.resource_state == "closed" and durable.exit_code is None
        else:
            assert durable.execution_result == "not_started"
        assert not reopened._lifecycle.blockers(maintenance=True)
