"""FastAPI 应用装配。

:func:`create_app` 是 ``uvicorn --factory`` 模式的入口：

- 进程启动时调用一次，构造 :class:`BridgeRuntime` 与 :class:`FastAPI` 实例
- 把各协议层的路由（M6.1：OpenAI；M6.2 起：+ AG-UI + meta REST；
  M14.5 起：+ push channel + 可选 dev fire-source）挂到同一个 :class:`FastAPI` 实例
- 注册健康检查 ``GET /healthz``
- 014 起：FastAPI lifespan 在启动时调 :meth:`AgentRuntime.start`、关闭时调
  :meth:`AgentRuntime.stop`，确保 main loop 与 bridge 进程同生共死

详见 docs/requirements/006-agent-bridge/design.md §4.2 + §4.10、
docs/requirements/014-engine-main-loop-and-bridge-push/design.md §8.6。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import ExitStack, asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from threading import Event as ThreadEvent
from threading import Thread
from time import perf_counter

from agent.paths import log_dir, user_data_dir
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from runtime_config.file_logging import RuntimeLogHandler
from runtime_config.maintenance import bridge_access

from runtime_config import (
    config_mode_from_env,
    credential_source_for_mode,
    settings_kwargs_for_mode,
)

from .app_updates.routes import register_routes as register_app_update_routes
from .assembly import BridgeRuntime, build_migration_runtime, build_runtime
from .attachment_reconciliation import reconcile_attachments
from .companionship.routes import register_routes as register_companionship_routes
from .lifecycle import (
    LIFECYCLE_TOKEN_ENV,
    MIGRATION_ONLY_ENV,
    BridgeLifecycleController,
    register_lifecycle_routes,
)
from .migration import register_migration_routes
from .protocols.ag_ui import register_routes as register_ag_ui_routes
from .protocols.im import register_routes as register_im_routes
from .protocols.openai import register_routes as register_openai_routes
from .push import register_routes as register_push_routes
from .request_observation import RequestObservationMiddleware
from .routes.approvals import register_routes as register_approval_routes
from .routes.attachments import register_routes as register_attachment_routes
from .routes.filesystem import register_routes as register_filesystem_routes
from .routes.link_targets import register_routes as register_link_target_routes
from .routes.memory import register_routes as register_memory_routes
from .routes.meta import register_routes as register_meta_routes
from .routes.models import register_routes as register_model_routes
from .routes.notifications import register_routes as register_notification_routes
from .routes.persona import register_routes as register_persona_routes
from .routes.presence import register_routes as register_presence_routes
from .routes.runs import register_routes as register_run_routes
from .routes.scheduled_tasks import register_routes as register_scheduled_task_routes
from .routes.skills import register_routes as register_skill_routes
from .routes.social_auth import register_routes as register_social_auth_routes
from .routes.todos import register_routes as register_todo_routes
from .runtime_config import resolve_bridge_runtime_config
from .runtime_credentials import register_runtime_credential_routes
from .session_deletion import cleanup_steps as deletion_cleanup_steps
from .session_residency import maintain as maintain_session_residency
from .settings import BridgeSettings

TAURI_PRODUCTION_ORIGINS = [
    "http://tauri.localhost",
    "https://tauri.localhost",
]
JSON_COMPRESSION_MINIMUM_SIZE = 1024
JSON_COMPRESSION_LEVEL = 5


def _add_tauri_production_cors(app: FastAPI) -> None:
    """Allow desktop WebViews to call the loopback bridge directly.

    Tauri development uses a localhost Vite origin while packaged windows use
    ``tauri.localhost``. Pure browser development may still use Vite's proxy, but allowing the
    localhost origin lets Tauri dev exercise the same direct-loopback topology as production.
    """
    app.add_middleware(
        CORSMiddleware,
        allow_origins=TAURI_PRODUCTION_ORIGINS,
        allow_origin_regex=r"http://(127\.0\.0\.1|localhost):\d+",
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Accept", "Content-Type", "X-Attachment-Filename"],
    )


def create_app(*, settings: BridgeSettings | None = None) -> FastAPI:
    """``uvicorn --factory`` 入口；进程启动时被调用一次。

    工厂入口自行读取配置，CLI 透传已读取的监听和运行设置。
    配置 mode 通过 ``AGENT_FRIEND_CONFIG_MODE`` 设置。
    """
    # Store constructors can recover outstanding work, well before ASGI startup.
    # Acquire ownership here, then release only after the last worker and store.
    migration_only = os.environ.get(MIGRATION_ONLY_ENV) == "1"
    lease = ExitStack()
    try:
        owner = lease.enter_context(bridge_access(user_data_dir(), migration_only=migration_only))
        return _assemble_app(settings, migration_only, lease, owner)
    except BaseException:
        lease.close()
        raise


def _assemble_app(
    settings: BridgeSettings | None,
    migration_only: bool,
    lease: ExitStack,
    owner: Callable[[], bool] | None,
) -> FastAPI:
    mode = config_mode_from_env()
    if settings is None:
        settings = BridgeSettings(**settings_kwargs_for_mode(mode))
    _configure_logging(settings.log_level, console=not getattr(sys, "frozen", False))
    logging.getLogger(__name__).info(
        "agent_bridge logging configured log_dir=%s pid=%s executable=%s base_executable=%s config_mode=%s",
        log_dir(),
        os.getpid(),
        sys.executable,
        getattr(sys, "_base_executable", ""),
        mode,
    )
    started = perf_counter()
    credentials = credential_source_for_mode(mode)
    runtime_config = resolve_bridge_runtime_config(credentials)
    logging.getLogger(__name__).info(
        "bridge_startup phase=runtime_config elapsed_ms=%.1f", (perf_counter() - started) * 1000
    )
    lifecycle_token = os.environ.get(LIFECYCLE_TOKEN_ENV)
    if migration_only:
        if not lifecycle_token:
            raise ValueError("migration requires a lifecycle token")
        return create_app_with_runtime(
            build_migration_runtime(settings, runtime_config=runtime_config),
            lifecycle_token=lifecycle_token,
            migration_only=True,
            maintenance_owned=owner,
            data_lease=lease,
        )
    inspector_env = os.environ.get("AGENT_FRIEND_MEMORY_INSPECTOR_ENABLED")
    memory_inspector_enabled = (
        inspector_env.lower() == "true"
        if inspector_env is not None
        else os.environ.get("AGENT_BRIDGE_DEV_MODE", "false").lower() == "true"
    )
    # Only imports process-wide modules. The first model request synchronizes
    # through Python's import lock, even for callers that never enter lifespan.
    model_warmup = Thread(target=_warm_model_client, name="BridgeModelPreparation")
    model_warmup.start()
    try:
        started = perf_counter()
        runtime = build_runtime(settings, runtime_config=runtime_config)
        logging.getLogger(__name__).info(
            "bridge_startup phase=assembly elapsed_ms=%.1f", (perf_counter() - started) * 1000
        )
        return create_app_with_runtime(
            runtime,
            lifecycle_token=lifecycle_token,
            memory_inspector_enabled=memory_inspector_enabled,
            model_warmup=model_warmup,
            data_lease=lease,
        )
    except BaseException:
        model_warmup.join()
        raise


def create_app_with_runtime(
    runtime: BridgeRuntime,
    *,
    lifecycle_token: str | None = None,
    shutdown_callback: Callable[[], None] | None = None,
    memory_inspector_enabled: bool = True,
    model_warmup: Thread | None = None,
    migration_only: bool = False,
    maintenance_owned: Callable[[], bool] | None = None,
    data_lease: ExitStack | None = None,
) -> FastAPI:
    """测试 helper：直接传入已经装配好的 :class:`BridgeRuntime`，绕过环境变量加载。

    006 起新增。生产用 :func:`create_app`，测试 / 集成场景注入 runtime。
    """
    started = perf_counter()
    if migration_only and not lifecycle_token:
        raise ValueError("migration requires a lifecycle token")
    controller = (
        BridgeLifecycleController(
            runtime,
            token=lifecycle_token,
            shutdown_callback=shutdown_callback,
            migration_only=migration_only,
            maintenance_owned=maintenance_owned,
        )
        if lifecycle_token
        else None
    )
    app = FastAPI(
        title="agent-bridge",
        version="0.1.0",
        description=(
            "agent-friend 的 HTTP SSE 出口；M6.2 启用 OpenAI + AG-UI 双协议 + meta REST；"
            "M14.5 起加 push channel + 可选 dev fire-source。"
        ),
        lifespan=_make_lifespan(
            runtime, model_warmup=model_warmup, controller=controller, data_lease=data_lease
        ),
        openapi_url=None if migration_only else "/openapi.json",
    )
    if controller is not None:
        app.state.lifecycle_controller = controller
        register_lifecycle_routes(app, controller)
        register_migration_routes(app, runtime, controller)
        if migration_only:
            return app
        register_app_update_routes(app, controller)
    register_companionship_routes(app, runtime)
    _add_tauri_production_cors(app)
    app.add_middleware(
        GZipMiddleware,
        minimum_size=JSON_COMPRESSION_MINIMUM_SIZE,
        compresslevel=JSON_COMPRESSION_LEVEL,
    )
    app.add_middleware(RequestObservationMiddleware)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    register_openai_routes(app, runtime)
    register_ag_ui_routes(app, runtime)
    register_meta_routes(app, runtime)
    if memory_inspector_enabled:
        register_memory_routes(app, runtime)
    register_attachment_routes(app, runtime)
    register_link_target_routes(app, runtime)
    register_approval_routes(app, runtime)
    register_filesystem_routes(app, runtime)
    register_model_routes(app, runtime)
    register_persona_routes(app, runtime)
    register_run_routes(app, runtime)
    register_todo_routes(app, runtime, owner_token=lifecycle_token)
    register_scheduled_task_routes(app, runtime)
    register_presence_routes(app, runtime)
    register_notification_routes(app, runtime)
    register_social_auth_routes(app, runtime)
    register_skill_routes(app, runtime)
    register_push_routes(app, runtime)
    if runtime.im_onboard_registry is not None:
        register_im_routes(app, runtime, runtime.im_onboard_registry)

    if runtime.settings.dev_mode:
        from .dev.fire_source import register_routes as register_dev_fire_routes

        register_dev_fire_routes(app, runtime)

    if controller is not None:
        register_runtime_credential_routes(app, controller)
        if runtime.connection_runtime is not None:
            from .model_connections.routes import register_routes as register_connection_routes

            register_connection_routes(app, controller, runtime.connection_runtime)

    logging.getLogger(__name__).info(
        "bridge_startup phase=routes elapsed_ms=%.1f", (perf_counter() - started) * 1000
    )
    return app


def _warm_model_client() -> None:
    """Import the transport concurrently with local readiness, without creating a client."""
    started = perf_counter()
    logger = logging.getLogger(__name__)
    try:
        from llm_providers import LLMClient
    except Exception as error:
        # Keep the real import on first use. Never log provider configuration.
        logger.warning("bridge_startup phase=model_client failed=%s", type(error).__name__)
    else:
        logger.info(
            "bridge_startup phase=model_client client=%s elapsed_ms=%.1f",
            LLMClient.__name__,
            (perf_counter() - started) * 1000,
        )


def _make_lifespan(  # type: ignore[no-untyped-def]
    runtime: BridgeRuntime,
    *,
    model_warmup: Thread | None = None,
    controller: BridgeLifecycleController | None = None,
    data_lease: ExitStack | None = None,
):
    """构造 FastAPI lifespan：启动期拉起 AgentRuntime；退出期 stop + drain。"""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if controller is not None and controller.migration_only:
            try:
                yield
            finally:
                controller.begin_exit()
                runtime.close()
                if data_lease is not None:
                    data_lease.close()
            return
        await asyncio.to_thread(
            runtime.persistent_session_manager.deletions.recover, deletion_cleanup_steps(runtime)
        )
        directory = runtime.persistent_session_manager.directory
        if directory is not None:
            directory.start(share_recovery=runtime.transaction_reconciler is not None)
        if runtime.skill_service is not None:
            # The complete initial catalog is already installed by build_runtime.
            # The watcher reconciles the registration gap on its first poll.
            runtime.skill_service.start(wait_for_ready=False)
        if runtime.first_party_skill_updater is not None:
            runtime.first_party_skill_updater.start()
        if runtime.agent_runtime is not None:
            runtime.agent_runtime.start()
        reconciliation_stopping = ThreadEvent()
        reconciliation_task = (
            asyncio.create_task(
                asyncio.to_thread(
                    runtime.transaction_reconciler.reconcile_known_sessions,
                    mutation=runtime.persistent_session_manager.mutation,
                    binding_status=runtime.persistent_session_manager.startup_recovery_status,
                    stopping=reconciliation_stopping,
                )
            )
            if runtime.transaction_reconciler is not None
            else None
        )
        if runtime.im_runtime is not None:
            runtime.im_runtime.start()
        if runtime.session_delivery is not None:
            runtime.session_delivery.start()
        # Observers and wake listeners are registered during assembly. A new
        # notification or scheduled occurrence is durable even while its workers
        # are recovering. The scheduler must not claim work until recovery ends.
        startup_stopping = asyncio.Event()
        startup_tasks: list[asyncio.Task[None]] = []

        def start_dispatch() -> None:
            if controller is not None:
                controller.scheduled_recovery_completed()
                return
            if runtime.agent_runtime and not runtime.agent_runtime.activity_snapshot().accepting:
                return
            if runtime.schedule_coordinator is not None:
                runtime.schedule_coordinator.start()

        if runtime.notification_service is not None:
            startup_tasks.append(
                asyncio.create_task(
                    _start_recovering_service(
                        "notifications", runtime.notification_service.start, startup_stopping
                    )
                )
            )
        if runtime.scheduled_run_tracker is not None:
            startup_tasks.append(
                asyncio.create_task(
                    _start_recovering_service(
                        "scheduled_tasks",
                        runtime.scheduled_run_tracker.start,
                        startup_stopping,
                        on_ready=start_dispatch,
                    )
                )
            )
        elif runtime.schedule_coordinator is not None:
            start_dispatch()
        residency_stopping = asyncio.Event()
        residency_task = asyncio.create_task(
            maintain_session_residency(runtime, residency_stopping)
        )
        attachment_stopping = ThreadEvent()
        attachment_task = asyncio.create_task(
            asyncio.to_thread(reconcile_attachments, runtime, attachment_stopping)
        )
        try:
            yield
        finally:
            needs_drain = controller is None or controller.begin_exit()
            reconciliation_stopping.set()
            startup_stopping.set()
            attachment_stopping.set()
            residency_stopping.set()
            if needs_drain and runtime.agent_runtime is not None:
                # Direct ASGI shutdown can bypass the supervisor's /shutdown.
                # Keep the loop available for IM, approvals and final delivery.
                report = await asyncio.to_thread(runtime.agent_runtime.drain)
                if report.timed_out:
                    logging.getLogger(__name__).warning(
                        "bridge shutdown drain timed out running=%s", report.still_running
                    )
            # Never stop a worker or close its database beneath a startup recovery.
            await asyncio.gather(*startup_tasks)
            if model_warmup is not None and model_warmup.is_alive():
                await asyncio.to_thread(model_warmup.join)
            await attachment_task
            await residency_task
            if runtime.notification_service is not None:
                runtime.notification_service.quiesce()
            if reconciliation_task is not None:
                # Cancelling to_thread's asyncio wrapper leaves the actual reader alive.
                # Finish the current durable operation before closing runtime dependencies.
                await reconciliation_task
            stopped = True
            if runtime.schedule_coordinator is not None:
                stopped = await asyncio.to_thread(runtime.schedule_coordinator.stop, timeout=5.0)
            if runtime.scheduled_run_tracker is not None:
                notifications = runtime.scheduled_run_tracker.notifications
                if notifications is not None:
                    await asyncio.to_thread(notifications.stop)
            if runtime.session_delivery is not None:
                await asyncio.to_thread(runtime.session_delivery.stop)
            if runtime.im_runtime is not None:
                await runtime.im_runtime.stop(timeout=5.0)
            if runtime.agent_runtime is not None and not await asyncio.to_thread(
                runtime.agent_runtime.stop, timeout=5.0
            ):
                stopped = False
            if runtime.scheduled_run_tracker is not None and not await asyncio.to_thread(
                runtime.scheduled_run_tracker.stop, timeout=5.0
            ):
                stopped = False
            if runtime.notification_service is not None and not await asyncio.to_thread(
                runtime.notification_service.stop, timeout=5.0
            ):
                stopped = False
            if stopped:
                runtime.close()
                if data_lease is not None:
                    data_lease.close()
            else:
                logging.getLogger(__name__).error(
                    "bridge shutdown unconfirmed, preserving shared resources"
                )

    return lifespan


async def _start_recovering_service(
    name: str,
    start: Callable[[], object],
    stopping: asyncio.Event,
    *,
    on_ready: Callable[[], None] | None = None,
) -> None:
    retry_seconds = 1.0
    while not stopping.is_set():
        try:
            started = perf_counter()
            await asyncio.to_thread(start)
            if on_ready is not None and not stopping.is_set():
                on_ready()
            logging.getLogger(__name__).info(
                "bridge_startup phase=%s elapsed_ms=%.1f", name, (perf_counter() - started) * 1000
            )
            return
        except Exception:
            logging.getLogger(__name__).exception("%s startup recovery failed", name)
            with suppress(TimeoutError):
                await asyncio.wait_for(stopping.wait(), timeout=retry_seconds)
            retry_seconds = min(60.0, retry_seconds * 2)


class IsoLocalFormatter(logging.Formatter):
    """ISO8601 + milliseconds + local tz, matching ``{ts} [{level:5}] [{name}] {message}``."""

    LEVEL_WIDTH = 5

    def __init__(self) -> None:
        super().__init__(fmt="%(asctime)s [%(levelname)s] [%(name)s] %(message)s")

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return (
            datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds")
        )

    def format(self, record: logging.LogRecord) -> str:
        record.levelname = f"{record.levelname:<{self.LEVEL_WIDTH}}"
        return super().format(record)


def _install_file_log(logger: logging.Logger, path: Path, formatter: logging.Formatter) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RuntimeLogHandler(path)
    except OSError:
        return False
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    return True


def _configure_logging(level: str, *, console: bool = True) -> None:
    """配置 root + memory 双 handler 树，统一格式写到 ``log_dir()`` 下。

    - root logger 挂 ``agent_bridge.log``；源码运行另挂 stream，冻结运行避免重复写后台输出日志，覆盖 ``agent.*`` / ``agent_bridge.*``
      / ``llm_providers.*`` / ``tools.*`` / ``shared.*`` 等子树。
    - ``memory`` logger ``propagate=False`` 单独挂 ``memory.log``，避免重复。
    - 调用前先清已有 handler，保证 idempotent（测试反复调用 / 生产二次初始化安全）。
    """
    level_int = logging.getLevelName(level.upper())
    formatter = IsoLocalFormatter()
    target_dir = log_dir()
    root = logging.getLogger()
    memory_logger = logging.getLogger("memory")
    for logger in (root, memory_logger):
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            if isinstance(handler, RuntimeLogHandler):
                handler.close()
    root.setLevel(level_int)

    bridge_file = _install_file_log(root, target_dir / "agent_bridge.log", formatter)
    if console or not bridge_file:
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        root.addHandler(stream)
    if not bridge_file:
        root.warning("agent_bridge file log unavailable; using standard error")

    memory_logger.propagate = False
    if not _install_file_log(memory_logger, target_dir / "memory.log", formatter):
        # Keep memory output isolated, even from logging.lastResort.
        memory_logger.addHandler(logging.NullHandler())
        root.warning("memory file log unavailable")
