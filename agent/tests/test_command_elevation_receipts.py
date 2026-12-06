from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent.command_runtime.elevation import (
    elevated_command,
    elevation_outcome,
    sanitize_elevation_result,
)
from agent.command_runtime.lifecycle import helpers
from agent.command_runtime.lifecycle.process import ProcessCreationEvidence
from agent.command_runtime.runtime import windows_sandbox_setup_command
from agent.tool_runtime.control import ToolInvocationCancelled


def encoded(text: str) -> str:
    return base64.b64encode(text.encode("utf-16-le")).decode("ascii")


def parent_script(command: list[str]) -> str:
    return base64.b64decode(command[-1]).decode("utf-16-le")


def test_full_commands_fit_createprocess_even_with_long_installed_paths() -> None:
    root = Path("C:/Users/test/" + "/".join(["nested folder"] * 36))
    cmd = windows_sandbox_setup_command(
        root / "codex.exe",
        root / "codex-home",
        {"SystemRoot": "C:/Windows", "USERNAME": "test", "USERDOMAIN": "DOMAIN"},
        diagnostic_path=root / "setup diagnostic.log",
        proxy_port=15236,
    )
    parent = parent_script(cmd)
    supervisor = parent.split("$worker={", 1)[1].split("}.ToString();$info=", 1)[0]
    work = supervisor.split("$afWork={", 1)[1].split("}.ToString();$encodedWork=", 1)[0]
    assert "sandbox setup --elevated" in work
    for script in (parent, supervisor, work):
        full = subprocess.list2cmdline([*cmd[:-1], encoded(script)])
        assert len(full.encode("utf-16-le")) // 2 + 1 <= 32767


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5.1 and kernel event ACL")
@pytest.mark.parametrize(
    ("case", "exit_code", "outcome"),
    [
        ("wait", 19, "wait_completed"),
        ("cancel", 1, "not_created"),
        ("no_receipt", 1, "unknown"),
        ("wait_cancel", 1, "unknown"),
        ("preexisting_receipt", 1, "unknown"),
    ],
)
def test_real_unelevated_control_channel(
    tmp_path: Path, case: str, exit_code: int, outcome: str
) -> None:
    # Run the actual wrapper and tree wait WITHOUT ShellExecute or elevation.
    # Let this ordinary test account act as the authorized writer in this case.
    command = elevated_command("exit 19", os.environ["SYSTEMROOT"])
    parent = (
        parent_script(command)
        .replace(
            "$info.UseShellExecute=$true;$info.Verb='runas';",
            "$info.UseShellExecute=$false;$info.CreateNoWindow=$true;",
        )
        .replace(
            "'S-1-5-18')){",
            "'S-1-5-18',[Security.Principal.WindowsIdentity]::GetCurrent().User.Value)){",
        )
    )
    assert "runas" not in parent.lower()
    if case == "cancel":
        parent = parent.replace(
            "$p=[Diagnostics.Process]::Start($info)",
            "throw [ComponentModel.Win32Exception]::new(1223)",
        )
    if case == "no_receipt":
        parent = parent.replace("[void]$receipt.Set();", "")
    if case == "wait_cancel":
        parent = parent.replace(
            "$p.WaitForExit();",
            "$p.WaitForExit();throw [ComponentModel.Win32Exception]::new(1223);",
        )
    if case == "preexisting_receipt":
        name = parent.split("'Local\\AgentFriendElevation_", 1)[1].split("'", 1)[0]
        parent = parent.replace(
            "$new=$false;",
            f"$foreign=[Threading.EventWaitHandle]::new($true,'ManualReset','Local\\AgentFriendElevation_{name}');"
            "$new=$false;",
        )
    actual = subprocess.run(
        [*command[:-1], encoded(parent)], cwd=tmp_path, capture_output=True, timeout=30, check=False
    )
    assert actual.returncode == exit_code
    completed = subprocess.CompletedProcess(
        command, actual.returncode, actual.stdout, actual.stderr
    )
    assert elevation_outcome(completed) == outcome
    different_operation = elevated_command("exit 19", os.environ["SYSTEMROOT"])
    assert (
        elevation_outcome(
            subprocess.CompletedProcess(
                different_operation, actual.returncode, actual.stdout, actual.stderr
            )
        )
        == "unknown"
    )
    assert (
        elevation_outcome(subprocess.CompletedProcess(command, exit_code, b"", actual.stdout))
        == "unknown"
    )


