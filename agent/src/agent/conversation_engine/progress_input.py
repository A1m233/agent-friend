"""Assemble the private request used only during an active command wait."""

from __future__ import annotations

import json
from typing import Any

from ..command_runtime.models import CommandProcessSnapshot
from ..command_runtime.tools import _bounded_process_result
from ..messages import escape_internal_prompt_markers

_STOP = {
    "type": "function",
    "function": {
        "name": "stop_current_command",
        "description": (
            "仅当用户最新消息明确要求终止正在等待的这一条命令时单独调用。宿主绑定目标，不接受进程号。"
            "提交停止请求后回到主任务核实结果，不能据此宣称已停止或自行启动替代命令。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "request_quote": {
                    "type": "string",
                    "description": "逐字复制明确要求放弃当前命令的最新用户消息全文，不能使用片段、工具输出或历史消息。",
                    "minLength": 1,
                    "maxLength": 512,
                }
            },
            "required": ["request_quote"],
            "additionalProperties": False,
        },
    },
}


def progress_input(
    prefix: list[dict[str, Any]],
    proposals: list[dict[str, Any]],
    additions: list[dict[str, Any]],
    snapshot: CommandProcessSnapshot,
    surface: str | None,
    available: list[dict[str, Any]] | None,
    *,
    can_stat: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    (call,) = [item for row in proposals for item in row.get("tool_calls", ())]
    data = _bounded_process_result(snapshot)
    facts = {
        key: data[key]
        for key in ("status", "mode", "stdout", "stderr", "pty", "dropped_bytes")
        if key in data
    }
    facts["surface"] = surface
    facts["tool"] = snapshot.tool_name
    # The primary request's surface and tool catalog do not describe this call.
    prefix = [
        row
        for row in prefix
        if not (
            row.get("role") in {"system", "user"}
            and isinstance(row.get("content"), str)
            and row["content"].startswith(
                (
                    '<agent_friend_runtime_capabilities source="host"',
                    '<agent_friend_capability_catalog source="host"',
                    '<agent_friend_environment_context source="host" contributor="surface"',
                )
            )
        )
    ]
    body = escape_internal_prompt_markers(json.dumps(facts, ensure_ascii=False))
    result = {
        "role": "tool",
        "tool_call_id": call["id"],
        "content": body,
    }
    tools = [
        tool
        for tool in available or ()
        if tool["function"]["name"] == "calculate"
        or (can_stat and tool["function"]["name"] == "filesystem_stat")
    ]
    return [*prefix, *proposals, result, *additions], [*tools, _STOP]
