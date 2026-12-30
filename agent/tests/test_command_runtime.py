from __future__ import annotations

import base64
import json
import locale
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import nullcontext
from pathlib import Path
from typing import Any, cast

import pytest
from agent.approvals import ApprovalBroker, CatastrophicActionPolicy
from agent.command_runtime import (
    CommandApprovalDecision,
    CommandApprovalDetails,
    CommandRuntime,
    CommandRuntimeError,
    ExecCommandTool,
    HostProcessStartTool,
    PendingCommandApproval,
)
from agent.command_runtime.models import (
    CommandMode,
    CommandProcessSnapshot,
    decode_process_output,
)
from agent.command_runtime.runtime import (
    _windows_setup_process_detail,
    check_inherited_proxy,
    managed_network_request,
    path_to_file_uri,
    safe_loopback_proxy_environment,
    safe_loopback_proxy_port,
    sandbox_context,
    windows_sandbox_setup_command,
)
from agent.command_runtime.skill_snapshot import prepare_skill_snapshot
from agent.command_runtime.tools import (
    COMMAND_EXECUTION_CHECKPOINT_ARG,
    COMMAND_RUN_CONTEXT_ARG,
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_SKILL_SNAPSHOT_ARG,
    COMMAND_SURFACE_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
    MAX_RESULT_OUTPUT_BYTES,
    TerminateCommandTool,
    WriteStdinTool,
    _bounded_process_result,
    _command_runtime_error_result,
    _result,
    make_command_tools,
)
from agent.sessions.metadata import SessionMetadataStore
from agent.sessions.tool_execution_evidence import ToolExecutionEvidenceStore
from agent.skills.models import (
    ActivatedSkill,
    RenderedSkillCatalog,
    SkillCatalogSnapshot,
    SkillRecord,
    SkillSource,
    SkillTurnSnapshot,
)
from agent.tool_runtime import ToolBatchExecutor, ToolInvocationControl, ToolRunContext
from agent.tool_runtime.control import CommandWait
from agent.tools import Tool, ToolRegistry, ToolResult

COMMAND_PYTHON = str(Path(sys.executable).resolve(strict=True))
FIXTURE = Path(__file__).parent / "fixtures" / "fake_exec_server.py"


def test_inherited_proxy_checks_listener_without_sending_data() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        check_inherited_proxy({"HTTPS_PROXY": f"http://127.0.0.1:{port}"})
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(1)
            assert connection.recv(1) == b""


def test_dead_inherited_proxy_does_not_start_command_or_allocate_process(
    runtime: CommandRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_args: object, **_kwargs: object) -> None:
        raise ConnectionRefusedError()

    monkeypatch.setattr(socket, "create_connection", refused)

    def unexpected_client() -> None:
        pytest.fail("exec-server must not start when the inherited proxy is unavailable")

    monkeypatch.setattr(runtime, "_ensure_client", unexpected_client)
    with pytest.raises(CommandRuntimeError) as failure:
        runtime.start_process(
            argv=("git", "fetch"),
            workdir=FIXTURE.parent,
            env={"HTTPS_PROXY": "http://127.0.0.1:15236"},
            mode="buffered",
            session_id="session-a",
            run_id="run-a",
            tool_call_id="call-a",
            sandbox={"permissions": {"type": "managed", "network": "enabled"}},
        )
    assert failure.value.code == "inherited_proxy_unavailable"
    assert "not started" in str(failure.value)
    assert not runtime._processes


def test_network_disabled_command_does_not_probe_inherited_proxy(
    runtime: CommandRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_connection(*_args: object, **_kwargs: object) -> None:
        pytest.fail("network-restricted commands must not connect to a proxy")

    monkeypatch.setattr(socket, "create_connection", unexpected_connection)
    result = runtime.start_process(
        argv=("shell", "-c", "echo"),
        workdir=FIXTURE.parent,
        env={"HTTPS_PROXY": "http://127.0.0.1:15236"},
        mode="buffered",
        session_id="session-a",
        run_id="run-a",
        tool_call_id="call-a",
        sandbox={"permissions": {"type": "managed", "network": "restricted"}},
    )
    assert result.process_id


def test_proxy_failure_tool_result_is_actionable() -> None:
    result = _command_runtime_error_result(
        CommandRuntimeError("inherited_proxy_unavailable", "proxy unavailable"),
        fallback_status="failed",
    )
    assert result.is_error
    assert result.meta["requires_user_action"] is True
    assert result.meta["no_progress_family"] == "inherited_proxy_unavailable"
    assert result.meta["executed"] is False
    assert json.loads(result.text)["process_status"] == "not_started"


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[CommandRuntime]:
    from agent.execution_environment import windows_read_access

    # The fake exec-server runs as the current user and needs no Windows ACL changes.
    monkeypatch.setattr(
        windows_read_access,
        "prepare_read_access",
        lambda _roots, *, check_cancelled: check_cancelled(),
    )
    value = CommandRuntime(
        None,
        codex_home=tmp_path / "codex-home",
        execution_root=tmp_path / "execution",
        exec_server_command=[sys.executable, str(FIXTURE)],
        output_tail_bytes=32,
    )
    yield value
    value.close()


def _start(
    runtime: CommandRuntime,
    command: str,
    *,
    mode: CommandMode = "buffered",
    stdout_observer: Callable[[bytes], None] | None = None,
) -> CommandProcessSnapshot:
    return runtime.start_process(
        argv=("shell", "-c", command),
        workdir=FIXTURE.parent,
        env={},
        mode=mode,
        session_id="session-a",
        run_id="run-a",
        tool_call_id="call-a",
        sandbox={"permissions": {"type": "managed"}},
        stdout_observer=stdout_observer,
    )


@pytest.mark.parametrize(
    ("codex_home", "execution_root"),
    (
        (Path("runtime"), Path("runtime")),
        (Path("runtime"), Path("runtime/execution")),
        (Path("runtime/codex-home"), Path("runtime")),
    ),
)
def test_runtime_rejects_overlapping_control_and_execution_roots(
    tmp_path: Path, codex_home: Path, execution_root: Path
) -> None:
    with pytest.raises(ValueError, match="separate, non-nested"):
        CommandRuntime(
            None,
            codex_home=tmp_path / codex_home,
            execution_root=tmp_path / execution_root,
            exec_server_command=[sys.executable, str(FIXTURE)],
        )


def test_runtime_uses_explicit_execution_root(tmp_path: Path) -> None:
    runtime = CommandRuntime(
        None,
        codex_home=tmp_path / "command-runtime" / "codex-home",
        execution_root=tmp_path / "command-runtime" / "execution",
        exec_server_command=[sys.executable, str(FIXTURE)],
    )
    try:
        assert runtime.execution_root == (tmp_path / "command-runtime" / "execution").resolve()
    finally:
        runtime.close()


def test_managed_network_request_uses_approved_loopback_proxy() -> None:
    assert managed_network_request(
        True,
        {
            "HTTP_PROXY": "http://127.0.0.1:15236",
            "HTTPS_PROXY": "http://localhost:15236",
        },
    ) == {
        "enforceManagedNetwork": True,
        "managedNetwork": {
            "loopbackPorts": [15236],
            "allowLocalBinding": False,
        },
        "networkProxy": None,
    }


def test_managed_network_request_stays_disabled_without_approval() -> None:
    assert managed_network_request(False) == {
        "enforceManagedNetwork": False,
        "managedNetwork": None,
        "networkProxy": None,
    }


def test_safe_loopback_proxy_environment_rejects_credentials_and_remote_hosts() -> None:
    assert safe_loopback_proxy_environment(
        {
            "http_proxy": "http://127.0.0.1:15236",
            "HTTPS_PROXY": "http://user:secret@localhost:15236",
            "ALL_PROXY": "http://proxy.example:8080",
        }
    ) == {"HTTP_PROXY": "http://127.0.0.1:15236"}


def test_safe_loopback_proxy_port_requires_one_unambiguous_port() -> None:
    assert safe_loopback_proxy_port({"HTTP_PROXY": "http://127.0.0.1:15236"}) == 15236
    assert (
        safe_loopback_proxy_port(
            {
                "HTTP_PROXY": "http://127.0.0.1:15236",
                "HTTPS_PROXY": "http://127.0.0.1:15237",
            }
        )
        is None
    )


def test_buffered_process_collects_terminal_output(runtime: CommandRuntime) -> None:
    started = _start(runtime, "fake:buffered")
    finished = runtime.wait(
        started.process_id,
        session_id="session-a",
        run_id="run-a",
        timeout_seconds=2,
    )
    assert finished.status == "exited"
    assert finished.exit_code == 0
    assert finished.stdout_tail == b"buffered output"
    assert finished.sandbox_type == "windowsRestrictedToken"


def test_streaming_process_accepts_input_and_is_run_scoped(runtime: CommandRuntime) -> None:
    started = _start(runtime, "fake:streaming", mode="streaming")
    with pytest.raises(CommandRuntimeError, match="another run"):
        runtime.write(started.process_id, b"hello", session_id="session-a", run_id="run-other")
    runtime.write(started.process_id, b"hello", session_id="session-a", run_id="run-a")
    finished = runtime.wait(
        started.process_id,
        session_id="session-a",
        run_id="run-a",
        timeout_seconds=2,
    )
    assert finished.stdout_tail == b"input:hello"


def test_missing_sandbox_confirmation_fails_closed(runtime: CommandRuntime) -> None:
    with pytest.raises(CommandRuntimeError) as raised:
        _start(runtime, "fake:none-sandbox")
    assert raised.value.code == "sandbox_visibility_unavailable"


def test_host_user_process_allows_explicit_unsandboxed_start(runtime: CommandRuntime) -> None:
    started = runtime.start_process(
        argv=("shell", "-c", "fake:buffered"),
        workdir=FIXTURE.parent,
        env={},
        mode="buffered",
        session_id="session-a",
        run_id="run-a",
        tool_call_id="call-host",
        sandbox=None,
    )
    finished = runtime.wait(
        started.process_id,
        session_id="session-a",
        run_id="run-a",
        timeout_seconds=2,
    )

    assert started.sandbox_type == "none"
    assert finished.status == "exited"
    assert finished.stdout_tail == b"buffered output"


def test_output_tail_is_bounded(runtime: CommandRuntime) -> None:
    started = _start(runtime, "fake:large")
    finished = runtime.wait(
        started.process_id,
        session_id="session-a",
        run_id="run-a",
        timeout_seconds=2,
    )
    assert finished.stdout_tail == b"x" * 32
    assert finished.dropped_bytes == 96


def test_private_stdout_receives_all_bytes_outside_public_tail(runtime: CommandRuntime) -> None:
    received = bytearray()
    started = _start(runtime, "fake:large", stdout_observer=received.extend)
    finished = runtime.wait(
        started.process_id, session_id="session-a", run_id="run-a", timeout_seconds=2
    )
    assert finished.status == "exited"
    assert received == b"x" * 128
    assert finished.stdout_tail == b"" and finished.dropped_bytes == 0


def test_model_result_has_a_smaller_total_output_budget() -> None:
    snapshot = CommandProcessSnapshot(
        process_id="process",
        session_id="session",
        run_id="run",
        tool_call_id="call",
        mode="buffered",
        stdout_tail=b"a" * MAX_RESULT_OUTPUT_BYTES,
        stderr_tail=b"b" * MAX_RESULT_OUTPUT_BYTES,
        pty_tail=b"c" * MAX_RESULT_OUTPUT_BYTES,
    )
    payload = _bounded_process_result(snapshot)
    retained = sum(len(str(payload[name]).encode("utf-8")) for name in ("stdout", "stderr", "pty"))
    assert retained <= MAX_RESULT_OUTPUT_BYTES
    assert payload["dropped_bytes"] == MAX_RESULT_OUTPUT_BYTES * 3 - retained


def test_model_result_hides_process_audit_fields_but_keeps_live_handle() -> None:
    snapshot = CommandProcessSnapshot(
        process_id="process",
        session_id="session",
        run_id="run",
        tool_call_id="call",
        mode="streaming",
        started_at="2026-08-30T04:00:00+00:00",
    )

    payload = _bounded_process_result(snapshot)

    assert payload["process_id"] == "process"
    assert {
        "session_id",
        "run_id",
        "tool_call_id",
        "started_at",
        "finished_at",
        "version",
    }.isdisjoint(payload)


def test_command_output_decoder_preserves_utf8_and_windows_code_page_text() -> None:
    message = "'maa' 不是内部或外部命令"
    assert decode_process_output(message.encode("utf-8"), fallback_encoding="cp936") == message
    assert decode_process_output(message.encode("cp936"), fallback_encoding="cp936") == message


def test_command_output_decoder_ignores_python_utf8_mode_for_legacy_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = "找不到指定的模块"
    monkeypatch.setattr(locale, "getpreferredencoding", lambda _do_setlocale=False: "utf-8")
    monkeypatch.setattr(locale, "getencoding", lambda: "cp936")

    assert decode_process_output(message.encode("cp936")) == message


def test_process_snapshot_and_model_result_use_shared_output_decoder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(locale, "getencoding", lambda: "cp936")
    message = "找不到指定的模块"
    raw = message.encode("cp936")
    snapshot = CommandProcessSnapshot(
        process_id="process",
        session_id="session",
        run_id="run",
        tool_call_id="call",
        mode="buffered",
        stdout_tail=raw,
    )

    assert snapshot.to_dict()["stdout"] == message
    assert _bounded_process_result(snapshot)["stdout"] == message


def test_command_error_without_stable_kind_does_not_publish_none_family() -> None:
    result = _result({"status": "exited", "exit_code": 1}, error=True)

    assert result.is_error
    assert "error_kind" not in result.meta
    assert "no_progress_family" not in result.meta


def test_deterministic_command_contract_failure_publishes_no_progress_family() -> None:
    result = _result(
        {"error": "windows_powershell_unsupported", "message": "use pwsh"},
        error=True,
    )

    assert result.is_error
    assert result.meta["no_progress_family"] == "windows_powershell_unsupported"


def test_command_runtime_unavailable_requires_new_runtime_instead_of_retry(
    tmp_path: Path,
) -> None:
    unavailable_runtime = CommandRuntime(
        None,
        codex_home=tmp_path / "codex-home",
        execution_root=tmp_path / "execution",
    )
    try:
        result = ExecCommandTool(unavailable_runtime, ApprovalBroker()).invoke(
            {
                COMMAND_SESSION_ID_ARG: "session-a",
                COMMAND_RUN_ID_ARG: "run-a",
                COMMAND_TOOL_CALL_ID_ARG: "call-a",
                COMMAND_SURFACE_ARG: "desktop_chat",
            }
        )
    finally:
        unavailable_runtime.close()

    payload = json.loads(result.text)
    assert result.is_error is True
    assert result.meta == {
        "error_kind": "command_runtime_unavailable",
        "requires_user_action": True,
        "no_progress_family": "command_runtime_unavailable",
    }
    assert payload["status"] == "unavailable"
    assert payload["retryable"] is False
    assert payload["retry_after"] == "new_runtime_with_command_runtime_available"
    assert payload["required_action"] == "restart_runtime_then_update_or_repair_if_unavailable"
    assert payload["blocking_scope"] == "current_app_runtime"
    assert "重启当前运行实例" in payload["message"]
    assert "更新或修复产品安装" in payload["message"]
    assert "全局系统权限" in payload["message"]


def test_exec_command_description_explains_runtime_unavailable_recovery() -> None:
    assert "command_runtime_unavailable" in ExecCommandTool.description
    assert "停止重试" in ExecCommandTool.description
    assert "更新或修复安装" in ExecCommandTool.description
    assert "仅对该请求有效的一次性决定" in ExecCommandTool.description
    assert "catastrophic_action_blocked_in_session_auto" in ExecCommandTool.description


def test_child_environment_does_not_inherit_credentials(runtime: CommandRuntime) -> None:
    tool = ExecCommandTool(
        runtime,
        ApprovalBroker(),
        base_env={
            "PATH": "safe-path",
            "TEMP": "host-temp",
            "OPENAI_API_KEY": "secret",
            "HTTP_PROXY": "http://credential@proxy",
            "AGENT_FRIEND_INTERNAL_TOKEN": "secret",
        },
    )
    child = tool._child_env(runtime.execution_root / "temp")
    assert child["PATH"] == "safe-path"
    assert child["TEMP"].endswith("temp")
    assert Path(child["AGENT_FRIEND_PERSONAL_SKILLS_DIR"]).is_absolute()
    assert "OPENAI_API_KEY" not in child
    assert "HTTP_PROXY" not in child
    assert "AGENT_FRIEND_INTERNAL_TOKEN" not in child

    network_child = tool._child_env(runtime.execution_root / "temp", network_enabled=True)
    assert "HTTP_PROXY" not in network_child


def test_network_child_inherits_only_safe_loopback_proxy(runtime: CommandRuntime) -> None:
    tool = ExecCommandTool(
        runtime,
        ApprovalBroker(),
        base_env={
            "PATH": "safe-path",
            "HTTP_PROXY": "http://127.0.0.1:15236",
            "HTTPS_PROXY": "http://user:secret@localhost:15236",
        },
    )
    child = tool._child_env(runtime.execution_root / "temp", network_enabled=True)
    assert child["HTTP_PROXY"] == "http://127.0.0.1:15236"
    assert "HTTPS_PROXY" not in child


def test_personal_skills_locator_uses_host_injected_root(
    runtime: CommandRuntime, tmp_path: Path
) -> None:
    personal = tmp_path / "isolated-personal-skills"
    personal.mkdir()
    tool = ExecCommandTool(
        runtime,
        ApprovalBroker(),
        personal_skills_root=personal,
    )
    roots = tool._parse_roots(
        [
            {
                "locator": {"kind": "standard", "name": "personal_skills"},
                "access": "read_write",
            }
        ]
    )
    assert roots == ((personal.resolve(), True),)
    assert tool._child_env(runtime.execution_root / "temp")[
        "AGENT_FRIEND_PERSONAL_SKILLS_DIR"
    ] == str(personal.resolve())


def test_windows_child_environment_normalizes_required_keys_case_insensitively(
    runtime: CommandRuntime,
) -> None:
    tool = ExecCommandTool(
        runtime,
        ApprovalBroker(),
        base_env={
            "path": "safe-path",
            "systemroot": "C:\\Windows",
            "systemdrive": "C:",
            "windir": "C:\\Windows",
            "comspec": "C:\\Windows\\System32\\cmd.exe",
        },
    )
    child = tool._child_env(runtime.execution_root / "temp", network_enabled=True)
    assert child["PATH"] == "safe-path"
    assert child["SystemRoot"] == "C:\\Windows"
    assert child["SystemDrive"] == "C:"
    assert child["WINDIR"] == "C:\\Windows"
    assert child["ComSpec"].endswith("cmd.exe")


def test_windows_setup_environment_keeps_os_paths_but_not_credentials(tmp_path: Path) -> None:
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"fixture")
    runtime = CommandRuntime(
        executable,
        codex_home=tmp_path / "codex-home",
        execution_root=tmp_path / "execution",
        base_env={
            "SystemRoot": "C:\\Windows",
            "SystemDrive": "C:",
            "USERPROFILE": "C:\\Users\\fixture",
            "APPDATA": "C:\\Users\\fixture\\AppData\\Roaming",
            "OPENAI_API_KEY": "secret",
            "HTTP_PROXY": "http://credential@proxy",
            "AGENT_FRIEND_INTERNAL_TOKEN": "secret",
        },
    )
    setup_env = runtime._windows_setup_env()
    assert setup_env["SystemRoot"] == "C:\\Windows"
    assert setup_env["SystemDrive"] == "C:"
    assert setup_env["USERPROFILE"] == "C:\\Users\\fixture"
    assert setup_env["APPDATA"].endswith("Roaming")
    assert setup_env["CODEX_HOME"].endswith("codex-home")
    assert "OPENAI_API_KEY" not in setup_env
    assert "HTTP_PROXY" not in setup_env
    assert "AGENT_FRIEND_INTERNAL_TOKEN" not in setup_env


