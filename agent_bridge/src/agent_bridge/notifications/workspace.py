"""Local workspace notices never forward tool payloads or confer repair authority."""

from __future__ import annotations

import json

WORKSPACE_EVENT_PREFIX = "workspace:"
WORKSPACE_NOTICE = (
    "会话工作区有内容无法访问。请到桌面端的“设置 → 系统权限 → 会话工作区”查看并处理。"
)
WORKSPACE_RUN_NOTICE = (
    "本轮有操作因工作区访问受限未能执行。请到桌面端的“设置 → 系统权限 → 会话工作区”核对。"
)


def with_workspace_notice(text: str, denied: bool) -> str:
    if not denied:
        return text
    return text + "\n\n" + WORKSPACE_RUN_NOTICE if text else WORKSPACE_RUN_NOTICE


def is_workspace_denial(*, tool: object, failed: object, code: object, content: object) -> bool:
    """Match only structured, bound pre-launch failures from the affected operation."""
    if failed is not True or not isinstance(content, str):
        return False
    if tool == "session_files":
        if code != "session_workspace_access_denied_recoverable":
            return False
    elif tool in ("exec_command", "host_process_start"):
        if code != "session_workspace_usage_unavailable":
            return False
    else:
        return False
    try:
        payload = json.loads(content)
    except (ValueError, RecursionError):
        return False
    if not isinstance(payload, dict) or payload.get("error") != code:
        return False
    if tool == "session_files":
        return True
    workspace = payload.get("workspace")
    return (
        payload.get("process_status") == "not_started"
        and isinstance(workspace, dict)
        and workspace.get("reason") == "access_denied"
        and workspace.get("recovery_state") == "requires_confirmation"
    )
