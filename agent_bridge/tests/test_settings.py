"""``BridgeSettings`` 数据路径解析单测。

覆盖：
- 默认数据路径跟随 ``AGENT_FRIEND_DATA_DIR``（经 :mod:`agent.paths` 解析）
- 单项 ``AGENT_BRIDGE_*`` 环境变量可覆盖对应路径
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import agent_bridge.__main__ as bridge_main
import pytest
from agent_bridge.settings import BridgeSettings


def test_data_paths_follow_user_data_dir_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_BRIDGE_SESSIONS_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_MEMORY_DB", raising=False)
    monkeypatch.delenv("AGENT_FRIEND_MEMORY_MODEL_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_MEMORY_MODEL_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_PERSONAS_DIR", raising=False)

    settings = BridgeSettings()

    assert settings.sessions_dir == tmp_path / "sessions"
    assert settings.memory_db == tmp_path / "memory" / "memory.db"
    assert settings.todos_db is None
    assert settings.memory_model_dir is None
    assert settings.personas_dir == tmp_path / "personas"


def test_bridge_specific_env_overrides_data_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "global"))
    monkeypatch.setenv("AGENT_BRIDGE_SESSIONS_DIR", str(tmp_path / "custom-sessions"))

    settings = BridgeSettings()

    assert settings.sessions_dir == tmp_path / "custom-sessions"
    # 未单独覆盖的项仍跟随全局数据目录
    assert settings.memory_db == tmp_path / "global" / "memory" / "memory.db"


def test_packaged_memory_model_dir_uses_explicit_global_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    model_dir = tmp_path / "runtime" / "assets" / "memory" / "bge-small-zh-v1.5"
    monkeypatch.setenv("AGENT_FRIEND_MEMORY_MODEL_DIR", str(model_dir))

    settings = BridgeSettings()

    assert settings.memory_model_dir == model_dir


def test_bridge_settings_ignore_dotenv_by_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("AGENT_BRIDGE_PORT=19999\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BRIDGE_PORT", raising=False)

    settings = BridgeSettings()

    assert settings.port == 18800


def test_bridge_settings_legacy_dotenv_is_explicit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("AGENT_BRIDGE_PORT=19999\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_BRIDGE_PORT", raising=False)

    settings = BridgeSettings(_env_file=".env")  # type: ignore[call-arg]

    assert settings.port == 19999


def test_main_treats_keyboard_interrupt_as_clean_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = SimpleNamespace(state=SimpleNamespace(lifecycle_controller=None))
    seen: list[BridgeSettings] = []

    def create_app(*, settings: BridgeSettings) -> Any:
        seen.append(settings)
        return app

    monkeypatch.setattr(bridge_main, "create_app", create_app)

    def interrupt(_server: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("agent_bridge.__main__.uvicorn.Server.run", interrupt)

    assert bridge_main.main([]) == 0
    assert len(seen) == 1
