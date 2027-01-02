"""Short, content-free snapshots remain available even when a tool stops mid-batch."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from ..attachments import AttachmentRef
from ..tools.protocol import ToolResult

_HINTS = {
    "invalid_context": "缺少有效的本次执行上下文，停止操作。",
    "driver_unavailable": "电脑驱动不可用，无法操作此桌面。",
    "invalid_action": "动作或参数无效，请检查整批参数。",
    "invalid_point": "坐标必须在本次截图的宽高范围内。",
    "stale_window": "window_ref 已失效，请重新列出窗口。",
    "target_changed": "目标已变化，请重新列出并确认窗口。",
    "stale_observation": "observation_id 已失效，请重新观察目标窗口。",
    "stale_element": "element_id 无法唯一对应当前控件，请重新观察。",
    "stale_pixels": "目标附近画面或尺寸变化，请重新观察再定位。",
    "screenshot_required": "坐标操作需要先对目标窗口请求截图。",
    "screenshot_unavailable": "窗口截图不可用，可尝试只读控件。",
    "images_unsupported": "当前请求无法接收图片，请只读控件。纯视觉目标无法定位。",
    "window_blocked": "窗口不可用或弹窗变化，请列出窗口并核对。",
    "foreground_busy": "其他任务正在使用前台，请等其释放后重新观察。",
    "target_occluded": "目标位置被其他窗口遮挡，本次动作未执行。请重新观察目标窗口，确认遮挡解除后再操作。",
    "foreground_unavailable": "未能确认目标窗口处于前台。停止前台操作，重新观察后再决定是否继续。",
    "background_unavailable": "后台无法执行该操作。先核实当前结果，确需前台时提前告知用户。",
    "approval_denied": "用户或当前策略未允许该操作，停止相关操作。",
    "approval_changed": "授权已失效，停止相关操作。",
    "run_cancelled": "本次任务已停止。",
    "partial_input": "当前动作可能只执行了一部分，请核实目标窗口。",
    "suspected_noop": "当前动作未能确认生效，请核实目标窗口。",
    "tool_timeout": "调用超时，未取得完整结果。",
    "busy": "上次操作仍在处理，结束后请重新观察。",
}


def result(
    body: dict[str, Any], *, images: tuple[AttachmentRef, ...] = (), error: str = ""
) -> ToolResult:
    return ToolResult(
        text=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
        is_error=bool(error),
        images=images,
        meta={
            "error_kind": error,
            "executed": "unknown" if body["status"] == "interrupted" else False,
        }
        if error
        else {},
    )


@dataclass
class BatchProgress:
    total: int
    _effects: list[str] = field(default_factory=list)
    _pending: bool = False
    _lock: Lock = field(default_factory=Lock)

    def sending(self) -> None:
        with self._lock:
            self._pending = True

    def received(self, effect: str) -> None:
        with self._lock:
            self._pending = False
            self._effects.append(effect)

    def refused(self) -> None:
        with self._lock:
            self._pending = False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            sent = len(self._effects)
            return {
                "sent_count": sent,
                "effects": self._effects.copy(),
                "unknown_index": sent + 1 if self._pending else None,
                "unattempted_count": self.total - sent - int(self._pending),
            }

    def failure(self, code: str) -> ToolResult:
        body = self.snapshot()
        started = bool(body["sent_count"] or body["unknown_index"])
        fallback = (
            "未取得授权，停止相关操作。"
            if code.startswith("approval_")
            else "电脑工具未取得可靠结果，请重新观察目标。"
        )
        message = _HINTS.get(code, fallback)
        if started:
            message += "已派发部分可能生效。先核实结果，不要重放整批。"
        return result(
            {
                "status": "interrupted" if started else "failed",
                "code": code,
                "message": message,
                **body,
            },
            error=code,
        )