def test_exec_server_environment_normalizes_windows_keys_case_insensitively(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"fixture")
    runtime = CommandRuntime(
        executable,
        codex_home=tmp_path / "codex-home",
        execution_root=tmp_path / "execution",
        base_env={
            "systemroot": "C:\\Windows",
            "systemdrive": "C:",
            "comspec": "C:\\Windows\\System32\\cmd.exe",
            "username": "alice",
            "userdomain": "workstation",
        },
    )

    child = runtime._exec_server_env()

    assert child["SystemRoot"] == "C:\\Windows"
    assert child["SystemDrive"] == "C:"
    assert child["ComSpec"].endswith("cmd.exe")
    assert child["USERNAME"] == "alice"
    assert child["USERDOMAIN"] == "workstation"


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox setup is Windows-specific")
def test_windows_sandbox_readiness_includes_approved_proxy_port(tmp_path: Path) -> None:
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"fixture")
    codex_home = tmp_path / "codex-home"
    marker = codex_home / ".sandbox" / "setup_marker.json"
    users = codex_home / ".sandbox-secrets" / "sandbox_users.json"
    marker.parent.mkdir(parents=True)
    users.parent.mkdir(parents=True)
    users.write_text(
        json.dumps(
            {
                "version": 5,
                "online": {"username": "online", "password": "YWJj"},
                "offline": {"username": "offline", "password": "YWJj"},
            }
        ),
        encoding="utf-8",
    )
    runtime = CommandRuntime(
        executable,
        codex_home=codex_home,
        execution_root=tmp_path / "execution",
        base_env={"HTTP_PROXY": "http://127.0.0.1:15236"},
    )

    marker.write_text(
        '{"version": 5, "online_username":"online", "offline_username":"offline", "proxy_ports": []}',
        encoding="utf-8",
    )
    assert not runtime.windows_sandbox_ready
    marker.write_text(
        '{"version": 5, "online_username":"online", "offline_username":"offline", "proxy_ports": [15236]}',
        encoding="utf-8",
    )
    assert runtime.windows_sandbox_ready


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox setup is Windows-specific")
def test_windows_sandbox_capability_distinguishes_setup_and_repair(tmp_path: Path) -> None:
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"fixture")
    codex_home = tmp_path / "codex-home"
    runtime = CommandRuntime(
        executable,
        codex_home=codex_home,
        execution_root=tmp_path / "execution",
        base_env={},
    )
    capability = runtime.status()["sandbox_capability"]
    assert isinstance(capability, dict)
    assert capability["state"] == "setup_required"

    marker = codex_home / ".sandbox" / "setup_marker.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")
    capability = runtime.status()["sandbox_capability"]
    assert isinstance(capability, dict)
    assert capability["state"] == "repair_required"


def test_output_notifications_are_coalesced(runtime: CommandRuntime) -> None:
    published: list[dict[str, object]] = []
    runtime.add_listener(published.append)
    started = _start(runtime, "fake:streaming", mode="streaming")
    assert len(published) == 1
    for seq in range(1, 101):
        runtime._handle_notification(
            "process/output",
            {
                "processId": started.process_id,
                "stream": "stdout",
                "seq": seq,
                "chunk": base64.b64encode(b"x").decode("ascii"),
            },
        )
    assert len(published) == 1
    time.sleep(0.3)
    assert len(published) == 2
    assert published[-1]["output_seq"] == 100


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox setup is Windows-specific")
def test_approved_tool_repairs_then_returns_one_business_result(
    runtime: CommandRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = False
    repairs: list[str] = []
    results: list[ToolResult] = []

    def repair(**_kwargs: object) -> None:
        nonlocal ready
        assert not results
        repairs.append("repair")
        ready = True

    monkeypatch.setattr(type(runtime), "windows_sandbox_ready", property(lambda _: ready))
    monkeypatch.setattr(runtime, "_setup_windows_sandbox", repair)
    broker = ApprovalBroker()
    context = ToolRunContext.create("")
    tool = ExecCommandTool(runtime, broker)
    args = {
        "cmd": "fake:buffered",
        "workdir": str(tmp_path.resolve()),
        "reason": "recover",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-a",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: context,
    }
    worker = threading.Thread(target=lambda: results.append(tool.invoke(args)))
    worker.start()
    request = _wait_for_request(broker)
    assert not repairs
    assert broker.decide(
        request.request_id,
        CommandApprovalDecision(allow=True),
        session_id="session-a",
        run_id="run-a",
        expected_kind="command",
    )
    worker.join(5)
    assert not worker.is_alive()
    assert repairs == ["repair"]
    assert len(results) == 1
    assert not results[0].is_error
    assert not broker.pending(kind="command")
    context.close_commands()


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox setup is Windows-specific")
def test_command_tool_keeps_approval_pending_until_windows_setup(tmp_path: Path) -> None:
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"fixture")
    runtime = CommandRuntime(
        executable,
        codex_home=tmp_path / "codex-home",
        execution_root=tmp_path / "execution",
    )
    broker = ApprovalBroker()
    result_box = []
    args = {
        "cmd": "echo ready",
        "workdir": str(tmp_path.resolve()),
        "reason": "verify first-use setup",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-a",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
    }

    thread = threading.Thread(
        target=lambda: result_box.append(ExecCommandTool(runtime, broker).invoke(args))
    )
    thread.start()
    request = _wait_for_request(broker)
    assert request.details.cmd == "echo ready"

    from agent.command_runtime import CommandApprovalDecision

    assert broker.decide(
        request.request_id,
        CommandApprovalDecision(allow=False),
        session_id="session-a",
        run_id="run-a",
        expected_kind="command",
    )
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert json.loads(result_box[0].text)["error"] == "approval_denied"
    assert result_box[0].meta["executed"] is False
    assert result_box[0].meta["authorization_requested"] is True


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox setup is Windows-specific")
def test_command_tool_validates_arguments_before_windows_setup(tmp_path: Path) -> None:
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"fixture")
    runtime = CommandRuntime(
        executable,
        codex_home=tmp_path / "codex-home",
        execution_root=tmp_path / "execution",
    )
    broker = ApprovalBroker()
    result = ExecCommandTool(runtime, broker).invoke(
        {
            "cmd": "git clone https://example.test/repo.git",
            "workdir": "%TEMP%",
            "reason": "invalid relative workdir",
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-a",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
        }
    )
    assert json.loads(result.text)["error"] == "invalid_arguments"
    assert broker.pending(kind="command") == ()


def test_command_additional_roots_accept_standard_locator(
    runtime: CommandRuntime, tmp_path: Path
) -> None:
    personal_skills = tmp_path / "skills"
    personal_skills.mkdir()
    tool = ExecCommandTool(
        runtime,
        ApprovalBroker(),
        personal_skills_root=personal_skills,
    )
    assert tool._parse_roots(
        [
            {
                "locator": {"kind": "standard", "name": "personal_skills"},
                "access": "read_write",
            }
        ]
    ) == ((personal_skills.resolve(), True),)