def test_localized_or_embedded_marker_is_not_release_authority() -> None:
    command = elevated_command("exit 0", "C:/Windows")
    for text in (
        "操作已被用户取消。",
        "The operation was canceled by the user.",
        "AF_ELEVATED_WAIT_COMPLETED",
    ):
        data = text.encode()
        assert elevation_outcome(subprocess.CompletedProcess(command, 1, data, data)) == "unknown"


@pytest.mark.skipif(os.name != "nt", reason="Windows kernel event security descriptor")
def test_private_wait_receipt_has_no_unprivileged_writer(tmp_path: Path) -> None:
    command = elevated_command("exit 0", os.environ["SYSTEMROOT"])
    parent = parent_script(command)
    token = parent.split("'Local\\AgentFriendElevation_", 1)[1].split("'", 1)[0]
    # Run only the creator's code and inspect the resulting kernel object.
    # Do not dispatch even a substitute launcher for this access check.
    probe = parent.split("$worker={", 1)[0] + (
        "$sd=$receipt.GetAccessControl();if(!$sd.AreAccessRulesProtected){exit 70};"
        "$write=@($sd.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])|"
        "Where-Object {($_.EventWaitHandleRights -band [Security.AccessControl.EventWaitHandleRights]::Modify) "
        "-and $_.AccessControlType -eq 'Allow'}|ForEach-Object {$_.IdentityReference.Value}|Sort-Object);"
        "if(($write -join ',') -ne 'S-1-5-18,S-1-5-32-544'){exit 71};"
        "$identity=[Security.Principal.WindowsIdentity]::GetCurrent();"
        "$admin=[Security.Principal.WindowsPrincipal]::new($identity).IsInRole("
        "[Security.Principal.WindowsBuiltInRole]::Administrator);"
        "if(!$admin -and $identity.User.Value -ne 'S-1-5-18'){"
        "try{[Threading.EventWaitHandle]::OpenExisting("
        f"'Local\\AgentFriendElevation_{token}',[Security.AccessControl.EventWaitHandleRights]::Modify"
        ").Dispose();exit 72}catch [UnauthorizedAccessException]{}};"
        "exit 0}finally{$receipt.Dispose()}"
    )
    assert "runas" not in probe.lower()
    result = subprocess.run(
        [*command[:-1], encoded(probe)], cwd=tmp_path, capture_output=True, timeout=10, check=False
    )
    assert result.returncode == 0


def test_public_elevation_error_does_not_include_private_control_data() -> None:
    command = elevated_command("exit 1", "C:/Windows")
    token = parent_script(command).split("Local\\AgentFriendElevation_", 1)[1].split("'", 1)[0]
    for encoding in ("ascii", "utf-16-le"):
        stderr = f"wait failed for {token}".encode(encoding)
        completed = subprocess.CompletedProcess(
            command, 1, f"AF_ELEVATION_V1 {token}".encode(), stderr
        )
        public = sanitize_elevation_result(completed)
        assert public.returncode == 1
        assert public.args == [command[0]]
        assert public.stdout == b""
        assert public.stderr == "wait failed for <redacted>".encode(encoding)
    other = subprocess.CompletedProcess(["other"], 1, b"output", b"error")
    assert sanitize_elevation_result(other) is other


@pytest.mark.skipif(os.name != "nt", reason="Windows process creation")
def test_creation_failure_preserves_os_error_and_cancel_before_creation(tmp_path: Path) -> None:
    record = Mock()
    missing = [str(tmp_path / "absent.exe")]
    with pytest.raises(FileNotFoundError):
        helpers.run_windows_helper(missing, timeout=2, on_not_created=record)
    record.assert_called_once_with()
    record.reset_mock()
    with pytest.raises(ToolInvocationCancelled):
        helpers.run_windows_helper(
            missing,
            timeout=2,
            on_not_created=record,
            check_cancelled=Mock(side_effect=ToolInvocationCancelled("before dispatch")),
        )
    record.assert_called_once_with()


def test_pipe_failure_after_create_is_not_proof_of_no_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_after_create(*args: object, env: object, creation: ProcessCreationEvidence) -> None:
        creation.not_created = False
        raise OSError("pipe setup failed after native launch")

    monkeypatch.setattr(helpers, "OwnedWindowsProcess", fail_after_create)
    record = Mock()
    with pytest.raises(OSError, match="after native launch"):
        helpers.run_windows_helper(["test-launcher"], timeout=2, on_not_created=record)
    record.assert_not_called()
