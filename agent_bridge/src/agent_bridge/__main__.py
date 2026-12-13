"""``python -m agent_bridge`` 入口：启动 uvicorn 跑 :func:`create_app`。

绑定地址 / 端口 / 日志级别等来自 :class:`BridgeSettings`。
"""

from __future__ import annotations

import argparse
import os
import sys
from contextlib import suppress

import uvicorn

from runtime_config import (
    CONFIG_MODE_ENV,
    config_mode_from_env,
    normalize_config_mode,
    settings_kwargs_for_mode,
)

from .app import create_app
from .settings import BridgeSettings


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run agent_bridge.")
    parser.add_argument(
        "--config-mode",
        choices=("desktop", "legacy-dotenv", "env-only"),
        help="runtime config mode; default comes from AGENT_FRIEND_CONFIG_MODE or desktop",
    )
    parser.add_argument(
        "--legacy-dotenv",
        action="store_true",
        help="shortcut for --config-mode legacy-dotenv",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(list(argv if argv is not None else sys.argv[1:]))
    if args.legacy_dotenv:
        os.environ[CONFIG_MODE_ENV] = "legacy-dotenv"
    elif args.config_mode:
        os.environ[CONFIG_MODE_ENV] = normalize_config_mode(args.config_mode)

    mode = config_mode_from_env()
    settings = BridgeSettings(**settings_kwargs_for_mode(mode))
    app = create_app(settings=settings)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            access_log=False,  # Content-free request observation retains errors and slow calls.
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level.lower(),
            reload=False,
        )
    )
    controller = getattr(app.state, "lifecycle_controller", None)
    if controller is not None:
        controller.set_shutdown_callback(lambda: setattr(server, "should_exit", True))
    # Windows dev Ctrl+C is broadcast to the Tauri-owned child services.
    # Uvicorn has already completed graceful shutdown when it re-raises here.
    with suppress(KeyboardInterrupt):
        server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