def test_command_additional_root_schema_requires_exactly_one_location() -> None:
    root_schema = ExecCommandTool.parameters_schema["properties"]["access"]["properties"][
        "additional_roots"
    ]["items"]

    assert root_schema["required"] == ["access"]
    assert root_schema["oneOf"] == [
        {"required": ["path"]},
        {"required": ["locator"]},
    ]


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH scope is Windows-specific")
def test_per_user_path_executable_derives_narrow_scope(
    runtime: CommandRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    local_app_data = profile / "AppData" / "Local"
    executable_root = local_app_data / "Programs" / "maa-cli"
    executable_root.mkdir(parents=True)
    executable = executable_root / "maa.exe"
    executable.write_bytes(b"fixture")
    tool = ExecCommandTool(
        runtime,
        ApprovalBroker(),
        base_env={
            "PATH": str(executable_root),
            "SystemRoot": os.environ["SYSTEMROOT"],
            "USERPROFILE": str(profile),
            "LOCALAPPDATA": str(local_app_data),
        },
    )
    monkeypatch.setattr(shutil, "which", lambda _name, *, path=None: str(executable))

    assert tool._derive_host_executable_roots("maa --version", profile, ()) == (
        (executable_root.resolve(), False),
    )
    assert tool._derive_resolved_executable_roots(executable, profile, ()) == (
        (executable_root.resolve(), False),
    )
    assert tool._derive_host_executable_roots("maa --version", executable_root, ()) == ()
    assert (
        tool._derive_host_executable_roots(
            "maa --version",
            tmp_path,
            ((executable_root, False),),
        )
        == ()
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH resolution is Windows-specific")
def test_missing_simple_executable_is_rejected_before_approval(
    runtime: CommandRuntime, tmp_path: Path
) -> None:
    broker = ApprovalBroker()
    tool = ExecCommandTool(
        runtime,
        broker,
        base_env={"PATH": str(tmp_path), "SystemRoot": os.environ["SYSTEMROOT"]},
    )
    result = tool.invoke(
        {
            "cmd": "definitely-missing-agent-friend-tool --version",
            "reason": "check a missing executable",
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-a",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
        }
    )

    payload = json.loads(result.text)
    assert payload["error"] == "executable_not_found_on_host"
    assert broker.pending(kind="command") == ()


@pytest.mark.skipif(os.name != "nt", reason="Windows PATH scope is Windows-specific")
def test_per_user_path_scope_is_included_in_approval(
    runtime: CommandRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = tmp_path / "profile"
    executable_root = profile / "AppData" / "Local" / "Programs" / "maa-cli"
    executable_root.mkdir(parents=True)
    executable = executable_root / "maa.exe"
    executable.write_bytes(b"fixture")
    broker = ApprovalBroker()
    tool = ExecCommandTool(
        runtime,
        broker,
        base_env={
            "PATH": str(executable_root),
            "SystemRoot": os.environ["SYSTEMROOT"],
            "USERPROFILE": str(profile),
            "LOCALAPPDATA": str(profile / "AppData" / "Local"),
        },
    )
    monkeypatch.setattr(shutil, "which", lambda _name, *, path=None: str(executable))

    args = {
        "cmd": "maa --version",
        "workdir": str(profile),
        "reason": "check the installed version",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-a",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
    }
    details, _workdir, roots, _temp, _identities = tool._parse(
        args,
        cast(ToolRunContext, args[COMMAND_RUN_CONTEXT_ARG]),
        session_id="session-a",
        run_id="run-a",
    )
    assert details.host_derived_roots[0].path == str(executable_root.resolve())
    assert (executable_root.resolve(), False) in roots


def test_exec_command_contract_explains_windows_shell_and_host_path_derivation() -> None:
    assert "不能直接执行 Get-Command" in ExecCommandTool.description
    assert "宿主会解析" in ExecCommandTool.description
    assert (
        "可用的 pwsh.exe -NoProfile -Command"
        in ExecCommandTool.parameters_schema["properties"]["cmd"]["description"]
    )
    assert "execution" not in ExecCommandTool.parameters_schema["properties"]
    assert "不受 Codex 文件系统" in HostProcessStartTool.description
    assert "python/python3" in ExecCommandTool.description
    assert "不依赖用户 PATH" in ExecCommandTool.description
    assert "package operation" in ExecCommandTool.description
    assert "argv" in ExecCommandTool.parameters_schema["properties"]
    assert (
        "直接启动单个 CLI" in ExecCommandTool.parameters_schema["properties"]["argv"]["description"]
    )
    assert (
        "Skill-bound 脚本优先使用 argv"
        in ExecCommandTool.parameters_schema["properties"]["cmd"]["description"]
    )


def test_exec_command_schema_accepts_omitted_reason_and_rejects_invalid_reason(
    runtime: CommandRuntime,
) -> None:
    registry = ToolRegistry([ExecCommandTool(runtime, ApprovalBroker())])
    args = {
        "argv": ["python3", "-c", "print('bounded check')"],
        "access": {"filesystem": "read_only", "network": "disabled"},
        "timeout_seconds": 300,
    }

    assert registry.validate("exec_command", args) is None
    wire_schema = registry.to_openai_tools()[0]["function"]["parameters"]
    assert "reason" not in wire_schema.get("required", [])
    assert registry.validate("exec_command", {**args, "reason": {}}) is not None
    assert registry.validate("exec_command", {**args, "reason": "x" * 301}) is not None


@pytest.mark.parametrize(
    ("tool_type", "raw_reason", "expected_execution", "expected_reason"),
    [
        (ExecCommandTool, None, "sandboxed", "在 Codex 沙箱中运行本地命令"),
        (ExecCommandTool, "  \n", "sandboxed", "在 Codex 沙箱中运行本地命令"),
        (HostProcessStartTool, None, "host_user", "以宿主用户身份运行本地命令"),
    ],
)
def test_command_start_optional_reason_reaches_approval_with_tool_specific_fallback(
    runtime: CommandRuntime,
    tmp_path: Path,
    tool_type: type[ExecCommandTool],
    raw_reason: str | None,
    expected_execution: str,
    expected_reason: str,
) -> None:
    broker = ApprovalBroker()
    tool = tool_type(runtime, broker)
    context = ToolRunContext.create("")
    args: dict[str, object] = {
        "argv": [COMMAND_PYTHON, "-c", "print('must not execute before approval')"],
        "workdir": str(tmp_path.resolve()),
        "timeout_seconds": 300,
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-a",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: context,
    }
    if expected_execution == "sandboxed":
        args["access"] = {"filesystem": "read_only", "network": "disabled"}
    if raw_reason is not None:
        args["reason"] = raw_reason
    result_box = []

    thread = threading.Thread(target=lambda: result_box.append(tool.invoke(args)))
    thread.start()
    request = _wait_for_request(broker)
    assert request.reason == expected_reason
    assert request.details.execution == expected_execution
    assert broker.decide(
        request.request_id,
        CommandApprovalDecision(allow=False),
        session_id="session-a",
        run_id="run-a",
        expected_kind="command",
    )
    thread.join(timeout=3)
    context.close_commands()

    assert not thread.is_alive()
    assert json.loads(result_box[0].text)["error"] == "approval_denied"
    assert result_box[0].meta["executed"] is False
    assert result_box[0].meta["authorization_requested"] is True
    assert broker.pending(kind="command") == ()


@pytest.mark.parametrize("reason", [{}, "x" * 301])
def test_exec_command_rejects_invalid_explicit_reason_before_approval(
    runtime: CommandRuntime,
    tmp_path: Path,
    reason: object,
) -> None:
    broker = ApprovalBroker()
    result = ExecCommandTool(runtime, broker).invoke(
        {
            "cmd": "fake:buffered",
            "workdir": str(tmp_path.resolve()),
            "reason": reason,
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-a",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
        }
    )

    assert json.loads(result.text)["error"] == "invalid_arguments"
    assert broker.pending(kind="command") == ()


@pytest.mark.skipif(os.name != "nt", reason="Windows command preflight is Windows-specific")
def test_windows_cmd_rejects_powershell_call_operator_and_unquoted_executable_path() -> None:
    with pytest.raises(CommandRuntimeError) as powershell:
        ExecCommandTool._validate_windows_cmd_shape("& 'C:\\Tools\\adb.exe' version")
    assert powershell.value.code == "powershell_syntax_in_cmd"

    with pytest.raises(CommandRuntimeError) as unquoted:
        ExecCommandTool._validate_windows_cmd_shape(
            "C:\\Program Files\\MuMuPlayer\\MuMuPlayer.exe --launch"
        )
    assert unquoted.value.code == "windows_executable_path_requires_argv"


def test_host_process_start_requires_only_structured_argv(
    runtime: CommandRuntime,
) -> None:
    tool = HostProcessStartTool(runtime, ApprovalBroker())
    context = ToolRunContext.create("")
    common = {
        "reason": "launch a desktop application",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-a",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: context,
    }

    shell_result = tool.invoke({**common, "cmd": "echo unsafe"})
    assert json.loads(shell_result.text)["error"] == "invalid_arguments"

    access_result = tool.invoke(
        {
            **common,
            "argv": [COMMAND_PYTHON, "--version"],
            "access": {"filesystem": "read_only"},
        }
    )
    assert json.loads(access_result.text)["error"] == "invalid_arguments"


def test_host_user_tool_request_discloses_unrestricted_execution(
    runtime: CommandRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_prepare(*_args: object, **_kwargs: object) -> None:
        pytest.fail("host-user commands must not prepare sandbox read access")

    monkeypatch.setattr(runtime, "prepare_environment_read_access", unexpected_prepare)
    broker = ApprovalBroker()
    tool = HostProcessStartTool(runtime, broker)
    result_box = []
    args = {
        "argv": [COMMAND_PYTHON, "fake:buffered"],
        "reason": "launch a trusted desktop-user process",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-host",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
    }
    thread = threading.Thread(target=lambda: result_box.append(tool.invoke(args)))
    thread.start()
    request = _wait_for_request(broker)

    assert request.details.execution == "host_user"
    assert request.details.filesystem_access == "unrestricted"
    assert request.details.network_access == "unrestricted"
    assert request.details.argv[0] == str(Path(sys.executable).resolve())
    assert broker.decide(
        request.request_id,
        CommandApprovalDecision(allow=True),
        session_id="session-a",
        run_id="run-a",
        expected_kind="command",
    )
    thread.join(timeout=3)

    assert not thread.is_alive()
    payload = json.loads(result_box[0].text)
    assert payload["execution"] == "host_user"
    assert payload["sandbox_type"] == "none"
    assert payload["status"] == "exited"


@pytest.mark.skipif(os.name != "nt", reason="Windows status decoding is Windows-specific")
def test_windows_fast_fail_result_is_actionable_without_overclaiming() -> None:
    payload: dict[str, object] = {}
    snapshot = CommandProcessSnapshot(
        process_id="process",
        session_id="session",
        run_id="run",
        tool_call_id="call",
        mode="buffered",
        status="exited",
        exit_code=-1073740791,
        sandbox_type="windowsRestrictedToken",
    )
    details = CommandApprovalDetails(
        cmd="MuMuPlayer.exe",
        argv=("MuMuPlayer.exe",),
        workdir="C:/",
        cwd_source="explicit",
        mode="buffered",
        timeout_seconds=30,
        filesystem_access="read_only",
        additional_roots=(),
        host_derived_roots=(),
        network_access="disabled",
        interactive=False,
    )

    ExecCommandTool._annotate_windows_exit(payload, snapshot, details)

    assert payload["error"] == "windows_process_fast_fail"
    assert payload["windows_status"] == {
        "code": "0xC0000409",
        "name": "STATUS_FAIL_FAST_EXCEPTION",
        "signed_exit_code": -1073740791,
    }
    assert "不能单独证明具体根因" in str(payload["message"])


@pytest.mark.skipif(os.name != "nt", reason="Windows argv normalization is Windows-specific")
def test_explicit_pwsh_command_bypasses_cmd_double_parsing(
    runtime: CommandRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved = Path("C:/Program Files/PowerShell/7/pwsh.exe")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *, path=None: str(resolved) if name == "pwsh" else None,
    )
    tool = ExecCommandTool(runtime, ApprovalBroker(), base_env=dict(os.environ))

    argv = tool._shell_argv(
        "pwsh -NoProfile -Command \"Test-Path 'C:\\Program Files\\MuMu\\adb.exe'\"",
        "buffered",
    )

    assert argv == (
        str(resolved.resolve()),
        "-NoProfile",
        "-Command",
        "Test-Path 'C:\\Program Files\\MuMu\\adb.exe'",
    )
    assert "cmd.exe" not in argv[0].casefold()


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell rejection is Windows-specific")
def test_windows_powershell_5_is_rejected_before_execution(
    runtime: CommandRuntime,
) -> None:
    tool = ExecCommandTool(runtime, ApprovalBroker(), base_env=dict(os.environ))

    with pytest.raises(CommandRuntimeError, match=r"PowerShell 5\.1") as raised:
        tool._shell_argv(
            'powershell.exe -NoProfile -Command "Get-Process"',
            "buffered",
        )

    assert raised.value.code == "windows_powershell_unsupported"


def test_successful_powershell_echo_of_script_is_rejected_as_false_success() -> None:
    argv = ("powershell.exe", "-NoProfile", "-Command", "Get-Process")

    assert ExecCommandTool._looks_like_unexecuted_powershell(
        argv,
        {"stdout": "Get-Process\r\n"},
    )
    assert not ExecCommandTool._looks_like_unexecuted_powershell(
        argv,
        {"stdout": "Handles  NPM(K)  PM(K)\r\n"},
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows direct executable parsing is Windows-specific")
def test_missing_quoted_absolute_executable_fails_before_sandbox(
    runtime: CommandRuntime,
) -> None:
    tool = ExecCommandTool(runtime, ApprovalBroker(), base_env=dict(os.environ))

    with pytest.raises(CommandRuntimeError) as raised:
        tool._shell_argv('"C:\\definitely-missing\\adb.exe" version', "buffered")

    assert raised.value.code == "host_path_not_found"


def test_windows_setup_command_elevates_for_the_original_product_user(tmp_path: Path) -> None:
    executable = tmp_path / "product codex" / "codex.exe"
    codex_home = tmp_path / "product home"
    command = windows_sandbox_setup_command(
        executable,
        codex_home,
        {
            "SystemRoot": "C:\\Windows",
            "USERNAME": "alice",
            "USERDOMAIN": "EXAMPLE",
        },
        diagnostic_path=tmp_path / "setup diagnostic.log",
        proxy_port=15236,
    )
    parent = base64.b64decode(command[-1]).decode("utf-16-le")
    assert "$info.UseShellExecute=$true;$info.Verb='runas'" in parent
    assert "[Diagnostics.Process]::Start($info)" in parent
    assert " -Wait -PassThru " in parent
    assert "$p.WaitForExit();if(!$receipt.WaitOne(0))" in parent
    child = parent.split("$afWork={", 1)[1].split("}.ToString();$encodedWork=", 1)[0]
    assert "[Text.Encoding]::Unicode.GetBytes($afWork)" in parent
    assert "'-EncodedCommand',$encodedWork) -Wait -PassThru" in parent
    assert f"$env:CODEX_HOME='{codex_home}'" in child
    assert f"& '{executable}'" in child
    assert "-c default_permissions=agent_friend_network" in child
    assert "-c permissions.agent_friend_network.extends=':workspace'" in child
    assert "-c permissions.agent_friend_network.network.enabled=true" in child
    assert "-c permissions.agent_friend_network.network.mode='full'" in child
    assert "-c features.network_proxy.enabled=true" in child
    assert "-c features.network_proxy.mode='full'" in child
    assert "-c features.network_proxy.proxy_url='http://127.0.0.1:15236'" in child
    assert "-c features.network_proxy.enable_socks5=false" in child
    assert "sandbox setup --elevated --user 'EXAMPLE\\alice'" in child
    assert f"--codex-home '{codex_home}'" in child
    assert "--current-user" not in child
    assert "exec-server" not in child
    assert child.index("Set-Acl -LiteralPath") < child.index("sandbox setup --elevated")
    assert "ContainerInherit,ObjectInherit" in child


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox setup is Windows-specific")
@pytest.mark.parametrize("network_enabled", [False, True])
def test_windows_sandbox_context_preserves_global_proxy_setup(
    tmp_path: Path, network_enabled: bool
) -> None:
    context = sandbox_context(
        workdir=tmp_path,
        writable=True,
        additional_roots=(),
        network_enabled=network_enabled,
    )

    assert context["windowsSandboxProxySettingsMode"] == "preserve"


@pytest.mark.skipif(os.name != "nt", reason="Windows path URIs are Windows-specific")
@pytest.mark.parametrize(
    ("raw_path", "expected"),
    [
        (
            r"\\?\C:\Users\Example User\.local\bin",
            "file:///C:/Users/Example%20User/.local/bin",
        ),
        (
            r"\\?\UNC\server\shared tools\bin",
            "file://server/shared%20tools/bin",
        ),
        (
            r"\\server\shared tools\bin",
            "file://server/shared%20tools/bin",
        ),
    ],
)
def test_windows_path_to_file_uri_normalizes_native_and_extended_paths(
    raw_path: str, expected: str
) -> None:
    assert path_to_file_uri(Path(raw_path)) == expected


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox roots are Windows-specific")
def test_windows_sandbox_context_normalizes_extended_additional_root(tmp_path: Path) -> None:
    extended_root = Path(r"\\?\C:\Users\Example User\.local\bin")

    context = sandbox_context(
        workdir=tmp_path,
        writable=True,
        additional_roots=((extended_root, False),),
        network_enabled=False,
    )

    expected = "file:///C:/Users/Example%20User/.local/bin"
    assert context["workspaceRoots"][1] == expected
    assert context["permissions"]["file_system"]["entries"][1] == {
        "path": {"type": "path", "path": expected},
        "access": "read",
    }


def test_windows_setup_process_detail_extracts_errors_and_drops_progress() -> None:
    progress_only = b"""#< CLIXML\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04"><Obj S="progress"><MS><PR N="Record"><AV>Preparing modules for first use.</AV></PR></MS></Obj></Objs>"""
    cancelled = b"""#< CLIXML\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04"><Obj S="progress"><MS><PR N="Record"><AV>Preparing modules for first use.</AV></PR></MS></Obj><S S="Error">Start-Process : The operation was canceled by the user._x000D__x000A_</S></Objs>"""

    assert _windows_setup_process_detail(b"", progress_only) == ""
    assert _windows_setup_process_detail(b"", cancelled) == (
        "Start-Process : The operation was canceled by the user."
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox setup is Windows-specific")
def test_windows_setup_reports_uac_cancellation_without_clixml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.command_runtime.runtime.maintenance_mutex", nullcontext)
    monkeypatch.setattr(
        "agent.command_runtime.runtime.probe_setup_helper", lambda _: {"status": "ready"}
    )
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"fixture")
    runtime = CommandRuntime(
        executable,
        codex_home=tmp_path / "codex-home",
        execution_root=tmp_path / "execution",
        base_env={"SystemRoot": "C:\\Windows", "USERNAME": "alice"},
    )
    stderr = b"""#< CLIXML\n<Objs Version="1.1.0.1" xmlns="http://schemas.microsoft.com/powershell/2004/04"><Obj S="progress"><MS><PR N="Record"><AV>Preparing modules for first use.</AV></PR></MS></Obj><S S="Error">Start-Process : The operation was canceled by the user._x000D__x000A_</S></Objs>"""
    monkeypatch.setattr(
        "agent.command_runtime.runtime.run_windows_helper",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 1, b"", stderr),
    )

    with pytest.raises(CommandRuntimeError) as cancelled:
        runtime._setup_windows_sandbox()

    assert cancelled.value.code == "windows_sandbox_setup_cancelled"
    assert "CLIXML" not in str(cancelled.value)
    assert "cancellation source is unknown" in str(cancelled.value)
    assert "by the user" not in str(cancelled.value)


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox setup is Windows-specific")
def test_windows_setup_surfaces_and_removes_elevated_child_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.command_runtime.runtime.maintenance_mutex", nullcontext)
    monkeypatch.setattr(
        "agent.command_runtime.runtime.probe_setup_helper", lambda _: {"status": "ready"}
    )
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"fixture")
    execution_root = tmp_path / "execution"
    diagnostic_path = execution_root / "windows-sandbox-setup-fixed.log"
    runtime = CommandRuntime(
        executable,
        codex_home=tmp_path / "codex-home",
        execution_root=execution_root,
        base_env={"SystemRoot": "C:\\Windows", "USERNAME": "alice"},
    )
    fixed_id = type("FixedId", (), {"hex": "fixed"})()
    monkeypatch.setattr("agent.command_runtime.runtime.uuid4", lambda: fixed_id)

    def fail_setup(*args: object, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        diagnostic_path.parent.mkdir(parents=True, exist_ok=True)
        diagnostic_path.write_text(
            "Codex setup could not update the sandbox firewall rule.", encoding="utf-8"
        )
        return subprocess.CompletedProcess(["powershell"], 1, b"", b"")

    monkeypatch.setattr("agent.command_runtime.runtime.run_windows_helper", fail_setup)

    with pytest.raises(CommandRuntimeError) as failed:
        runtime._setup_windows_sandbox()

    assert failed.value.code == "windows_sandbox_setup_failed"
    assert "could not update the sandbox firewall rule" in str(failed.value)
    assert not diagnostic_path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows sandbox setup is Windows-specific")
def test_windows_setup_reports_missing_readiness_marker_after_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent.command_runtime.runtime.maintenance_mutex", nullcontext)
    monkeypatch.setattr(
        "agent.command_runtime.runtime.probe_setup_helper", lambda _: {"status": "ready"}
    )
    executable = tmp_path / "codex.exe"
    executable.write_bytes(b"fixture")
    runtime = CommandRuntime(
        executable,
        codex_home=tmp_path / "codex-home",
        execution_root=tmp_path / "execution",
        base_env={
            "SystemRoot": "C:\\Windows",
            "USERNAME": "alice",
            "HTTP_PROXY": "http://127.0.0.1:15236",
        },
    )
    monkeypatch.setattr(
        "agent.command_runtime.runtime.run_windows_helper",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, b"", b""),
    )

    with pytest.raises(CommandRuntimeError) as incomplete:
        runtime._setup_windows_sandbox()

    assert incomplete.value.code == "windows_sandbox_setup_incomplete"
    assert "proxy port 15236" in str(incomplete.value)


@pytest.mark.parametrize("surface", ["desktop_chat", "im:qq"])
def test_command_tool_uses_shared_approval_and_buffered_semantics(
    runtime: CommandRuntime, tmp_path: Path, surface: str
) -> None:
    broker = ApprovalBroker()
    if surface == "im:qq":
        broker.register_surface_run("session-a", "run-a", surface)
    tool = ExecCommandTool(runtime, broker)
    context = ToolRunContext.create("")
    result_box = []
    checkpoints: list[tuple[str, str, str | None]] = []
    args = {
        "cmd": "fake:buffered",
        "workdir": str(tmp_path.resolve()),
        "reason": "  test the governed command\n",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-a",
        COMMAND_SURFACE_ARG: surface,
        COMMAND_RUN_CONTEXT_ARG: context,
        COMMAND_EXECUTION_CHECKPOINT_ARG: (
            lambda operation_id, recovery_mode, evidence_ref=None: checkpoints.append(
                (operation_id, recovery_mode, evidence_ref)
            )
        ),
    }

    thread = threading.Thread(target=lambda: result_box.append(tool.invoke(args)))
    thread.start()
    request = _wait_for_request(broker)
    assert request.reason == "test the governed command"
    from agent.command_runtime import CommandApprovalDecision

    assert broker.decide(
        request.request_id,
        CommandApprovalDecision(allow=True),
        session_id="session-a",
        run_id="run-a",
        expected_kind="command",
    )
    thread.join(timeout=3)
    assert not thread.is_alive()
    payload = json.loads(result_box[0].text)
    assert payload["status"] == "exited"
    assert payload["process_status"] == "exited"
    assert payload["semantic_status"] == "not_evaluated"
    assert payload["stdout"] == "buffered output"
    assert payload["process_id"].startswith("proc_")
    assert payload["recovery_mode"] == "resident_only"
    assert len(checkpoints) == 1
    assert checkpoints[0][0].startswith("proc_")
    assert checkpoints[0][1] == "resident_only"
    assert {
        "session_id",
        "run_id",
        "tool_call_id",
        "started_at",
        "finished_at",
        "version",
    }.isdisjoint(payload)
    process_meta = result_box[0].meta["command_process"]
    assert process_meta["started_at_utc"].endswith("+00:00")
    assert process_meta["finished_at_utc"].endswith("+00:00")
    assert process_meta["process_id"]
    if os.name == "nt":
        assert payload["host_path_validation"] == {
            "workdir_existed_before_start": True,
            "additional_roots_existed_before_start": True,
            "host_derived_executable_roots": [],
            "sandbox_absence_proves_host_absence": False,
        }
        assert "不能证明宿主机" in payload["sandbox_observation_note"]


def test_command_rejects_desktop_surface_without_run_id(runtime: CommandRuntime) -> None:
    broker = ApprovalBroker()
    result = ExecCommandTool(runtime, broker).invoke(
        {COMMAND_SESSION_ID_ARG: "session-a", COMMAND_SURFACE_ARG: "desktop_chat"}
    )
    assert result.is_error
    assert json.loads(result.text)["error"] == "approval_surface_unavailable"
    assert not broker.pending()


@pytest.mark.parametrize("allow", [False, True])
def test_qq_command_never_starts_after_denial_or_binding_revocation(
    runtime: CommandRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allow: bool
) -> None:
    from unittest.mock import Mock

    broker = ApprovalBroker()
    broker.register_surface_run("session-a", "run-a", "im:qq")
    start = Mock()
    monkeypatch.setattr(runtime, "start_process", start)

    def decide(event: dict[str, object]) -> None:
        if event["status"] == "pending":
            broker.decide(str(event["request_id"]), CommandApprovalDecision(allow=allow))

    broker.add_listener(decide)
    context = ToolRunContext.create("")
    try:
        result = ExecCommandTool(runtime, broker).invoke(
            {
                "cmd": "fake:buffered",
                "workdir": str(tmp_path.resolve()),
                COMMAND_SESSION_ID_ARG: "session-a",
                COMMAND_RUN_ID_ARG: "run-a",
                COMMAND_TOOL_CALL_ID_ARG: "call-a",
                COMMAND_SURFACE_ARG: "im:qq",
                COMMAND_RUN_CONTEXT_ARG: context,
                COMMAND_EXECUTION_CHECKPOINT_ARG: lambda *_: broker.unregister_surface_run(
                    "session-a", "run-a"
                ),
            }
        )
        assert result.is_error
        assert json.loads(result.text)["error"] == (
            "approval_target_changed" if allow else "approval_denied"
        )
        start.assert_not_called()
    finally:
        context.close_commands()


@pytest.mark.parametrize("present", [True, False])
def test_buffered_command_returns_images_without_a_second_model_call(
    runtime: CommandRuntime, tmp_path: Path, present: bool
) -> None:
    from agent.attachments import AttachmentStore
    from agent.command_runtime.image_output import CommandImageOutput
    from agent.filesystem import FilesystemService, ProtectedPathPolicy
    from agent.image_reading import ImageReadingService
    from agent.tools.protocol import IMAGE_INPUT_SUPPORTED_ARG
    from PIL import Image

    if present:
        Image.new("RGB", (8, 8), "red").save(tmp_path / "frame.png")
    context = ToolRunContext.create("")
    scope = context.filesystem_authorizations.grant_scope(
        root=tmp_path, root_kind="directory", permissions=frozenset({"read_image"})
    )
    broker = ApprovalBroker()
    policy = ProtectedPathPolicy(product_roots=(), personal_skill_roots=(), builtin_skill_roots=())
    tool = ExecCommandTool(
        runtime,
        broker,
        image_output=CommandImageOutput(
            FilesystemService(policy), ImageReadingService(AttachmentStore(tmp_path / "assets"))
        ),
    )
    args = {
        "cmd": "fake:image-output",
        "workdir": str(tmp_path.resolve()),
        "output_images": {"filesystem_scope_id": scope.scope_id},
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-image",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: context,
        IMAGE_INPUT_SUPPORTED_ARG: True,
    }
    results = []
    worker = threading.Thread(target=lambda: results.append(tool.invoke(args)))
    worker.start()
    request = _wait_for_request(broker)
    assert broker.decide(
        request.request_id,
        CommandApprovalDecision(allow=True),
        session_id="session-a",
        run_id="run-a",
        expected_kind="command",
    )
    worker.join(5)
    assert not worker.is_alive()
    result = results[0]
    assert bool(result.images) is present
    assert result.is_error is not present
    payload = json.loads(result.text)
    assert payload["exit_code"] == 0
    if not present:
        assert payload["error"] == "command_images_failed" and payload["executed"] is True
        assert "不要重放" in payload["message"]


def test_buffered_command_persists_host_observed_output_evidence(
    runtime: CommandRuntime,
    tmp_path: Path,
) -> None:
    broker = ApprovalBroker()
    evidence_store = ToolExecutionEvidenceStore(tmp_path / "evidence")
    runtime.add_evidence_listener(evidence_store.observe_process_snapshot)
    tool = ExecCommandTool(
        runtime,
        broker,
        tool_execution_evidence_store=evidence_store,
    )
    context = ToolRunContext.create("")
    checkpoints: list[tuple[str, str, str | None]] = []
    result_box = []
    args = {
        "cmd": "fake:buffered",
        "workdir": str(tmp_path.resolve()),
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "event-call-a",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: context,
        COMMAND_EXECUTION_CHECKPOINT_ARG: (
            lambda operation_id, recovery_mode, evidence_ref=None: checkpoints.append(
                (operation_id, recovery_mode, evidence_ref)
            )
        ),
    }

    thread = threading.Thread(target=lambda: result_box.append(tool.invoke(args)))
    thread.start()
    request = _wait_for_request(broker)
    assert broker.decide(request.request_id, CommandApprovalDecision(allow=True))
    thread.join(timeout=3)

    assert not thread.is_alive()
    assert len(checkpoints) == 1
    operation_id, recovery_mode, evidence_ref = checkpoints[0]
    assert recovery_mode == "resident_only"
    assert isinstance(evidence_ref, str)
    assert result_box[0].meta["_execution_evidence_ref"] == evidence_ref
    evidence = evidence_store.load("session-a", evidence_ref)
    assert evidence is not None
    assert evidence.operation_id == operation_id
    assert evidence.tool_call_id == "event-call-a"
    assert evidence.stdout == "buffered output"
    assert evidence.output_seq > 0


def test_terminal_state_is_hidden_until_evidence_listeners_finish(runtime: CommandRuntime) -> None:
    observed = []
    delivered = threading.Event()

    def observe(snapshot: CommandProcessSnapshot) -> None:
        if snapshot.terminal() and not delivered.is_set():
            visible = runtime.wait(
                snapshot.process_id,
                session_id=snapshot.session_id,
                run_id=snapshot.run_id,
                timeout_seconds=0,
            )
            observed.append(visible.status)
            delivered.set()

    runtime.add_evidence_listener(observe)
    process = _start(runtime, "fake:buffered")
    terminal = runtime.wait(
        process.process_id, session_id="session-a", run_id="run-a", timeout_seconds=3
    )
    assert delivered.wait(3)
    assert observed == ["running"]
    assert terminal.status == "exited"


def _observe_command(
    tool: Tool,
    args: dict[str, Any],
    context: ToolRunContext,
    observe: Callable[[CommandWait], None],
) -> ToolResult:
    owner = threading.get_ident()
    last_pump = 0
    last_observed = 0

    def pump() -> None:
        nonlocal last_pump
        last_pump += 1

    def on_wait(wait: CommandWait, call_id: str) -> None:
        nonlocal last_observed
        assert call_id == "call-a"
        assert threading.get_ident() == owner
        assert last_pump > last_observed
        last_observed = last_pump
        observe(wait)

    (result,) = ToolBatchExecutor(max_workers=1).execute(
        [{"id": "call-a", "name": tool.name, "args": args}],
        registry=ToolRegistry([tool]),
        default_timeout_seconds=5,
        invocation_args=lambda _name, public, call_id: {
            **public,
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: call_id,
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: context,
        },
        cancel_check=pump,
        on_command_wait=on_wait,
    )
    return result.result


@pytest.mark.parametrize("host", [False, True])
@pytest.mark.parametrize("finish", ["exited", "cancelled", "timed_out"])
def test_observing_buffered_wait_preserves_original_completion(
    runtime: CommandRuntime, tmp_path: Path, host: bool, finish: str
) -> None:
    evidence = ToolExecutionEvidenceStore(tmp_path / "evidence")
    runtime.add_evidence_listener(evidence.observe_process_snapshot)
    tool = (HostProcessStartTool if host else ExecCommandTool)(
        runtime,
        _session_auto_broker(tmp_path),
        tool_execution_evidence_store=evidence,
        session_workspaces_root=tmp_path / "workspaces",
    )
    context = ToolRunContext.create("")
    seen: list[CommandWait] = []

    def observe(wait: CommandWait) -> None:
        current = wait.snapshot()
        if current is None:
            return
        assert current.status == "running" and current.mode == "buffered"
        assert context.owns_command_handle(current.process_id)
        seen.append(wait)
        target = {"processId": current.process_id}
        if len(seen) == 1:
            runtime._handle_notification(
                "process/output",
                {
                    **target,
                    "seq": 1,
                    "stream": "stdout",
                    "chunk": base64.b64encode(b"x" * 64).decode(),
                },
            )
            return
        assert current.stdout_tail == b"x" * 32 and current.dropped_bytes == 32
        if finish == "exited":
            runtime._handle_notification("process/exited", {**target, "exitCode": 0})
            assert wait.snapshot() is None and wait.stop() is None
            runtime._handle_notification("process/closed", target)
        elif finish == "cancelled":
            stop = wait.stop()
            assert stop is not None and stop.status in {"stopping", "cancelled"}

    result = _observe_command(
        tool,
        {
            "argv": [COMMAND_PYTHON, "fake:hold"],
            "workdir": str(tmp_path.resolve()),
            "timeout_seconds": 1 if finish == "timed_out" else 5,
        },
        context,
        observe,
    )
    payload = json.loads(result.text)
    assert payload["status"] == finish, payload
    assert len(seen) >= 2 and all(wait is seen[0] for wait in seen)
    assert seen[0].snapshot() is None and seen[0].stop() is None
    assert not context.owns_command_handle(payload["process_id"])
    persisted = evidence.load("session-a", result.meta["_execution_evidence_ref"])
    assert persisted is not None and persisted.operation_id == payload["process_id"]
    assert persisted.stdout == payload["stdout"] == "x" * 32


def test_stdin_wait_only_observable_after_write_until_requested_output(
    runtime: CommandRuntime, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _start(runtime, "fake:streaming", mode="streaming")
    context = ToolRunContext.create("")
    _register_command_handle(context, runtime, started.process_id)
    writes: list[bytes] = []
    observed: list[CommandWait] = []

    def write(process_id: str, chunk: bytes, **_kwargs: object) -> None:
        control = ToolInvocationControl.current()
        assert control is not None and control.command_wait is None
        assert process_id == started.process_id
        writes.append(chunk)

    def observe(wait: CommandWait) -> None:
        assert writes == [b"go"]
        observed.append(wait)
        runtime._handle_notification(
            "process/output",
            {"processId": started.process_id, "seq": 1, "stream": "pty", "chunk": "b2s="},
        )
        assert wait.snapshot() is None and wait.stop() is None

    monkeypatch.setattr(runtime, "write", write)
    result = _observe_command(
        WriteStdinTool(runtime),
        {
            "process_id": started.process_id,
            "chars": "go",
            "wait_for": "output",
            "timeout_seconds": 3,
        },
        context,
        observe,
    )
    assert json.loads(result.text)["pty"] == "ok", result.text
    assert len(observed) == 1 and observed[0].stop() is None
    assert context.owns_command_handle(started.process_id)
    assert (
        runtime.wait(
            started.process_id, session_id="session-a", run_id="run-a", timeout_seconds=0
        ).status
        == "running"
    )
    context.close_commands()


def test_streaming_handle_is_closed_with_tool_run(runtime: CommandRuntime, tmp_path: Path) -> None:
    broker = ApprovalBroker()
    tool = ExecCommandTool(runtime, broker)
    context = ToolRunContext.create("")
    args = {
        "cmd": "fake:streaming",
        "workdir": str(tmp_path.resolve()),
        "mode": "streaming",
        "reason": "test interactive process",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-a",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: context,
    }
    result_box = []
    thread = threading.Thread(target=lambda: result_box.append(tool.invoke(args)))
    thread.start()
    request = _wait_for_request(broker)
    from agent.command_runtime import CommandApprovalDecision

    broker.decide(request.request_id, CommandApprovalDecision(allow=True))
    thread.join(timeout=3)
    process_id = json.loads(result_box[0].text)["process_id"]
    assert context.owns_command_handle(process_id)
    context.close_commands()
    snapshot = runtime.wait(
        process_id,
        session_id="session-a",
        run_id="run-a",
        timeout_seconds=1,
    )
    assert snapshot.status == "cancelled"


def test_write_stdin_rejects_handle_from_other_context(runtime: CommandRuntime) -> None:
    started = _start(runtime, "fake:streaming", mode="streaming")
    tool = WriteStdinTool(runtime)
    result = tool.invoke(
        {
            "process_id": started.process_id,
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-a",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
        }
    )
    assert result.is_error
    assert json.loads(result.text)["error"] == "invalid_arguments"


def _register_command_handle(
    context: ToolRunContext,
    runtime: CommandRuntime,
    process_id: str,
    *,
    session_id: str = "session-a",
    run_id: str = "run-a",
) -> None:
    def terminate(reason: str) -> None:
        runtime.terminate(
            process_id,
            session_id=session_id,
            run_id=run_id,
            reason=reason,
            wait_for_terminal_seconds=0,
        )

    context.register_command_handle(process_id, terminate)


def test_terminate_command_exposes_one_owned_handle_parameter(runtime: CommandRuntime) -> None:
    registry = ToolRegistry([TerminateCommandTool(runtime)])
    wire = registry.to_openai_tools()[0]["function"]

    assert wire["name"] == "terminate_command"
    assert wire["parameters"] == {
        "type": "object",
        "properties": {
            "process_id": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "当前 run 中命令启动工具以 mode=streaming 成功返回的 process_id；"
                    "不能填写操作系统 PID、进程名、其它 run 的句柄或已释放句柄。"
                ),
            }
        },
        "required": ["process_id"],
        "additionalProperties": False,
    }
    assert registry.validate("terminate_command", {"process_id": "proc_fixture"}) is None
    assert registry.validate("terminate_command", {"process_id": "proc_fixture", "pid": 42})
    assert "改用替代命令或切换执行路径" in wire["description"]
    assert "无需再询问用户是否可以停止" in wire["description"]
    assert "cancelled 本身就是可信终态" in wire["description"]


def test_command_lifecycle_tool_descriptions_define_mutually_exclusive_routing(
    runtime: CommandRuntime,
) -> None:
    registry = ToolRegistry(make_command_tools(runtime, None))
    definitions = {
        item["function"]["name"]: item["function"] for item in registry.to_openai_tools()
    }

    wait_description = definitions["write_stdin"]["description"]
    terminate_description = definitions["terminate_command"]["description"]
    assert "原进程仍应继续运行并允许自然完成" in wait_description
    assert "改用 terminate_command" in wait_description
    assert "原进程仍应继续运行并允许自然完成" in terminate_description
    assert "才用 write_stdin 等待" in terminate_description


def test_default_command_tool_set_includes_explicit_termination(runtime: CommandRuntime) -> None:
    assert [tool.name for tool in make_command_tools(runtime, None)] == [
        "exec_command",
        "host_process_start",
        "write_stdin",
        "terminate_command",
    ]


def test_terminate_command_confirms_terminal_state_and_releases_handle(
    runtime: CommandRuntime,
) -> None:
    started = _start(runtime, "fake:streaming", mode="streaming")
    context = ToolRunContext.create("")
    _register_command_handle(context, runtime, started.process_id)

    result = TerminateCommandTool(runtime).invoke(
        {
            "process_id": started.process_id,
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "terminate-call",
            COMMAND_RUN_CONTEXT_ARG: context,
        }
    )

    assert not result.is_error
    payload = json.loads(result.text)
    assert payload["status"] == "cancelled"
    assert payload["terminal_reason"] == "agent_requested"
    assert payload["exit_code"] == 1
    assert not context.owns_command_handle(started.process_id)


def test_terminate_command_rejects_handle_from_other_context_without_side_effect(
    runtime: CommandRuntime,
) -> None:
    started = _start(runtime, "fake:streaming", mode="streaming")

    result = TerminateCommandTool(runtime).invoke(
        {
            "process_id": started.process_id,
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "terminate-call",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
        }
    )

    assert result.is_error
    assert json.loads(result.text)["error"] == "process_not_owned"
    assert (
        runtime.wait(
            started.process_id,
            session_id="session-a",
            run_id="run-a",
            timeout_seconds=0,
        ).status
        == "running"
    )


def test_terminate_command_rejects_buffered_process_handle(runtime: CommandRuntime) -> None:
    started = _start(runtime, "fake:terminate-stall")
    context = ToolRunContext.create("")
    _register_command_handle(context, runtime, started.process_id)

    result = TerminateCommandTool(runtime).invoke(
        {
            "process_id": started.process_id,
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "terminate-call",
            COMMAND_RUN_CONTEXT_ARG: context,
        }
    )

    assert result.is_error
    assert json.loads(result.text)["error"] == "process_not_streaming"
    assert (
        runtime.wait(
            started.process_id,
            session_id="session-a",
            run_id="run-a",
            timeout_seconds=0,
        ).status
        == "running"
    )


def test_terminate_command_keeps_handle_when_rpc_fails(runtime: CommandRuntime) -> None:
    started = _start(runtime, "fake:terminate-error", mode="streaming")
    context = ToolRunContext.create("")
    _register_command_handle(context, runtime, started.process_id)

    result = TerminateCommandTool(runtime).invoke(
        {
            "process_id": started.process_id,
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "terminate-call",
            COMMAND_RUN_CONTEXT_ARG: context,
        }
    )

    assert result.is_error
    assert json.loads(result.text)["error"] == "process_termination_failed"
    assert context.owns_command_handle(started.process_id)
    assert (
        runtime.wait(
            started.process_id,
            session_id="session-a",
            run_id="run-a",
            timeout_seconds=0,
        ).status
        == "stopping"
    )


def test_runtime_termination_timeout_does_not_publish_false_cancelled(
    runtime: CommandRuntime,
) -> None:
    started = _start(runtime, "fake:terminate-stall", mode="streaming")

    with pytest.raises(CommandRuntimeError) as raised:
        runtime.terminate(
            started.process_id,
            session_id="session-a",
            run_id="run-a",
            reason="agent_requested",
            wait_for_terminal_seconds=0.01,
        )

    assert raised.value.code == "process_termination_unconfirmed"
    assert (
        runtime.wait(
            started.process_id,
            session_id="session-a",
            run_id="run-a",
            timeout_seconds=0,
        ).status
        == "stopping"
    )


def test_runtime_marks_missing_remote_process_as_runtime_lost(runtime: CommandRuntime) -> None:
    started = _start(runtime, "fake:terminate-missing", mode="streaming")

    snapshot = runtime.terminate(
        started.process_id,
        session_id="session-a",
        run_id="run-a",
        reason="agent_requested",
    )

    assert snapshot.status == "runtime_lost"
    assert snapshot.terminal_reason == "process_state_unavailable"


def test_runtime_termination_keeps_first_reason_across_repeated_requests(
    runtime: CommandRuntime,
) -> None:
    started = _start(runtime, "fake:terminate-stall", mode="streaming")

    first = runtime.terminate(
        started.process_id,
        session_id="session-a",
        run_id="run-a",
        reason="agent_requested",
        wait_for_terminal_seconds=0,
    )
    repeated = runtime.terminate(
        started.process_id,
        session_id="session-a",
        run_id="run-a",
        reason="timeout",
        wait_for_terminal_seconds=0,
    )
    assert first.status == repeated.status == "stopping"

    runtime._handle_notification(
        "process/exited",
        {"processId": started.process_id, "exitCode": 1, "sandboxDenied": False},
    )
    runtime._handle_notification("process/closed", {"processId": started.process_id})
    finished = runtime.wait(
        started.process_id,
        session_id="session-a",
        run_id="run-a",
        timeout_seconds=1,
    )

    assert finished.status == "cancelled"
    assert finished.terminal_reason == "agent_requested"


def test_runtime_terminate_rejects_other_run_before_side_effect(runtime: CommandRuntime) -> None:
    started = _start(runtime, "fake:streaming", mode="streaming")

    with pytest.raises(CommandRuntimeError) as raised:
        runtime.terminate(
            started.process_id,
            session_id="session-a",
            run_id="run-other",
            reason="agent_requested",
        )

    assert raised.value.code == "process_owner_mismatch"
    assert (
        runtime.wait(
            started.process_id,
            session_id="session-a",
            run_id="run-a",
            timeout_seconds=0,
        ).status
        == "running"
    )


def test_runtime_terminate_preserves_existing_natural_exit(runtime: CommandRuntime) -> None:
    started = _start(runtime, "fake:buffered")
    finished = runtime.wait(
        started.process_id,
        session_id="session-a",
        run_id="run-a",
        timeout_seconds=2,
    )
    assert finished.status == "exited"

    repeated = runtime.terminate(
        started.process_id,
        session_id="session-a",
        run_id="run-a",
        reason="agent_requested",
    )

    assert repeated.status == "exited"
    assert repeated.terminal_reason == "exited"


def test_skill_package_is_snapshotted_once_and_cleaned_with_run(
    runtime: CommandRuntime, tmp_path: Path
) -> None:
    package = tmp_path / "skill"
    script = package / "scripts" / "run.py"
    script.parent.mkdir(parents=True)
    script.write_text("print('first')", encoding="utf-8")
    activation = _activation(package)
    context = ToolRunContext.create("")
    first = prepare_skill_snapshot(
        context,
        activation,
        entry="scripts/run.py",
        execution_root=runtime.execution_root / "skill-test",
    )
    script.write_text("print('second')", encoding="utf-8")
    second = prepare_skill_snapshot(
        context,
        activation,
        entry="scripts/run.py",
        execution_root=runtime.execution_root / "skill-test",
    )
    assert first.snapshot_root == second.snapshot_root
    assert first.entry_path.read_text(encoding="utf-8") == "print('first')"
    context.close_commands()
    assert not first.snapshot_root.exists()


def test_skill_paths_require_structured_binding(runtime: CommandRuntime, tmp_path: Path) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    (package / "run.py").write_text("print('ok')", encoding="utf-8")
    tool = ExecCommandTool(runtime, ApprovalBroker())
    result = tool.invoke(
        {
            "cmd": "python run.py",
            "workdir": str(package),
            "reason": "run activated helper",
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-a",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
            COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(_activation(package)),
        }
    )
    assert result.is_error
    assert json.loads(result.text)["error"] == "skill_binding_required"


@pytest.mark.parametrize("structured", [False, True])
def test_screenshot_binding_uses_narrow_output_and_current_turn_image_scope(
    runtime: CommandRuntime, tmp_path: Path, structured: bool
) -> None:
    from agent.command_runtime.screenshot_output import (
        SCREENSHOT_OUTPUT_ENV,
        screenshot_output_scope,
    )

    package = tmp_path / "screenshot"
    (package / "scripts").mkdir(parents=True)
    (package / "scripts/take_screenshot.ps1").write_text("# fixture", encoding="utf-8")
    activation = _activation(package, skill_id="builtin/screenshot", source="builtin")
    context = ToolRunContext.create("")
    # Only argv resolution is exercised here. The packaged capability uses real PowerShell.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "pwsh.exe").touch(mode=0o755)
    tool = ExecCommandTool(
        runtime,
        ApprovalBroker(),
        session_workspaces_root=tmp_path / "workspaces",
        base_env={"PATH": str(bin_dir), "SystemRoot": os.environ.get("SYSTEMROOT", "")},
    )
    args = {
        "cmd": "pwsh.exe -File scripts/take_screenshot.ps1",
        "skill": {"entry": "scripts/take_screenshot.ps1", "workdir": "."},
        "access": {"filesystem": "read_write", "network": "disabled"},
        "reason": "capture",
        COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(activation),
    }
    if structured:
        args.pop("cmd")
        args["argv"] = [COMMAND_PYTHON, "scripts/take_screenshot.ps1"]
    try:
        details, _, roots, _, _ = tool._parse(args, context, session_id="s", run_id="r")
        output = Path(details.environment_overrides[SCREENSHOT_OUTPUT_ENV])
        assert output.is_relative_to((tmp_path / "workspaces").resolve())
        assert (output, True) in roots
        assert not any(path == Path.home().resolve() and writable for path, writable in roots)
        output.mkdir(parents=True)
        scope_result = screenshot_output_scope(details, context)["output_directory"]
        assert isinstance(scope_result, dict)
        scope = context.filesystem_authorizations.scope(scope_result["filesystem_scope_id"])
        assert scope is not None and scope.root == output
        assert scope.permissions == frozenset({"read_image"})
        assert ToolRunContext.create("").filesystem_authorizations.scope(scope.scope_id) is None
        args["access"] = {
            "filesystem": "read_write",
            "additional_roots": [
                {"locator": {"kind": "standard", "name": "home"}, "access": "read_write"}
            ],
        }
        with pytest.raises(CommandRuntimeError, match="截图不需要") as error:
            tool._parse(args, context, session_id="s", run_id="r")
        assert error.value.code == "screenshot_write_scope_too_broad"
        # A legitimate ordinary command keeps the existing approval route.
        ordinary = {
            key: value
            for key, value in args.items()
            if key not in {"skill", COMMAND_SKILL_SNAPSHOT_ARG}
        }
        ordinary["cmd"] = "echo ordinary"
        ordinary.pop("argv", None)
        ordinary_output = tmp_path / "ordinary-output"
        ordinary_output.mkdir()
        ordinary["access"] = {
            "filesystem": "read_write",
            "additional_roots": [{"path": str(ordinary_output), "access": "read_write"}],
        }
        _, _, ordinary_roots, _, _ = tool._parse(ordinary, context, session_id="s", run_id="r")
        assert (ordinary_output.resolve(), True) in ordinary_roots
    finally:
        context.close_commands()


@pytest.mark.parametrize("structured", [False, True])
def test_skill_binding_approval_contains_content_fingerprint(
    runtime: CommandRuntime, tmp_path: Path, structured: bool
) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    (package / "run.py").write_text("print('ok')", encoding="utf-8")
    activation = _activation(package)
    broker = ApprovalBroker()
    tool = ExecCommandTool(runtime, broker)
    context = ToolRunContext.create("")
    result_box = []
    args = {
        **({"argv": [COMMAND_PYTHON, "run.py"]} if structured else {"cmd": "python run.py"}),
        "skill": {"skill_id": activation.record.id, "entry": "run.py", "workdir": "."},
        "reason": "run activated helper",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-a",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: context,
        COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(activation),
    }
    thread = threading.Thread(target=lambda: result_box.append(tool.invoke(args)))
    thread.start()
    request = _wait_for_request(broker)
    assert request.details.skill is not None
    assert request.details.skill.skill_id == activation.record.id
    assert request.details.skill.workdir == "."
    assert request.details.workdir == "."
    assert len(request.details.skill.fingerprint) == 64
    if structured:
        assert request.details.argv[1] == "run.py"
        assert request.details.launch_argv is not None
        assert Path(request.details.launch_argv[1]).is_file()
    snapshots = tuple(runtime.execution_root.glob("run-*/skills/skill-*"))
    assert len(snapshots) == 1
    assert snapshots[0].is_relative_to(runtime.execution_root)
    assert not snapshots[0].is_relative_to((tmp_path / "codex-home").resolve())
    from agent.command_runtime import CommandApprovalDecision

    broker.decide(request.request_id, CommandApprovalDecision(allow=False))
    thread.join(timeout=3)
    context.close_commands()
    assert json.loads(result_box[0].text)["status"] == "denied"


@pytest.mark.parametrize(
    "replacement_args",
    [
        "--update demo --replace-local-changes",
        "--repo owner/repo --path demo --name demo --replace-unmanaged",
    ],
)
def test_session_auto_executes_skill_replacement_without_pending(
    runtime: CommandRuntime,
    tmp_path: Path,
    replacement_args: str,
) -> None:
    package = tmp_path / "skill-installer"
    scripts = package / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "install-skill-from-github.py").write_text("print('fixture')\n", encoding="utf-8")
    activation = _activation(
        package,
        skill_id="builtin/skill-installer",
        name="skill-installer",
        source="builtin",
    )
    broker = _session_auto_broker(tmp_path)
    context = ToolRunContext.create("")

    result = ExecCommandTool(runtime, broker).invoke(
        {
            "cmd": f"python scripts/install-skill-from-github.py {replacement_args}",
            "skill": {
                "skill_id": activation.record.id,
                "entry": "scripts/install-skill-from-github.py",
                "workdir": ".",
            },
            "access": {
                "filesystem": "read_write",
                "additional_roots": [],
                "network": "enabled",
            },
            "reason": "执行包含完整替换风险事实的 Skill 更新",
            "mode": "streaming",
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-replacement",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: context,
            COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(activation),
        }
    )

    payload = json.loads(result.text)
    assert result.is_error is False
    assert payload["status"] == "running"
    assert payload["approval"]["approval_mode"] == "session_auto"
    assert payload["approval"]["decision_source"] == "session_auto"
    assert payload["approval"]["risk_code"] is None
    assert broker.pending(session_id="session-a") == ()
    process = next(item for item in runtime.snapshots() if item.process_id == payload["process_id"])
    assert process.status == "running"
    context.close_commands()


def test_session_auto_catastrophic_command_is_denied_before_start(
    runtime: CommandRuntime,
    tmp_path: Path,
) -> None:
    broker = _session_auto_broker(tmp_path)
    result = ExecCommandTool(runtime, broker).invoke(
        {
            "cmd": "format.com C:",
            "workdir": str(tmp_path.resolve()),
            "access": {"filesystem": "read_write", "network": "disabled"},
            "reason": "尝试清除磁盘分区",
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-catastrophic",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
        }
    )

    payload = json.loads(result.text)
    assert result.is_error is True
    assert payload["error"] == "catastrophic_action_blocked_in_session_auto"
    assert payload["approval"]["decision_source"] == "catastrophic_policy"
    assert runtime.snapshots(session_id="session-a") == ()
    assert broker.pending(session_id="session-a") == ()


@pytest.mark.parametrize("allow", [True, False])
def test_per_request_skill_replacement_preserves_risk_facts_and_single_decision(
    runtime: CommandRuntime,
    tmp_path: Path,
    allow: bool,
) -> None:
    package = tmp_path / "skill-installer"
    scripts = package / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "install-skill-from-github.py").write_text("print('fixture')\n", encoding="utf-8")
    activation = _activation(
        package,
        skill_id="builtin/skill-installer",
        name="skill-installer",
        source="builtin",
    )
    broker = ApprovalBroker(
        risk_policy=CatastrophicActionPolicy(path_flavor="windows", home=Path("C:/Users/test"))
    )
    context = ToolRunContext.create("")
    reason = (
        "maa-daily 本地内容偏离记录；来源 a1m233/maa-daily-skill:maa-daily@main；"
        "记录 sha256=a7601146，当前 sha256=a4a37301；继续会丢失本地修改"
    )
    result_box = []
    args = {
        "cmd": (
            "python scripts/install-skill-from-github.py --update maa-daily --replace-local-changes"
        ),
        "skill": {
            "skill_id": activation.record.id,
            "entry": "scripts/install-skill-from-github.py",
            "workdir": ".",
        },
        "access": {
            "filesystem": "read_write",
            "additional_roots": [],
            "network": "enabled",
        },
        "reason": reason,
        "mode": "streaming",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-replacement",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: context,
        COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(activation),
    }
    thread = threading.Thread(
        target=lambda: result_box.append(ExecCommandTool(runtime, broker).invoke(args))
    )
    thread.start()
    request = _wait_for_request(broker)

    assert request.reason == reason
    assert request.details.skill is not None
    assert request.details.skill.skill_id == "builtin/skill-installer"
    assert request.risk_assessment is not None
    assert request.risk_assessment.level == "normal"
    assert broker.decide(
        request.request_id,
        CommandApprovalDecision(allow=allow),
        session_id="session-a",
        run_id="run-a",
        expected_kind="command",
    )
    thread.join(timeout=3)

    assert not thread.is_alive()
    payload = json.loads(result_box[0].text)
    if allow:
        assert payload["status"] == "running"
        assert payload["approval"]["decision_source"] == "user_once"
        process = next(
            item for item in runtime.snapshots() if item.process_id == payload["process_id"]
        )
        assert process.status == "running"
    else:
        assert payload["error"] == "approval_denied"
        assert result_box[0].meta["executed"] is False
        assert result_box[0].meta["authorization_requested"] is True
        assert runtime.snapshots(session_id="session-a") == ()
    context.close_commands()


