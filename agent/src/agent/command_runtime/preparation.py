"""Safe errors for stages that complete before business process dispatch."""

from __future__ import annotations

import errno
from typing import Literal

from ..session_workspaces.coordination import WorkspaceConflict
from ..session_workspaces.failures import WORKSPACE_ACTIONS, workspace_failure_reason
from ..session_workspaces.manager import WorkspaceUnavailable
from .runtime import CommandRuntimeError

WorkspaceStage = Literal["workspace_preflight", "workspace_recheck", "workspace_registration"]
StorageStage = Literal["run_temp", "skill_snapshot", "skill_update_receipt", "screenshot_output"]

_SUBJECTS = {
    "run_temp": "命令临时目录",
    "skill_snapshot": "Skill 快照",
    "skill_update_receipt": "Skill 更新凭据",
    "screenshot_output": "截图输出目录",
}
_STORAGE_ACTIONS = {
    "access_denied": "访问被拒绝。请用户检查相关目录的访问权限，恢复后再试。",
    "disk_full": "磁盘空间不足。请用户释放磁盘空间后再试。",
    "io_error": "读写失败。请用户检查存储设备和目录可用性后再试。",
}


class PreparationError(CommandRuntimeError):
    """Confined to the pre-dispatch pipeline. Never infer this from a failed RPC."""

    def __init__(self, stage: str, code: str, message: str, **details: object) -> None:
        super().__init__(code, message)
        self.payload: dict[str, object] = {
            "status": "denied" if stage == "workspace_preflight" else "failed",
            "stage": stage,
            "error": code,
            "message": message,
            **details,
        }


def storage_error(stage: StorageStage, error: OSError) -> PreparationError:
    if error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112):
        reason = "disk_full"
    elif isinstance(error, PermissionError) or error.errno in (errno.EACCES, errno.EPERM):
        reason = "access_denied"
    else:
        reason = "io_error"
    return PreparationError(
        stage,
        "command_preparation_failed",
        f"本次命令未启动。准备{_SUBJECTS[stage]}时" + _STORAGE_ACTIONS[reason],
        reason=reason,
    )


def workspace_error(
    stage: WorkspaceStage,
    exc: WorkspaceUnavailable | WorkspaceConflict,
    *,
    bound_path: str | None = None,
) -> PreparationError:
    reason = workspace_failure_reason(exc)
    workspace = {"reason": reason}
    if bound_path is not None and reason == "access_denied":
        workspace.update(relative_path=bound_path, recovery_state="requires_confirmation")
        message = (
            "会话工作目录有不可读取的产物，本次命令未启动。请用户到桌面端“设置 → 系统权限 → 会话工作区”"
            "核对并恢复访问。恢复不会执行命令，待用户确认继续后再发起。"
        )
    else:
        message = "本次命令未启动。" + WORKSPACE_ACTIONS.get(
            reason, "无法确认工作区可安全写入。请用户核对工作区状态，暂勿重试。"
        )
    return PreparationError(stage, exc.code, message, workspace=workspace)
