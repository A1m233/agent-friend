"""``agent.sessions`` 子包专用异常。

跟 :class:`agent.errors.AgentError` 的设计一致：上层调用方（CLI / 未来 API）
``catch`` 这些项目级异常做对外提示，**不直接暴露 Python 内置异常**
（如 ``FileNotFoundError`` / ``OSError`` / ``json.JSONDecodeError``）。

详见 docs/requirements/002-engine-session-management/design.md §4.5。
"""

from __future__ import annotations

from ..errors import AgentError


class SessionError(AgentError):
    """所有 ``agent.sessions`` 模块异常的基类。"""


class SessionNotFoundError(SessionError):
    """目标 ``session_id`` 对应的会话不存在（文件被删 / id 错）。"""


class ArchiveSelectionChangedError(SessionError):
    """清空归档前，选中的会话已不再符合删除条件。"""


class SessionPersistError(SessionError):
    """持久化 IO 失败（磁盘满、权限不足、网络盘断连等）。

    本期策略：底层 :class:`OSError` 会被包成本类抛出，由 CLI 红字提示但不中断主循环
    （详见 design §4.9）。
    """


class SessionWriterConflictError(SessionPersistError):
    """另一个 Bridge 已持有目标 session 的可写运行时 lease。"""


class SessionIndexBusyError(SessionPersistError):
    """The current business index could not be read within its contention budget."""


class SessionPublicationBusyError(SessionIndexBusyError):
    """A local append is still publishing the business rows for a receipt lookup."""


class SessionHistoryChanged(ValueError):
    """A journal advanced before its pinned index snapshot could be consumed."""

    def __init__(self) -> None:
        super().__init__("history_changed")


class SessionCorruptError(SessionError):
    """会话文件结构损坏。

    典型场景：
    - 首行不是 ``session_meta`` 事件
    - 某行不是合法 JSON
    - 某行缺必有字段（``type`` / ``uuid`` / ``ts`` / ``payload``）
    """


class HistoryRecoveryError(SessionCorruptError):
    """The original evidence must be retained until the branch can be verified."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        detail = {
            "source_conflict": "同一来源标识对应的记录不一致，无法确认恢复目标",
            "session_replaced": "会话已被替换",
            "unverified_edit_prefix": "无法验证编辑前的历史",
            "unverified_model_prefix": "无法确认当前分支的模型历史",
            "unverified_context_change": "压缩或工具精简缺少对应提交",
            "unverified_legacy_checkpoint": "旧会话的摘要或覆盖范围无法核实",
            "unverified_response": "回复或工具执行记录不完整",
            "stale_history": "模型请求准备后，已采纳的历史又发生了变化",
            "expanded_delivery": "旧版主动消息使已压缩的历史重新展开，需要先核验并恢复原摘要",
        }.get(reason, "无法验证会话的模型历史")
        super().__init__(f"{detail}。已保留原始记录，请重新打开会话核对后再继续。")