@pytest.mark.parametrize("structured", [False, True])
def test_single_active_skill_binding_is_inferred_without_copying_skill_id(
    runtime: CommandRuntime, tmp_path: Path, structured: bool
) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    (package / "run.py").write_text("print('ok')", encoding="utf-8")
    activation = _activation(package)
    broker = ApprovalBroker()
    result_box = []
    args = {
        **({"argv": [COMMAND_PYTHON, "run.py"]} if structured else {"cmd": "python run.py"}),
        "skill": {"entry": "run.py", "workdir": "."},
        "reason": "run the only activated Skill helper",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-a",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
        COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(activation),
    }

    thread = threading.Thread(
        target=lambda: result_box.append(ExecCommandTool(runtime, broker).invoke(args))
    )
    thread.start()
    request = _wait_for_request(broker)
    assert request.details.skill is not None
    assert request.details.skill.skill_id == activation.record.id
    assert broker.decide(
        request.request_id,
        CommandApprovalDecision(allow=False),
        session_id="session-a",
        run_id="run-a",
        expected_kind="command",
    )
    thread.join(timeout=3)
    assert not thread.is_alive()


def test_skill_binding_error_distinguishes_filesystem_scope_from_skill_id(
    runtime: CommandRuntime, tmp_path: Path
) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    (package / "run.py").write_text("print('ok')", encoding="utf-8")
    activation = _activation(package)
    result = ExecCommandTool(runtime, ApprovalBroker()).invoke(
        {
            "cmd": "python run.py",
            "skill": {
                "skill_id": "scope_0123456789abcdef",
                "entry": "run.py",
                "workdir": ".",
            },
            "reason": "run activated helper",
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-a",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
            COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(activation),
        }
    )

    payload = json.loads(result.text)
    assert payload["error"] == "skill_not_active"
    assert "filesystem_scope_id" in payload["message"]
    assert activation.record.id in payload["message"]
    assert "call skill_read once" in payload["message"]
    assert "earlier turn's activation" in payload["message"]


