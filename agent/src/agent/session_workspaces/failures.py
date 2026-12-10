"""Shared causes and safe guidance for refused workspace operations."""

from __future__ import annotations

from .coordination import WorkspaceConflict
from .manager import WorkspaceUnavailable

WORKSPACE_ACTIONS = {
    "access_denied": "会话工作目录访问被拒绝。请用户检查目录访问权限，确认可访问后再试。",
    "changed": "检查期间会话工作目录仍在变化。请等待写入结束后再试。",
    "scan_limit": "会话工作目录扫描达到时间、条目数或深度限制，无法完整计量。请用户检查目录规模和层级后再试。",
    "io_error": "读取会话工作目录失败。请用户检查存储设备和目录可用性后再试。",
    "unsafe_path": "会话工作目录存在不安全路径。请停止操作，待用户核对并处理路径后再试。",
    "quota_exceeded": "会话工作目录超过文件数量、单文件大小或总容量限制。请用户检查并释放相应容量后再试。",
    "workspace_in_use": "会话工作目录正在使用。请等待相关任务结束后再试。",
    "workspace_busy": "会话工作目录暂时被锁定。请等待占用解除后再试。",
    "workspace_unbounded_host_in_use": "还有宿主进程的资源未确认释放。请用户核对进程状态，确认资源释放后再试。",
    "workspace_maintenance_pending": "会话工作区维护尚未结清。请用户到桌面端“设置 → 系统权限 → 会话工作区”核对状态后再试。",
    "workspace_maintenance_in_progress": "工作区正在维护。请等待维护完成后再试。",
    "workspace_cleanup_recorded": "会话工作区已有清理记录。请用户到桌面端“设置 → 系统权限 → 会话工作区”核对清理结果，暂勿重试。",
    "workspace_cleanup_unverified": "工作区清理结果未确认。请用户到桌面端“设置 → 系统权限 → 会话工作区”核对清理结果，暂勿重试。",
    "workspace_root_missing": "原会话工作目录缺失。请用户核对目录位置，暂勿重试。",
    "workspace_root_changed": "会话工作目录身份已变化。请用户核对原目录，暂勿重试。",
    "workspace_state_unavailable": "无法读取工作区管理状态。请用户检查应用数据目录并重启应用，仍失败时导出诊断包。",
}


def workspace_failure_reason(exc: WorkspaceUnavailable | WorkspaceConflict) -> str:
    if isinstance(exc, WorkspaceConflict):
        return exc.code
    if exc.usage.status == "exceeded":
        return "quota_exceeded"
    return exc.usage.failure.kind if exc.usage.failure is not None else "unknown"
