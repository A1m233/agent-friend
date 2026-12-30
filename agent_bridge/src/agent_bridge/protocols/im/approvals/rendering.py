"""Lossless approval details; unrepresentable or long requests use the desktop."""

from __future__ import annotations

import json
import unicodedata

# Application budget, deliberately conservative; not a claimed QQ platform limit.
MAX_APPROVAL_BYTES = 1800
RISK_TEXT = (
    "开启后，本会话（包括桌面端）后续普通请求将不再逐项询问。\n"
    "Agent 可以读取、创建、修改、覆盖、移动和删除本地文件，运行命令，"
    "使用所申请的网络能力，并执行显式申请的 host_user 非沙箱命令。\n"
    "也可以在沙箱外启动桌面应用、查看窗口、截图、操作键鼠并占用前台。任务结束时应用不会自动关闭。\n"
    "现有普通待审批请求也会自动允许；灾难性高危请求仍会拒绝。\n"
    "推荐继续使用“每次授权”。只有理解上述风险才确认。"
)


def mode_label(mode: str) -> str:
    if mode in {"auto_review", "full_access"}:
        return "帮我审批" if mode == "auto_review" else "完全授权"
    return "本会话无需授权（高风险）" if mode == "session_auto" else "每次授权（推荐）"


def markdown_literal(value: str) -> str:
    # QQ interprets backslash-escaped square brackets as LaTeX delimiters.
    # Numeric character references render literally while preserving buttons.
    special = frozenset("\\`*_{}[]()<>#+.!|~&-$")
    return "".join(f"&#{ord(char)};" if char in special else char for char in plain_literal(value))


def bounded(text: str) -> str:
    if len(text.encode("utf-8")) > MAX_APPROVAL_BYTES:
        raise ValueError("approval text exceeds presentation budget")
    return text


_LABELS = {
    "items": "文件范围",
    "actions": "破坏性操作",
    "item_id": "项目",
    "action_id": "操作标识",
    "path": "路径",
    "target": "目标",
    "root_kind": "对象类型",
    "permissions": "申请权限",
    "action": "操作",
    "recursive": "包含子目录",
    "cmd": "命令",
    "argv": "实际程序与参数",
    "execution": "执行方式",
    "workdir": "工作目录",
    "cwd_source": "目录来源",
    "mode": "运行方式",
    "timeout_seconds": "超时（秒）",
    "filesystem_access": "文件权限",
    "additional_roots": "额外授权目录",
    "host_derived_roots": "宿主附加目录",
    "access": "权限",
    "network_access": "网络权限",
    "interactive": "交互输入",
    "skill": "技能",
    "skill_id": "技能标识",
    "entry": "技能入口",
    "fingerprint": "内容指纹",
    "execution_environment": "执行环境",
    "batch_id": "修改批次",
    "audit_id": "检查清单",
    "digest": "批次摘要",
    "operations": "记忆修改",
    "targets": "原记录",
    "semantic_id": "记忆 ID",
    "revision": "记录版本",
    "statement": "正文",
    "replacement": "替代事实",
    "speaker_origin": "事实来源",
    "source_refs": "来源引用",
    "old_disposition": "旧记录处置",
    "reason": "理由",
    "persona_id": "人格",
    "importance": "重要度",
}
_ENUMS = {
    "root_kind": {"file": "文件", "directory": "目录"},
    "permissions": {
        "create": "新建",
        "edit": "修改",
        "read_text": "读取文本",
        "read_image": "读取图片",
        "search_metadata": "查找名称与路径",
    },
    "action": {
        "overwrite": "覆盖",
        "move": "移动",
        "delete": "删除",
        "retire": "结束有效期",
        "revoke": "撤销错误记录",
        "rewrite": "改写",
        "merge": "合并",
    },
    "old_disposition": {"retire": "结束有效期", "revoke": "撤销错误记录"},
    "speaker_origin": {"user": "用户", "agent": "助手"},
    "execution": {"sandboxed": "沙箱", "host_user": "宿主用户（非沙箱）"},
    "cwd_source": {
        "explicit": "本次指定",
        "session_managed": "会话目录",
        "skill_snapshot": "技能快照",
    },
    "mode": {"buffered": "等待完成", "streaming": "持续输出"},
    "filesystem_access": {
        "read_only": "只读",
        "read_write": "读写",
        "unrestricted": "不受沙箱限制",
    },
    "access": {"read_only": "只读", "read_write": "读写", "unrestricted": "不受沙箱限制"},
    "network_access": {"disabled": "关闭", "enabled": "开启", "unrestricted": "不受沙箱限制"},
}


def plain_literal(value: str) -> str:
    # Validate source values before the final Markdown transport encoding.
    if any(unicodedata.category(char) in {"Cf", "Cs"} for char in value):
        raise ValueError("unrepresentable approval text")
    if any(ord(char) < 32 and char not in "\n\t" for char in value):
        raise ValueError("control character in approval text")
    return value