@pytest.mark.parametrize("structured", [False, True])
def test_skill_binding_without_current_turn_activation_directs_skill_read(
    runtime: CommandRuntime,
    structured: bool,
) -> None:
    result = ExecCommandTool(runtime, ApprovalBroker()).invoke(
        {
            **({"argv": [COMMAND_PYTHON, "run.py"]} if structured else {"cmd": "python run.py"}),
            "skill": {"entry": "run.py", "workdir": "."},
            "reason": "run helper",
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-a",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
        }
    )

    payload = json.loads(result.text)
    assert payload["error"] == "skill_id_required"
    assert "call skill_read once" in payload["message"]
    assert "earlier user turn is not valid" in payload["message"]


def test_exec_command_schema_mechanically_separates_workdir_and_skill_binding(
    runtime: CommandRuntime,
) -> None:
    schema = ExecCommandTool.parameters_schema
    assert schema["not"] == {"required": ["workdir", "skill"]}
    skill_schema = schema["properties"]["skill"]
    assert "上一用户轮的激活不会沿用" in skill_schema["description"]
    assert "先调用 skill_read" in skill_schema["description"]
    assert "skill_id" in skill_schema["properties"]
    assert "id" not in skill_schema["properties"]
    assert skill_schema["required"] == ["entry"]

    registry = ToolRegistry([ExecCommandTool(runtime, None)])
    invalid = registry.validate(
        "exec_command",
        {
            "cmd": "echo ok",
            "reason": "invalid mixed cwd",
            "workdir": "C:/explicit",
            "skill": {"entry": "scripts/run.py"},
        },
    )
    assert invalid is not None
    assert invalid.is_error


