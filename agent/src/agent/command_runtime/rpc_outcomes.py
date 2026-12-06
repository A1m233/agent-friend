"""Interpret completed replies from the pinned Codex 0.147.0 exec-server."""

from __future__ import annotations

import re
from typing import Literal

from .exec_server import ExecServerResponse

RpcOutcome = Literal[
    "metadata_directory",
    "metadata_not_directory",
    "metadata_not_found",
    "setup_rejected",
    "start_acknowledged",
    "unknown",
]

# setup.rs emits these errors before the business process is started. The fs
# helper wraps them in its own waited exit status (fs_sandbox.rs). Never search
# arbitrary command output or an exception's formatted text for a code.
_FS_EXIT = "fs sandbox helper failed with status exit code: 1: "
_REJECTION = re.compile(
    r"(?:windows sandbox failed: |windows sandbox: )?"
    r"(?:orchestrator_helper_launch_canceled: (?:ShellExecuteExW failed to launch setup helper: )?1223"
    r"|orchestrator_helper_launch_failed: ShellExecuteExW failed to launch setup helper: [0-9]{1,10}"
    r"|orchestrator_helper_launch_failed: failed to launch setup helper \(non-elevated\): [^\r\n]+"
    r"|orchestrator_helper_incomplete: setup helper exited successfully before setup completed"
    r"|orchestrator_helper_exit_nonzero: setup helper exited with status (?:Some\(-?[0-9]+\)|None))"
)


def classify_reply(method: str, response: ExecServerResponse | None) -> RpcOutcome:
    if response is None or not response.from_peer or not response.valid:
        return "unknown"
    if method not in {"fs/getMetadata", "process/start"}:
        return "unknown"
    if response.error is None:
        result = response.result
        if isinstance(result, dict):
            if method == "fs/getMetadata" and type(result.get("isDirectory")) is bool:
                return "metadata_directory" if result["isDirectory"] else "metadata_not_directory"
            sandbox_type = result.get("sandboxType")
            if (
                method == "process/start"
                and isinstance(sandbox_type, str)
                and sandbox_type
                in {
                    "none",
                    "macosSeatbelt",
                    "linuxSeccomp",
                    "windowsRestrictedToken",
                }
            ):
                return "start_acknowledged"
        return "unknown"
    error = response.error
    if response.result is not None or not isinstance(error, dict):
        return "unknown"
    code, message = error.get("code"), error.get("message")
    if type(code) is not int or not isinstance(message, str) or not message:
        return "unknown"
    # In fs_helper.rs this is the terminal stat result. Transport/pipe/wait
    # failures use internal_error (-32603), not the file-operation code.
    if method == "fs/getMetadata" and code == -32004:
        return "metadata_not_found"
    if code != -32603:
        return "unknown"
    if method == "fs/getMetadata":
        if not message.startswith(_FS_EXIT):
            return "unknown"
        message = message[len(_FS_EXIT) :]
    return "setup_rejected" if _REJECTION.fullmatch(message) else "unknown"