def _fields(value: object, *, key: str = "", label: str = "") -> list[str]:
    if isinstance(value, dict):
        lines = [label + "："] if label else []
        for child_key, child in value.items():
            lines.extend(
                _fields(
                    child, key=str(child_key), label=_LABELS.get(str(child_key), str(child_key))
                )
            )
        return lines
    if isinstance(value, (list, tuple)):
        if not value:
            return [label + "：无"]
        lines = []
        for index, child in enumerate(value):
            child_label = (
                ("程序" if index == 0 else f"参数 {index}")
                if key == "argv"
                else f"{label} {index + 1}"
            )
            lines.extend(_fields(child, key=key, label=child_label))
        return lines
    if value is None:
        rendered = "无"
    elif isinstance(value, bool):
        rendered = "是" if value else "否"
    else:
        rendered = str(value)
        rendered = _ENUMS.get(key, {}).get(rendered, rendered)
        if rendered == "":
            rendered = "（空字符串）"
    return [f"{label}：{plain_literal(rendered)}"]


def _computer_details(details: object) -> str:
    if not isinstance(details, dict) or not isinstance(details.get("actions"), list):
        raise ValueError("missing computer approval details")
    operation = {
        "discover": "列出窗口",
        "observe": "查看窗口",
        "act": "操作窗口",
    }[details["operation"]]
    lines = [
        f"操作：{operation}",
        f"应用：{details['application'] or '当前桌面'}",
        f"窗口：{details['window_title'] or '无标题'}",
        "会占用前台" if details["foreground"] else "后台执行",
        "包含窗口截图" if details["screenshot"] else "无截图",
    ]
    for index, action in enumerate(details["actions"], 1):
        lines.append(f"动作 {index}：{json.dumps(action, ensure_ascii=False)}")
    return "\n".join(lines)


def _application_details(details: object) -> str:
    if not isinstance(details, dict) or set(details) != {
        "executable_path",
        "working_directory",
        "arguments",
        "lifecycle",
        "sandboxed",
    }:
        raise ValueError("incomplete application approval details")
    executable = details["executable_path"]
    workdir = details["working_directory"]
    arguments = details["arguments"]
    if (
        not all(
            isinstance(p, str) and p.strip() and "\n" not in p and "\t" not in p
            for p in (executable, workdir)
        )
        or not isinstance(arguments, list)
        or not all(isinstance(arg, str) for arg in arguments)
        or details["lifecycle"] != "user_desktop"
        or details["sandboxed"] is not False
    ):
        raise ValueError("unsupported application approval details")
    lines = [f"程序：{executable}", f"工作目录：{workdir}"]
    if not arguments:
        lines.append("参数：无")
    for index, argument in enumerate(arguments, 1):
        lines.append(f"参数 {index}：{json.dumps(plain_literal(argument), ensure_ascii=False)}")
    lines.append("使用宿主用户权限（非沙箱），由你的桌面管理，任务结束时不会自动关闭。")
    return "\n".join(lines)


def approval_text(snapshot: dict[str, object], title: str) -> str:
    kind = snapshot.get("kind")
    if kind == "filesystem":
        body = "\n".join(_fields({key: snapshot[key] for key in ("items", "actions")}))
    elif kind == "computer_use":
        body = _computer_details(snapshot["details"])
    elif kind == "desktop_application":
        body = _application_details(snapshot["details"])
    elif kind in {"command", "social_comment", "memory_maintenance"}:
        body = "\n".join(_fields(snapshot["details"]))
    else:
        raise ValueError("unsupported approval kind")
    risk = snapshot.get("risk")
    risk_text = ""
    if isinstance(risk, dict) and risk.get("level") == "catastrophic":
        risk_text = (
            f"\n高危请求：{risk.get('message') or '请仔细检查。'}免授权模式不会自动允许此项。"
        )
    fallback = {
        "failed": "自动审批出错，请你确认本次操作",
        "timed_out": "自动审批超时，请你确认本次操作",
        "denied": "自动审批未放行，请你确认本次操作",
    }.get(str(snapshot.get("review_fallback")))
    review = snapshot.get("review")
    if fallback and isinstance(review, dict) and isinstance(review.get("rationale"), str):
        fallback += "：" + plain_literal(review["rationale"])
    scope = (
        "选择本次任务允许同类操作，将允许该应用实例所有窗口内相同执行方式、截图范围和动作类型的后续请求。"
        if kind == "computer_use" and snapshot.get("can_allow_turn") is True
        else "仅允许本次完整范围。"
    )
    action = {
        "computer_use": "电脑操作",
        "desktop_application": "启动桌面应用",
        "memory_maintenance": "普通记忆修改",
        "social_comment": "B 站公开评论",
    }.get(str(kind), "本地操作")
    text = (
        f"{action}等待授权\n"
        + plain_literal(f"会话：{title}\n")
        + (fallback or mode_label(str(snapshot.get("approval_mode"))))
        + "\n"
        + plain_literal(f"理由：{snapshot.get('reason', '')}\n\n{body}")
        + risk_text
        + f"\n{scope}批准后仍需等待执行结果。请求约 5 分钟内有效。"
    )
    return bounded(markdown_literal(text))