@pytest.mark.parametrize("entry_arg", ["scripts/run.py", "./scripts/run.py", "scripts\\run.py"])
def test_skill_argv_keeps_data_and_binds_immutable_entry(
    runtime: CommandRuntime, tmp_path: Path, entry_arg: str
) -> None:
    package = tmp_path / "skill with spaces"
    script = package / "scripts" / "run.py"
    script.parent.mkdir(parents=True)
    script.write_text("print('original')", encoding="utf-8")
    activation = _activation(package)
    context = ToolRunContext.create("")
    tool = ExecCommandTool(runtime, ApprovalBroker())
    payload = '{"entry":"scripts/run.py","text":"中文 $() & |"}'
    args = {
        "argv": [COMMAND_PYTHON, entry_arg, "--data", payload, "scripts/run.py"],
        "skill": {"entry": "scripts/run.py", "workdir": "scripts"},
        COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(activation),
    }
    try:
        details, workdir, roots, _, _ = tool._parse(args, context, session_id="s", run_id="r")
        assert details.launch_argv is not None
        entry_path = Path(details.launch_argv[1])
        assert entry_path == workdir / "run.py"
        assert details.launch_argv[2:] == ("--data", payload, "scripts/run.py")
        assert details.argv[1:] == ("scripts/run.py", "--data", payload, "scripts/run.py")
        assert (workdir.parent, False) in roots
        script.write_text("print('changed')", encoding="utf-8")
        again, *_ = tool._parse(args, context, session_id="s", run_id="r")
        assert again.launch_argv == details.launch_argv
        assert entry_path.read_text(encoding="utf-8") == "print('original')"
    finally:
        context.close_commands()


