"""用户数据目录解析 —— 集中决定「产品代用户保管」的数据落在哪里。

适用范围：sessions、用户自定义 personas、记忆数据、CLI 历史等——凡是用户视角
属于其本人、需要跨重启留存的数据。**不含**配置 / API key（那走 ``.env`` /
pydantic-settings，见决策 0002 §3.17/§3.18）。

默认路径走系统标准用户数据目录（决策 0002 §3.19）：

- Mac：``~/Library/Application Support/agent-friend/``
- Win：``%APPDATA%/agent-friend/``
- Linux：``~/.local/share/agent-friend/``（``$XDG_DATA_HOME`` 优先）

覆盖方式（便于本地多实例隔离 / 测试用临时目录）：

- 环境变量 ``AGENT_FRIEND_DATA_DIR``：覆盖整个用户数据根目录
- 调用方（CLI / bridge）也可绕过本模块，直接把更细的路径注入到
  :class:`~agent.JsonlSessionStore` / :class:`~agent.PersonaCatalog` /
  ``build_memory`` —— 这些 store 本就接受 path 参数注入

所有函数在**调用时**解析路径（而非 import 时），因此测试设置 env 后即时生效。
父目录的创建由各 store 落盘时负责，本模块只做路径计算、不碰文件系统。
"""

from __future__ import annotations

import os
from pathlib import Path

import platformdirs

APP_NAME = "agent-friend"
"""平台目录解析用的应用名（决定系统数据目录最后一段）。"""

DATA_DIR_ENV = "AGENT_FRIEND_DATA_DIR"
"""覆盖整个用户数据根目录的环境变量名。"""

LOG_DIR_ENV = "AGENT_FRIEND_LOG_DIR"
"""覆盖日志根目录的环境变量名。"""


def user_data_dir() -> Path:
    """返回用户数据根目录。

    优先级：``AGENT_FRIEND_DATA_DIR`` 环境变量 > 系统标准用户数据目录。
    ``roaming=True`` 让 Windows 落在 ``%APPDATA%``（与 0002 §3.19 一致）；
    该参数在 Mac/Linux 上无副作用。
    """
    override = os.environ.get(DATA_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return Path(platformdirs.user_data_dir(APP_NAME, appauthor=False, roaming=True))


def sessions_dir() -> Path:
    """会话 JSONL 目录：``<user_data_dir>/sessions``。"""
    return user_data_dir() / "sessions"


def product_release_cache_path() -> Path:
    """Public release evidence cache; installation history remains host-owned."""
    return user_data_dir() / "product-info" / "releases.json"


def responses_transport_cache_path() -> Path:
    """Connection health across restarts, separate from credentials and sessions."""
    return user_data_dir() / "model-connections" / "responses-transport.json"


def command_workspaces_dir(data_root: Path | None = None) -> Path:
    """会话级命令目录根：``<user_data_dir>/command-workspaces``。"""
    return (data_root or user_data_dir()) / "command-workspaces"


def workspace_state_dir(data_root: Path | None = None) -> Path:
    """Private host records, outside the command workspaces they govern."""
    return (data_root or user_data_dir()) / "workspace-state"


def tool_execution_evidence_dir(data_root: Path | None = None) -> Path:
    """会话级工具执行证据根：``<user_data_dir>/tool-execution-evidence``。"""
    return (data_root or user_data_dir()) / "tool-execution-evidence"


def execution_environments_dir() -> Path:
    """受管执行环境根：``<user_data_dir>/execution-environments``。"""
    return user_data_dir() / "execution-environments"


def memory_db_path() -> Path:
    """记忆 SQLite 文件：``<user_data_dir>/memory/memory.db``。"""
    return user_data_dir() / "memory" / "memory.db"


def todos_db_path() -> Path:
    """Todo SQLite 文件：``<user_data_dir>/todos/todos.db``。"""
    return user_data_dir() / "todos" / "todos.db"


def notifications_db_path(data_root: Path | None = None) -> Path:
    """Durable notification facts and presentation receipts."""
    return (data_root or user_data_dir()) / "notifications" / "notifications.db"


def scheduled_tasks_db_path() -> Path:
    """Scheduled Task SQLite：``<user_data_dir>/scheduled-tasks/scheduled-tasks.db``。"""
    return user_data_dir() / "scheduled-tasks" / "scheduled-tasks.db"


def session_requests_db_path(data_root: Path | None = None) -> Path:
    """Durable session request receipts."""
    return (data_root or user_data_dir()) / "session-requests" / "session-requests.db"


def session_delivery_db_path(data_root: Path | None = None) -> Path:
    return (data_root or user_data_dir()) / "session-delivery" / "delivery.db"


def companionship_db_path(data_root: Path | None = None) -> Path:
    return (data_root or user_data_dir()) / "companionship" / "companionship.db"


def message_exposure_db_path(data_root: Path | None = None) -> Path:
    return (data_root or user_data_dir()) / "message_exposure" / "exposure.db"


def personas_dir() -> Path:
    """用户自定义 persona 目录：``<user_data_dir>/personas``。"""
    return user_data_dir() / "personas"


def attachments_dir() -> Path:
    """Canonical attachment assets: ``<user_data_dir>/attachments``."""
    return user_data_dir() / "attachments"


def skills_dir() -> Path:
    """agent-friend personal skills: ``<user_data_dir>/skills``."""
    return user_data_dir() / "skills"


def editable_persona_path() -> Path:
    """唯一可编辑人格正文：``<personas_dir>/default/persona.md``。"""
    return personas_dir() / "default" / "persona.md"


def persona_internal_dir() -> Path:
    """单一人格的内部状态目录；不向用户当作可编辑文件展示。"""
    return personas_dir() / ".internal" / "default"


def cli_history_path() -> Path:
    """CLI prompt 历史文件：``<user_data_dir>/.cli_history``。"""
    return user_data_dir() / ".cli_history"


def log_dir() -> Path:
    """日志根目录。

    优先级：``AGENT_FRIEND_LOG_DIR`` 环境变量 > 系统标准用户日志目录。
    macOS 返回 ``~/Library/Logs/agent-friend``；Windows / Linux 委托
    ``platformdirs.user_log_dir`` 按系统约定解析。
    """
    override = os.environ.get(LOG_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return Path(platformdirs.user_log_dir(APP_NAME, appauthor=False))


__all__ = [
    "APP_NAME",
    "DATA_DIR_ENV",
    "LOG_DIR_ENV",
    "attachments_dir",
    "cli_history_path",
    "command_workspaces_dir",
    "companionship_db_path",
    "editable_persona_path",
    "execution_environments_dir",
    "log_dir",
    "memory_db_path",
    "message_exposure_db_path",
    "notifications_db_path",
    "persona_internal_dir",
    "personas_dir",
    "responses_transport_cache_path",
    "scheduled_tasks_db_path",
    "session_delivery_db_path",
    "session_requests_db_path",
    "sessions_dir",
    "skills_dir",
    "todos_db_path",
    "tool_execution_evidence_dir",
    "user_data_dir",
    "workspace_state_dir",
]
