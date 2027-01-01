"""voice_bridge FastAPI app 工厂。

启动期一次性装配 :class:`VoiceBridgeRuntime`，把控制平面 + LLM 入站代理路由
挂到 app 上。

详见 docs/requirements/007-voice-call/design.md §4.2.3。
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import platformdirs
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from runtime_config.file_logging import RuntimeLogHandler

from runtime_config import (
    config_mode_from_env,
    credential_source_for_mode,
    settings_kwargs_for_mode,
)

from .assembly import VoiceBridgeRuntime, build_runtime
from .lifecycle import LIFECYCLE_TOKEN_ENV, VoiceLifecycleController, register_lifecycle_routes
from .routes import (
    register_control_routes,
    register_llm_proxy_routes,
    register_transcription_routes,
)
from .runtime_config import (
    apply_voice_credentials,
    missing_chat_credential_names,
    resolve_voice_credentials,
)
from .settings import VoiceBridgeSettings


def _make_lifespan(runtime: VoiceBridgeRuntime):  # type: ignore[no-untyped-def]
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            close = getattr(runtime.asr_provider, "close", None)
            if callable(close):
                await close()

    return lifespan


def _voice_log_path() -> Path:
    override = os.environ.get("AGENT_FRIEND_LOG_DIR")
    log_dir = (
        Path(override).expanduser()
        if override
        else Path(platformdirs.user_log_dir("agent-friend", appauthor=False))
    )
    return log_dir / "voice_bridge.log"


def _configure_logging(level: str, *, file_log: bool = False) -> None:
    root_logger = logging.getLogger()
    log_path = _voice_log_path() if file_log else None
    for old in list(root_logger.handlers):
        if not getattr(old, "_agent_friend_voice_bridge_file", False):
            continue
        if isinstance(old, RuntimeLogHandler) and old.baseFilename == str(log_path):
            old.setLevel(level.upper())
            root_logger.setLevel(level.upper())
            return
        root_logger.removeHandler(old)
        old.close()
    logging.basicConfig(
        level=level.upper(),
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
    )
    root_logger.setLevel(level.upper())

    if log_path is None:
        return

    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RuntimeLogHandler(log_path)
        handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s"))
        handler.setLevel(level.upper())
        handler._agent_friend_voice_bridge_file = True  # type: ignore[attr-defined]
        root_logger.addHandler(handler)
        if getattr(sys, "frozen", False):
            for console in list(root_logger.handlers):
                if type(console) is logging.StreamHandler:
                    root_logger.removeHandler(console)
                    console.close()
    except OSError:
        logging.getLogger(__name__).warning("voice_bridge file log unavailable")


def _add_local_smoke_cors(app: FastAPI) -> None:
    """允许本机 smoke HTML 从任意 localhost 端口调用 voice_bridge。"""
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:8000",
            "http://localhost:8000",
            "http://127.0.0.1:8765",
            "http://localhost:8765",
            # Tauri production windows load bundled assets from tauri.localhost,
            # while dev still goes through Vite localhost.
            "http://tauri.localhost",
            "https://tauri.localhost",
        ],
        allow_origin_regex=r"http://(127\.0\.0\.1|localhost):\d+",
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )


def create_app(
    settings: VoiceBridgeSettings | None = None,
    *,
    lifecycle_token: str | None = None,
    shutdown_callback: Callable[[], None] | None = None,
) -> FastAPI:
    """构造 FastAPI 实例。

    Args:
        settings: 可选；测试 / 注入场景下传入。生产用 ``None``，从环境变量加载。

    Returns:
        :class:`FastAPI` 实例，已挂控制平面 + LLM 代理路由。
    """
    load_from_env = settings is None
    mode: str
    missing_chat_credentials: Callable[[], tuple[str, ...]] | None
    if settings is None:
        mode = config_mode_from_env()
        base_settings = VoiceBridgeSettings(**settings_kwargs_for_mode(mode))
        source = credential_source_for_mode(mode)
        credentials = resolve_voice_credentials(source)

        def missing_chat_credentials() -> tuple[str, ...]:
            return missing_chat_credential_names(source)

        settings = apply_voice_credentials(base_settings, credentials)
    else:
        mode = "injected"
        missing_chat_credentials = None
    _configure_logging(settings.log_level, file_log=load_from_env)
    logging.getLogger(__name__).info(
        "voice_bridge logging configured log_path=%s pid=%s executable=%s base_executable=%s config_mode=%s public_url_configured=%s",
        _voice_log_path(),
        os.getpid(),
        sys.executable,
        getattr(sys, "_base_executable", ""),
        mode,
        bool(settings.public_url),
    )
    runtime = build_runtime(settings, missing_chat_credentials=missing_chat_credentials)

    app = FastAPI(
        title="voice-bridge",
        version="0.1.0",
        description="agent-friend · 语音通话控制平面 + LLM 入站代理",
        lifespan=_make_lifespan(runtime),
    )
    app.state.runtime = runtime

    _add_local_smoke_cors(app)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    register_control_routes(app, runtime)
    register_llm_proxy_routes(app, runtime)
    register_transcription_routes(app, runtime)
    token = lifecycle_token or os.environ.get(LIFECYCLE_TOKEN_ENV)
    if token:
        controller = VoiceLifecycleController(
            runtime,
            token=token,
            shutdown_callback=shutdown_callback,
        )
        app.state.lifecycle_controller = controller
        register_lifecycle_routes(app, controller)
    return app


def create_app_with_runtime(
    runtime: VoiceBridgeRuntime,
    *,
    lifecycle_token: str | None = None,
    shutdown_callback: Callable[[], None] | None = None,
) -> FastAPI:
    """测试 helper：直接传 runtime（绕过环境变量装配）。"""
    _configure_logging(runtime.settings.log_level)
    app = FastAPI(
        title="voice-bridge",
        version="0.1.0",
        lifespan=_make_lifespan(runtime),
    )
    app.state.runtime = runtime

    _add_local_smoke_cors(app)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    register_control_routes(app, runtime)
    register_llm_proxy_routes(app, runtime)
    register_transcription_routes(app, runtime)
    if lifecycle_token:
        controller = VoiceLifecycleController(
            runtime,
            token=lifecycle_token,
            shutdown_callback=shutdown_callback,
        )
        app.state.lifecycle_controller = controller
        register_lifecycle_routes(app, controller)
    return app