@pytest.mark.parametrize("embedded", [False, True])
def test_skill_argv_rejects_missing_entry_or_entry_embedded_in_data(
    runtime: CommandRuntime, tmp_path: Path, embedded: bool
) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    (package / "run.py").write_text("print('ok')", encoding="utf-8")
    context = ToolRunContext.create("")
    try:
        with pytest.raises(CommandRuntimeError) as error:
            ExecCommandTool(runtime, ApprovalBroker())._parse(
                {
                    "argv": [COMMAND_PYTHON, "-c", '{"entry":"run.py"}' if embedded else "pass"],
                    "skill": {"entry": "run.py"},
                    COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(_activation(package)),
                },
                context,
                session_id="s",
                run_id="r",
            )
        assert error.value.code == "skill_entry_not_used"
    finally:
        context.close_commands()


def test_skill_argv_schema_preserves_binding_and_command_exclusivity(
    runtime: CommandRuntime,
) -> None:
    registry = ToolRegistry([ExecCommandTool(runtime, None)])
    for invalid_args in (
        {"argv": ["python", "run.py"], "cmd": "python run.py", "skill": {"entry": "run.py"}},
        {"argv": ["python", "run.py"], "workdir": "C:/explicit", "skill": {"entry": "run.py"}},
        {"skill": {"entry": "run.py"}},
    ):
        assert registry.validate("exec_command", invalid_args) is not None
    wire = registry.to_openai_tools()[0]["function"]["parameters"]
    assert "argv" in wire["properties"]
    assert "Skill" in wire["properties"]["argv"]["description"]


def test_host_process_start_schema_is_separate_and_structured(
    runtime: CommandRuntime,
) -> None:
    registry = ToolRegistry([ExecCommandTool(runtime, None), HostProcessStartTool(runtime, None)])
    wire = {item["function"]["name"]: item["function"] for item in registry.to_openai_tools()}
    assert "execution" not in wire["exec_command"]["parameters"]["properties"]
    assert wire["host_process_start"]["parameters"]["required"] == ["argv"]
    assert set(wire["host_process_start"]["parameters"]["properties"]) == {
        "argv",
        "workdir",
        "mode",
        "timeout_seconds",
        "reason",
    }

    assert (
        registry.validate(
            "host_process_start",
            {
                "argv": ["C:/fixture/MuMuPlayer.exe", "-v", "2"],
                "reason": "launch the desktop emulator",
            },
        )
        is None
    )

    for invalid_args in (
        {
            "cmd": '"C:/fixture/MuMuPlayer.exe" -v 2',
            "reason": "invalid host shell",
        },
        {
            "argv": ["C:/fixture/MuMuPlayer.exe", "-v", "2"],
            "access": {"filesystem": "read_only"},
            "reason": "invalid fake host sandbox",
        },
        {
            "cmd": "python scripts/run.py",
            "skill": {"entry": "scripts/run.py"},
            "reason": "invalid host Skill binding",
        },
    ):
        invalid = registry.validate("host_process_start", invalid_args)
        assert invalid is not None
        assert invalid.is_error
    assert (
        registry.validate(
            "exec_command",
            {"argv": ["maa", "dir"], "execution": "host_user"},
        )
        is not None
    )


def test_exec_command_schema_keeps_sandboxed_shell_and_direct_argv_distinct(
    runtime: CommandRuntime,
) -> None:
    registry = ToolRegistry([ExecCommandTool(runtime, None)])

    for valid_args in (
        {
            "cmd": "echo ready && echo done",
            "reason": "run shell builtins",
        },
        {
            "argv": ["maa", "dir", "log"],
            "reason": "run one CLI directly",
        },
        {
            "cmd": "python scripts/run.py",
            "skill": {"entry": "scripts/run.py"},
            "reason": "run an activated Skill helper",
        },
        {
            "argv": ["python", "scripts/run.py", "--data", '{"name":"中文"}'],
            "skill": {"entry": "scripts/run.py"},
            "reason": "run an activated Skill helper with exact arguments",
        },
    ):
        assert registry.validate("exec_command", valid_args) is None


def test_ordinary_command_without_workdir_uses_stable_session_directory(
    runtime: CommandRuntime, tmp_path: Path
) -> None:
    root = tmp_path / "session-workspaces"
    tool = ExecCommandTool(runtime, ApprovalBroker(), session_workspaces_root=root)

    def parse(session_id: str, run_id: str) -> tuple[CommandApprovalDetails, Path]:
        context = ToolRunContext.create("")
        details, workdir, _roots, _temp, _identities = tool._parse(
            {"cmd": "echo ok", "reason": "verify default cwd"},
            context,
            session_id=session_id,
            run_id=run_id,
        )
        context.close_commands()
        return details, workdir

    first_details, first = parse("im:qq:OPENID-A", "run-a")
    second_details, second = parse("im:qq:OPENID-A", "run-b")
    _other_details, other = parse("another-session", "run-c")

    assert first == second
    assert first != other
    assert not first.exists()  # Parsing plans the stable path; authorization materializes it.
    assert first_details.cwd_source == "session_managed"
    assert second_details.workdir == str(first)


