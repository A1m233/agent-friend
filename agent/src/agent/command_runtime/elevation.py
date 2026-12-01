"""Receipts from the AF-owned Windows elevation launcher (never from child stderr)."""

from __future__ import annotations

import base64
import subprocess
from pathlib import Path
from typing import Literal
from uuid import uuid4


class _ElevationCommand(list[str]):
    def __init__(self, args: list[str], receipt_id: str) -> None:
        super().__init__(args)
        self.receipt_id = receipt_id


def elevated_command(script: str, system_root: str) -> list[str]:
    powershell = str(Path(system_root) / "System32/WindowsPowerShell/v1.0/powershell.exe")
    program = "'" + powershell.replace("'", "''") + "'"
    receipt_id = uuid4().hex
    event = f"'Local\\AgentFriendElevation_{receipt_id}'"
    # PowerShell 5.1 Start-Process translates launch errors to localized text.
    # The unelevated parent observes Process.Start's native exception directly.
    # Its elevated supervisor retains Start-Process -Wait's process-tree wait.
    # The supervisor signals only AFTER that wait; its own exit is insufficient.
    supervisor = (
        "$ErrorActionPreference='Stop';"
        # Keep each layer in source form until it is actually dispatched.
        # Re-encoding an already encoded command can exceed CreateProcessW's
        # limit even for an ordinary installation path.
        "$afWork={" + script + "}.ToString();"
        "$encodedWork=[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($afWork));"
        f"$receipt=[Threading.EventWaitHandle]::OpenExisting({event},"
        "[Security.AccessControl.EventWaitHandleRights]::Modify);"
        "try{"
        f"$p=Start-Process -FilePath {program} "
        "-ArgumentList @('-NoLogo','-NoProfile','-NonInteractive','-EncodedCommand',"
        "$encodedWork) -Wait -PassThru -WindowStyle Hidden;"
        "$code=$p.ExitCode;[void]$receipt.Set();exit $code"
        "}finally{$receipt.Dispose()}"
    )
    # Only elevated Administrators and SYSTEM may signal. OWNER RIGHTS also
    # suppresses the owner's implicit WRITE_DAC on this receipt. Never reuse
    # a named object, even if its name and security descriptor look right.
    parent = (
        "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';"
        "$acl=[Security.AccessControl.EventWaitHandleSecurity]::new();"
        "$acl.SetAccessRuleProtection($true,$false);"
        "$acl.AddAccessRule([Security.AccessControl.EventWaitHandleAccessRule]::new("
        "[Security.Principal.SecurityIdentifier]::new('S-1-3-4'),'Synchronize,ReadPermissions','Allow'));"
        "foreach($sid in @('S-1-5-32-544','S-1-5-18')){"
        "$acl.AddAccessRule([Security.AccessControl.EventWaitHandleAccessRule]::new("
        "[Security.Principal.SecurityIdentifier]::new($sid),'Modify,Synchronize','Allow'))};"
        "$new=$false;$p=$null;"
        f"$receipt=[Threading.EventWaitHandle]::new($false,'ManualReset',{event},[ref]$new,$acl);"
        "try{if(!$new){throw 'elevation receipt already exists'};"
        "$worker={" + supervisor + "}.ToString();"
        "$info=[Diagnostics.ProcessStartInfo]::new();"
        f"$info.FileName={program};$info.UseShellExecute=$true;$info.Verb='runas';"
        "$info.WindowStyle='Hidden';$info.Arguments='-NoLogo -NoProfile -NonInteractive -EncodedCommand '+"
        "[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($worker));"
        "try{$p=[Diagnostics.Process]::Start($info)}catch{"
        "$e=$_.Exception;while($null -ne $e -and $e -isnot [ComponentModel.Win32Exception])"
        "{$e=$e.InnerException};if($null -ne $e){"
        f"[Console]::Out.WriteLine('AF_ELEVATION_V1 {receipt_id} launch_error '+"
        "$e.NativeErrorCode.ToString([Globalization.CultureInfo]::InvariantCulture));exit 1};throw};"
        "if($null -eq $p){throw 'elevated process handle missing'};"
        "$p.WaitForExit();if(!$receipt.WaitOne(0)){throw 'elevated wait unconfirmed'};"
        f"[Console]::Out.WriteLine('AF_ELEVATION_V1 {receipt_id} wait_completed '+"
        "$p.ExitCode.ToString([Globalization.CultureInfo]::InvariantCulture));exit $p.ExitCode"
        "}finally{if($null -ne $p){$p.Dispose()};$receipt.Dispose()}"
    )
    return _ElevationCommand(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(parent.encode("utf-16-le")).decode("ascii"),
        ],
        receipt_id,
    )


def elevation_outcome(
    completed: subprocess.CompletedProcess[bytes],
) -> Literal["not_created", "wait_completed", "unknown"]:
    command = completed.args
    if not isinstance(command, _ElevationCommand):
        return "unknown"
    prefix = f"AF_ELEVATION_V1 {command.receipt_id} ".encode("ascii")
    if not isinstance(completed.stdout, bytes):
        return "unknown"
    # One complete parent record bound to this invocation, with no child text.
    line = completed.stdout.removesuffix(b"\r\n")
    if completed.returncode == 1 and line == prefix + b"launch_error 1223":
        return "not_created"
    code = completed.returncode & 0xFFFFFFFF
    signed = code if code < 0x80000000 else code - 0x100000000
    if line == prefix + f"wait_completed {signed}".encode("ascii"):
        return "wait_completed"
    return "unknown"


def sanitize_elevation_result(
    completed: subprocess.CompletedProcess[bytes],
) -> subprocess.CompletedProcess[bytes]:
    """Keep the public failure detail separate from the parent's private receipt."""
    command = completed.args
    if not isinstance(command, _ElevationCommand):
        return completed
    stderr = completed.stderr or b""
    for encoding in ("ascii", "utf-16-le", "utf-16-be"):
        stderr = stderr.replace(command.receipt_id.encode(encoding), "<redacted>".encode(encoding))
    # The encoded launch arguments contain the private event identity as well.
    return subprocess.CompletedProcess([command[0]], completed.returncode, b"", stderr)