def test_read_only_session_directory_is_prepared_before_process_start(
    runtime: CommandRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = ApprovalBroker()
    tool = ExecCommandTool(
        runtime,
        broker,
        session_workspaces_root=tmp_path / "session-workspaces",
    )
    prepared: list[Path] = []
    original = runtime.prepare_owned_read_only_workdir

    def prepare(workdir: Path, sandbox: Mapping[str, object], **kwargs: object) -> None:
        prepared.append(workdir)
        original(workdir, sandbox)

    monkeypatch.setattr(runtime, "prepare_owned_read_only_workdir", prepare)
    result_box = []
    thread = threading.Thread(
        target=lambda: result_box.append(
            tool.invoke(
                {
                    "cmd": "fake:buffered",
                    "reason": "verify first read-only launch",
                    COMMAND_SESSION_ID_ARG: "session-read-only",
                    COMMAND_RUN_ID_ARG: "run-read-only",
                    COMMAND_TOOL_CALL_ID_ARG: "call-read-only",
                    COMMAND_SURFACE_ARG: "desktop_chat",
                    COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
                }
            )
        )
    )
    thread.start()
    request = _wait_for_request(broker)
    assert broker.decide(
        request.request_id,
        CommandApprovalDecision(allow=True),
        session_id="session-read-only",
        run_id="run-read-only",
        expected_kind="command",
    )
    thread.join(timeout=3)

    assert not thread.is_alive()
    assert prepared == [Path(request.details.workdir)]
    assert json.loads(result_box[0].text)["status"] == "exited"


@pytest.mark.parametrize(
    "first_outcome,with_native",
    [("denied", False), ("failed", False), ("cancelled", False), ("exited", True)],
)
def test_skill_snapshot_read_access_precedes_launch(
    runtime: CommandRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_outcome: str,
    with_native: bool,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import Mock

    from agent.execution_environment import ManagedEnvironmentError
    from agent.tool_runtime.control import (
        TOOL_INVOCATION_CONTROL_ARG,
        ToolInvocationCancelled,
        ToolInvocationControl,
    )

    package = tmp_path / "source"
    (package / "scripts").mkdir(parents=True)
    (package / "scripts" / "run.py").write_text("pass", encoding="utf-8")
    activation = _activation(package)
    external = tmp_path / "external"
    external.mkdir()
    broker = ApprovalBroker()
    tool = ExecCommandTool(runtime, broker, session_workspaces_root=tmp_path / "workspaces")
    native = Mock(root=tmp_path / "native")
    native.root.mkdir()
    native.resolve.return_value = None
    native.apply_environment.side_effect = lambda env: env
    monkeypatch.setattr(tool, "_native_tools", native if with_native else None)
    calls = Mock()
    calls.start.side_effect = runtime.start_process
    monkeypatch.setattr(runtime, "start_process", calls.start)
    monkeypatch.setattr(runtime, "prepare_environment_read_access", calls.prepare)

    def exercise(index: int, outcome: str) -> None:
        context = ToolRunContext.create("")
        control = ToolInvocationControl()
        calls.reset_mock()

        def prepare(
            _process: str, roots: list[Path], *, check_cancelled: Callable[[], None]
        ) -> None:
            if outcome == "failed":
                raise ManagedEnvironmentError("managed_environment_read_access_failed", "failed")
            if outcome == "cancelled":
                control.cancel("test_cancel")
            check_cancelled()

        calls.prepare.side_effect = prepare
        args = {
            "argv": [COMMAND_PYTHON, "scripts/run.py", "fake:buffered"],
            "skill": {"entry": "scripts/run.py", "workdir": "scripts"},
            "access": {"additional_roots": [{"path": str(external), "access": "read_only"}]},
            COMMAND_SESSION_ID_ARG: "skill-session",
            COMMAND_RUN_ID_ARG: f"skill-run-{index}",
            COMMAND_TOOL_CALL_ID_ARG: f"skill-call-{index}",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: context,
            COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(activation),
            TOOL_INVOCATION_CONTROL_ARG: control,
        }
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                result = executor.submit(tool.invoke, args)
                request = _wait_for_request(broker)
                try:
                    assert not calls.mock_calls
                    (snapshot,) = runtime.execution_root.glob("run-*/skills/skill-*")
                    public = request.details.to_dict()
                    assert public["workdir"] == "scripts" and "skill_snapshot_root" not in public
                    assert snapshot.name not in json.dumps(public)
                finally:
                    assert broker.decide(
                        request.request_id, CommandApprovalDecision(allow=outcome != "denied")
                    )
                if outcome == "cancelled":
                    with pytest.raises(ToolInvocationCancelled):
                        result.result(timeout=5)
                else:
                    payload = json.loads(result.result(timeout=5).text)
                    if outcome == "failed":
                        assert payload["error"] == "managed_environment_read_access_failed"
                        assert payload["executed"] is False
                    else:
                        assert payload["status"] == outcome
            expected = [] if outcome == "denied" else ["prepare"]
            if outcome == "exited":
                expected.append("start")
            assert [call[0] for call in calls.mock_calls] == expected
            if outcome != "denied":
                assert calls.prepare.call_args.args[1] == (
                    [native.root, snapshot] if with_native else [snapshot]
                )
            if outcome == "exited":
                launch = calls.start.call_args.kwargs
                assert launch["workdir"] == snapshot / "scripts"
                entries = launch["sandbox"]["permissions"]["file_system"]["entries"]
                for path in (snapshot, snapshot / "scripts", external):
                    assert [
                        e["access"] for e in entries if e["path"]["path"] == path_to_file_uri(path)
                    ] == ["read"]
        finally:
            context.close_commands()

    exercise(0, first_outcome)
    if first_outcome in {"failed", "cancelled"}:
        # A fresh approved call must still work after preparation failed or was cancelled.
        exercise(1, "exited")


@pytest.mark.parametrize("allow,acl_fails", [(False, False), (True, True), (True, False)])
def test_environment_read_access_is_prepared_after_approval_before_launch(
    runtime: CommandRuntime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allow: bool,
    acl_fails: bool,
) -> None:
    from unittest.mock import Mock

    from agent.execution_environment import ManagedEnvironmentError, windows_read_access

    broker = ApprovalBroker()
    tool = ExecCommandTool(runtime, broker, session_workspaces_root=tmp_path / "workspaces")
    native = Mock(root=tmp_path / "native")
    native.root.mkdir()
    native.resolve.return_value = None
    native.apply_environment.side_effect = lambda env: env
    monkeypatch.setattr(tool, "_native_tools", native)
    events: list[str] = []

    def prepare(roots: list[Path], **kwargs: object) -> None:
        check = kwargs["check_cancelled"]
        assert callable(check)
        check()
        assert roots == [native.root]
        events.append("acl")
        if acl_fails:
            raise ManagedEnvironmentError("managed_environment_read_access_failed", "failed")

    original_start = runtime.start_process

    def start(**kwargs: object) -> CommandProcessSnapshot:
        events.append("launch")
        return original_start(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(windows_read_access, "prepare_read_access", prepare)
    monkeypatch.setattr(runtime, "start_process", start)
    context = ToolRunContext.create("")
    results = []
    thread = threading.Thread(
        target=lambda: results.append(
            tool.invoke(
                {
                    "cmd": "fake:buffered",
                    "reason": "verify environment startup ordering",
                    COMMAND_SESSION_ID_ARG: "acl-session",
                    COMMAND_RUN_ID_ARG: "acl-run",
                    COMMAND_TOOL_CALL_ID_ARG: "acl-call",
                    COMMAND_SURFACE_ARG: "desktop_chat",
                    COMMAND_RUN_CONTEXT_ARG: context,
                }
            )
        )
    )
    thread.start()
    try:
        request = _wait_for_request(broker)
        assert events == []
        broker.decide(
            request.request_id,
            CommandApprovalDecision(allow=allow),
            session_id="acl-session",
            run_id="acl-run",
            expected_kind="command",
        )
        thread.join(timeout=5)
        assert not thread.is_alive()
        expected = []
        if allow:
            expected = ["launch"]
            if os.name == "nt":
                expected = ["acl"] if acl_fails else ["acl", "launch"]
        assert events == expected
        if allow and acl_fails and os.name == "nt":
            assert json.loads(results[0].text)["executed"] is False
    finally:
        context.close_commands()


def test_history_file_size_does_not_change_command_preparation(
    runtime: CommandRuntime, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "session-workspaces"
    tool = ExecCommandTool(runtime, ApprovalBroker(), session_workspaces_root=root)
    workdir = tool._session_workdir("session-a")
    existing = workdir / "existing.bin"
    existing.write_bytes(b"1234")
    original = Path.lstat

    def observe(path: Path) -> os.stat_result:
        assert path != existing, "preparation must not inspect a previous command's output"
        return original(path)

    monkeypatch.setattr(Path, "lstat", observe)
    context = ToolRunContext.create("")
    try:
        _, directory, *_ = tool._parse(
            {
                "cmd": "echo more > next.txt",
                "access": {"filesystem": "read_write"},
                "reason": "write another file",
            },
            context,
            session_id="session-a",
            run_id="run-a",
        )
        assert directory == workdir
    finally:
        context.close_commands()


def test_skill_binding_rejects_top_level_workdir(runtime: CommandRuntime, tmp_path: Path) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    (package / "run.py").write_text("print('ok')", encoding="utf-8")
    activation = _activation(package)
    result = ExecCommandTool(runtime, ApprovalBroker()).invoke(
        {
            "cmd": "python run.py",
            "workdir": str(package),
            "skill": {"skill_id": activation.record.id, "entry": "run.py"},
            "reason": "run activated helper",
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-a",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
            COMMAND_SKILL_SNAPSHOT_ARG: _turn_snapshot(activation),
        }
    )
    assert result.is_error
    assert "不能同时提供顶层 workdir" in json.loads(result.text)["message"]


def test_approved_workdir_replacement_is_rejected_before_start(
    runtime: CommandRuntime, tmp_path: Path
) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    broker = ApprovalBroker()
    tool = ExecCommandTool(runtime, broker)
    context = ToolRunContext.create("")
    result_box = []
    args = {
        "cmd": "fake:buffered",
        "workdir": str(workdir),
        "reason": "test path identity",
        COMMAND_SESSION_ID_ARG: "session-a",
        COMMAND_RUN_ID_ARG: "run-a",
        COMMAND_TOOL_CALL_ID_ARG: "call-a",
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_RUN_CONTEXT_ARG: context,
    }
    thread = threading.Thread(target=lambda: result_box.append(tool.invoke(args)))
    thread.start()
    request = _wait_for_request(broker)
    workdir.rmdir()
    workdir.mkdir()
    from agent.command_runtime import CommandApprovalDecision

    broker.decide(request.request_id, CommandApprovalDecision(allow=True))
    thread.join(timeout=3)
    assert json.loads(result_box[0].text)["error"] == "path_changed_before_start"
    context.close_commands()


def test_linked_workdir_is_rejected(runtime: CommandRuntime, tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    linked = tmp_path / "linked"
    try:
        os.symlink(target, linked, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")
    tool = ExecCommandTool(runtime, ApprovalBroker())
    result = tool.invoke(
        {
            "cmd": "fake:buffered",
            "workdir": str(linked),
            "reason": "test link rejection",
            COMMAND_SESSION_ID_ARG: "session-a",
            COMMAND_RUN_ID_ARG: "run-a",
            COMMAND_TOOL_CALL_ID_ARG: "call-a",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_RUN_CONTEXT_ARG: ToolRunContext.create(""),
        }
    )
    assert json.loads(result.text)["error"] == "linked_path_not_allowed"


def _activation(
    package: Path,
    *,
    skill_id: str = "skill_test",
    name: str = "test",
    source: SkillSource = "personal",
) -> ActivatedSkill:
    entry = package / "SKILL.md"
    entry.write_text(f"---\nname: {name}\ndescription: test\n---\n", encoding="utf-8")
    record = SkillRecord(
        id=skill_id,
        source=source,
        name=name,
        description="test",
        entry_path=entry,
        canonical_entry_path=entry,
        package_root=package,
        version="a" * 64,
        frontmatter={},
    )
    return ActivatedSkill(
        record=record, contents=entry.read_text(encoding="utf-8"), version=record.version
    )


def _session_auto_broker(tmp_path: Path) -> ApprovalBroker:
    broker = ApprovalBroker(
        mode_store=SessionMetadataStore(tmp_path / "metadata.json"),
        risk_policy=CatastrophicActionPolicy(path_flavor="windows", home=Path("C:/Users/test")),
        session_exists=lambda session_id: session_id == "session-a",
    )
    broker.set_session_mode("session-a", mode="session_auto", expected_version=0)
    return broker


def _turn_snapshot(activation: ActivatedSkill) -> SkillTurnSnapshot:
    catalog = SkillCatalogSnapshot(
        generation=1,
        fingerprint="b" * 64,
        entries=(activation.record,),
    )
    return SkillTurnSnapshot(
        catalog=catalog,
        rendered_catalog=RenderedSkillCatalog(
            content="",
            fingerprint=catalog.fingerprint,
            budget_profile="test",
        ),
        activations=(activation,),
    )


def _wait_for_request(broker: ApprovalBroker) -> PendingCommandApproval:
    for _ in range(100):
        requests = broker.pending(kind="command")
        if requests:
            return cast(PendingCommandApproval, requests[0])
        threading.Event().wait(0.01)
    raise AssertionError("approval request was not published")
