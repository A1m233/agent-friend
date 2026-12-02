"""应用级受管执行环境协调器。"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from .models import (
    EnvironmentStatus,
    ManagedEnvironmentError,
    PreparedExecutionEnvironmentSnapshot,
    PreparedProviderEnvironment,
    ProviderHealth,
    ProviderIdentity,
    ResolvedManagedCommand,
)

logger = logging.getLogger(__name__)


class EnvironmentProvider(Protocol):
    """首期静态 provider registry 使用的最小内部接口。"""

    name: str
    identity: ProviderIdentity

    def prepare_global(self) -> ProviderHealth: ...

    def prepare_session(
        self,
        session_key: str,
        health: ProviderHealth,
    ) -> PreparedProviderEnvironment: ...

    def resolve_command(
        self,
        environment: PreparedProviderEnvironment,
        argv: tuple[str, ...],
    ) -> ResolvedManagedCommand | None: ...

    def matches_command(self, argv: tuple[str, ...]) -> bool: ...

    def needs_writable_session(
        self, environment: PreparedProviderEnvironment, argv: tuple[str, ...]
    ) -> bool: ...

    def prepare_writable_session(
        self, environment: PreparedProviderEnvironment
    ) -> PreparedProviderEnvironment: ...

    def record_command_success(
        self,
        command: ResolvedManagedCommand,
    ) -> PreparedProviderEnvironment: ...

    def collect_diagnostics(
        self,
        *,
        active_session_keys: frozenset[str],
    ) -> dict[str, object]: ...

    def classify_failure(
        self,
        command: ResolvedManagedCommand,
        output: str,
    ) -> tuple[str, str] | None: ...

    def hold_session(self, session_key: str) -> AbstractContextManager[None]: ...

    def release_session(self, session_key: str) -> None: ...

    def collect_health(self) -> ProviderHealth: ...

    def gc(self, *, active_session_keys: frozenset[str]) -> dict[str, int]: ...


@dataclass
class _SessionUse:
    """Only active runs and outstanding preparation retain an environment lease."""

    future: Future[PreparedExecutionEnvironmentSnapshot]
    guards: ExitStack
    runs: dict[str, PreparedExecutionEnvironmentSnapshot | None]
    latest: PreparedExecutionEnvironmentSnapshot | None = None
    writable: dict[str, Future[PreparedProviderEnvironment]] = field(default_factory=dict)


class ExecutionEnvironmentManager:
    """协调 global prepare、session single-flight 与 run snapshot。"""

    def __init__(
        self,
        providers: Iterable[EnvironmentProvider],
        *,
        prepare_timeout_seconds: float = 30.0,
        max_workers: int = 4,
    ) -> None:
        provider_tuple = tuple(providers)
        names = [provider.name for provider in provider_tuple]
        if len(names) != len(set(names)):
            raise ValueError("execution environment provider 名称必须唯一")
        self._providers = {provider.name: provider for provider in provider_tuple}
        self._prepare_timeout_seconds = prepare_timeout_seconds
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, min(max_workers, len(provider_tuple) + 1)),
            thread_name_prefix="execution-environment",
        )
        self._lock = threading.RLock()
        self._global_futures: dict[str, Future[ProviderHealth]] = {}
        self._maintenance = ThreadPoolExecutor(max_workers=1, thread_name_prefix="environment-gc")
        self._maintenance_future: Future[None] | None = None
        self._gc_lock = threading.Lock()
        self._sessions: dict[str, _SessionUse] = {}
        self._processes: dict[str, tuple[str, ExitStack]] = {}
        self._deleting: set[str] = set()
        self._closed = False

    @property
    def provider_names(self) -> tuple[str, ...]:
        return tuple(self._providers)

    def start(self) -> None:
        """Warm the shared bases and schedule one independent maintenance pass."""
        with self._lock:
            self._ensure_open()
            if self._maintenance_future is not None:
                return
            for name, provider in self._providers.items():
                self._global_futures[name] = self._executor.submit(self._prepare_global, provider)
            self._maintenance_future = self._maintenance.submit(self._startup_gc)

    def snapshot_for_tool(
        self,
        session_id: str,
        run_id: str,
        *,
        check_cancelled: Callable[[], None] | None = None,
        timeout_seconds: float | None = None,
    ) -> PreparedExecutionEnvironmentSnapshot:
        """Acquire the session on demand. A waiter's deadline does not end shared preparation."""
        started = time.monotonic()
        timeout = self._prepare_timeout_seconds if timeout_seconds is None else timeout_seconds
        deadline = started + max(0.0, timeout)
        if check_cancelled is not None:
            check_cancelled()
        session_key = session_key_for(session_id)
        with self._lock:
            self.start()
            if session_key in self._deleting:
                raise ManagedEnvironmentError(
                    "managed_environment_unavailable", "受管执行环境准备失败。"
                )
            use = self._sessions.get(session_key)
            if use is None:
                # Keep the disk environment pinned across both asynchronous preparation and use.
                with ExitStack() as guards:
                    for provider in self._providers.values():
                        guards.enter_context(provider.hold_session(session_key))
                    future = self._executor.submit(self._prepare_session, session_key, started)
                    use = _SessionUse(future, guards.pop_all(), {run_id: None})
                self._sessions[session_key] = use
                future.add_done_callback(lambda _: self._release_if_idle(session_key, use))
            else:
                snapshot = use.runs.setdefault(run_id, None)
                if snapshot is not None:
                    return snapshot

        def check_waiter() -> None:
            if check_cancelled is not None:
                check_cancelled()
            with self._lock:
                self._check_run(session_key, run_id, use)

        if not _wait_for_prepare(use.future, deadline, check_waiter):
            logger.info(
                "execution_environment phase=tool_wait outcome=timeout elapsed_ms=%.1f",
                (time.monotonic() - started) * 1000,
            )
            return self._unavailable_snapshot(
                session_key,
                code="managed_environment_prepare_timeout",
                message="受管执行环境未能在首轮准备时限内完成。",
            )
        with self._lock:
            self._check_run(session_key, run_id, use)
            bound = use.runs[run_id]
            if bound is None:
                bound = use.latest or use.future.result()
                use.runs[run_id] = bound
        logger.info(
            "execution_environment phase=tool_wait outcome=complete elapsed_ms=%.1f",
            (time.monotonic() - started) * 1000,
        )
        return bound

    def _check_run(self, session_key: str, run_id: str, use: _SessionUse) -> None:
        if self._closed or self._sessions.get(session_key) is not use or run_id not in use.runs:
            raise ManagedEnvironmentError("managed_environment_unavailable", "受管执行环境不可用。")

    def _release_if_idle(self, session_key: str, use: _SessionUse) -> None:
        # Also runs when an abandoned prepare finishes after the last waiter has left.
        with self._lock:
            if (
                self._sessions.get(session_key) is use
                and not use.runs
                and use.future.done()
                and all(future.done() for future in use.writable.values())
            ):
                self._sessions.pop(session_key)
                use.guards.close()

    def resolve_command(
        self,
        snapshot: PreparedExecutionEnvironmentSnapshot,
        argv: tuple[str, ...],
        *,
        check_cancelled: Callable[[], None] | None = None,
        timeout_seconds: float | None = None,
    ) -> ResolvedManagedCommand | None:
        if check_cancelled is not None:
            check_cancelled()
        for name, provider in self._providers.items():
            environment = snapshot.provider(name)
            if environment is None:
                continue
            if (
                environment.status is not EnvironmentStatus.UNAVAILABLE
                and provider.needs_writable_session(environment, argv)
            ):
                environment = self._writable_environment(
                    provider, environment, check_cancelled, timeout_seconds
                )
            resolved = provider.resolve_command(environment, argv)
            if resolved is not None:
                return resolved
        return None

    def _writable_environment(
        self,
        provider: EnvironmentProvider,
        environment: PreparedProviderEnvironment,
        check_cancelled: Callable[[], None] | None,
        timeout_seconds: float | None,
    ) -> PreparedProviderEnvironment:
        started = time.monotonic()
        budget = self._prepare_timeout_seconds if timeout_seconds is None else timeout_seconds
        key = environment.session_key
        with self._lock:
            use = self._sessions.get(key)
            if self._closed or use is None or not use.runs:
                raise ManagedEnvironmentError(
                    "managed_environment_unavailable", "受管执行环境不可用。"
                )
            latest = use.latest.provider(provider.name) if use.latest else None
            if latest is not None and latest.writable_roots:
                return latest
            future = use.writable.get(provider.name)
            if future is None:
                future = self._executor.submit(provider.prepare_writable_session, environment)
                use.writable[provider.name] = future
                future.add_done_callback(lambda _: self._release_if_idle(key, use))

        def check_waiter() -> None:
            if check_cancelled is not None:
                check_cancelled()
            with self._lock:
                if self._closed or self._sessions.get(key) is not use or not use.runs:
                    raise ManagedEnvironmentError(
                        "managed_environment_unavailable", "受管执行环境不可用。"
                    )

        ready = _wait_for_prepare(future, started + max(0.0, budget), check_waiter)
        logger.info(
            "execution_environment phase=writable_wait outcome=%s elapsed_ms=%.1f",
            "complete" if ready else "timeout",
            (time.monotonic() - started) * 1000,
        )
        if not ready:
            raise ManagedEnvironmentError(
                "managed_environment_prepare_timeout", "受管执行环境未能在首轮准备时限内完成。"
            )
        try:
            return future.result()
        except ManagedEnvironmentError:
            raise
        except Exception as exc:
            raise ManagedEnvironmentError(
                "managed_environment_prepare_failed", "受管执行环境准备失败。"
            ) from exc

    def matches_command(self, argv: tuple[str, ...]) -> bool:
        return any(provider.matches_command(argv) for provider in self._providers.values())

    def record_command_success(
        self,
        session_id: str,
        run_id: str,
        command: ResolvedManagedCommand,
    ) -> PreparedProviderEnvironment:
        provider = next(
            (
                candidate
                for candidate in self._providers.values()
                if candidate.identity.provider == command.provider.identity.provider
            ),
            None,
        )
        if provider is None:
            raise RuntimeError("managed command provider is no longer registered")
        updated = provider.record_command_success(command)
        session_key = session_key_for(session_id)
        with self._lock:
            use = self._sessions.get(session_key)
            if use is not None and (snapshot := use.runs.get(run_id)) is not None:
                providers = dict(snapshot.providers)
                providers[provider.name] = updated
                use.latest = PreparedExecutionEnvironmentSnapshot(
                    session_key=session_key,
                    providers=providers,
                )
                use.runs[run_id] = use.latest
        return updated

    def release_run(self, session_id: str, run_id: str) -> None:
        session_key = session_key_for(session_id)
        with self._lock:
            use = self._sessions.get(session_key)
            if use is not None:
                use.runs.pop(run_id, None)
                self._release_if_idle(session_key, use)

    def retain_process(self, session_id: str, process_id: str) -> None:
        """Keep an approved process's environment live beyond its originating run."""
        session_key = session_key_for(session_id)
        with self._lock:
            self._ensure_open()
            if session_key not in self._sessions:
                raise ManagedEnvironmentError(
                    "managed_environment_unavailable", "受管执行环境不可用。"
                )
            if process_id in self._processes:
                raise RuntimeError("command process already has an environment lease")
            with ExitStack() as guards:
                for provider in self._providers.values():
                    guards.enter_context(provider.hold_session(session_key))
                self._processes[process_id] = (session_key, guards.pop_all())

    def release_process(self, process_id: str) -> None:
        with self._lock:
            held = self._processes.pop(process_id, None)
            if held is not None:
                held[1].close()

    def _active_session_keys(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._sessions) | {key for key, _hold in self._processes.values()}

    def delete_session(self, session_id: str) -> None:
        session_key = session_key_for(session_id)
        with self._lock:
            self._ensure_open()
            if session_key in self._active_session_keys() or session_key in self._deleting:
                raise RuntimeError("session 仍有 active execution environment")
            self._deleting.add(session_key)
        try:
            for provider in self._providers.values():
                provider.release_session(session_key)
        finally:
            with self._lock:
                self._deleting.discard(session_key)

    def collect_health(self) -> dict[str, ProviderHealth]:
        result: dict[str, ProviderHealth] = {}
        for name, provider in self._providers.items():
            try:
                result[name] = provider.collect_health()
            except Exception:
                logger.warning("execution environment health collection failed", exc_info=True)
                result[name] = ProviderHealth(
                    identity=provider.identity,
                    status=EnvironmentStatus.UNAVAILABLE,
                    error_code="managed_environment_health_failed",
                )
        return result

    def collect_diagnostics(self) -> dict[str, object]:
        active = self._active_session_keys()
        providers = [
            provider.collect_diagnostics(active_session_keys=active)
            for provider in self._providers.values()
        ]
        statuses = [str(item.get("status", "unavailable")) for item in providers]
        status = (
            "ready"
            if statuses and all(value == "ready" for value in statuses)
            else "unavailable"
            if not statuses or all(value == "unavailable" for value in statuses)
            else "degraded"
        )
        return {
            "schemaVersion": 1,
            "status": status,
            "providers": providers,
        }

    def classify_failure(
        self,
        command: ResolvedManagedCommand,
        output: str,
    ) -> tuple[str, str] | None:
        provider = next(
            (
                candidate
                for candidate in self._providers.values()
                if candidate.identity.provider == command.provider.identity.provider
            ),
            None,
        )
        return provider.classify_failure(command, output) if provider is not None else None

    def _startup_gc(self) -> None:
        try:
            for name, provider in self._providers.items():
                health = self._global_futures[name].result()
                with self._lock:
                    if self._closed:
                        return
                if health.status is not EnvironmentStatus.UNAVAILABLE:
                    self._collect_garbage(provider)
        except CancelledError:
            return
        except Exception:
            logger.warning("execution environment startup maintenance failed", exc_info=True)

    def _collect_garbage(self, provider: EnvironmentProvider) -> dict[str, int]:
        with self._gc_lock:
            with self._lock:
                active = self._active_session_keys() | self._deleting
            started = time.monotonic()
            try:
                return provider.gc(active_session_keys=active)
            finally:
                logger.info(
                    "execution_environment phase=maintenance provider=%s elapsed_ms=%.1f",
                    provider.name,
                    (time.monotonic() - started) * 1000,
                )

    def gc(self) -> dict[str, dict[str, int]]:
        return {p.name: self._collect_garbage(p) for p in self._providers.values()}

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for session_key, use in list(self._sessions.items()):
                use.runs.clear()
                self._release_if_idle(session_key, use)
            for _, guards in self._processes.values():
                guards.close()
            self._processes.clear()
        self._maintenance.shutdown(wait=False, cancel_futures=True)
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _prepare_global(self, provider: EnvironmentProvider) -> ProviderHealth:
        try:
            return provider.prepare_global()
        except Exception as exc:
            logger.warning("execution environment global prepare failed", exc_info=True)
            return ProviderHealth(
                identity=provider.identity,
                status=EnvironmentStatus.UNAVAILABLE,
                error_code="managed_environment_unavailable",
                message=str(exc),
            )

    def _prepare_session(
        self,
        session_key: str,
        scheduled_at: float,
    ) -> PreparedExecutionEnvironmentSnapshot:
        logger.info(
            "execution_environment phase=session_queue elapsed_ms=%.1f",
            (time.monotonic() - scheduled_at) * 1000,
        )
        providers: dict[str, PreparedProviderEnvironment] = {}
        for name, provider in self._providers.items():
            future = self._global_futures[name]
            health = future.result()
            if health.status is EnvironmentStatus.UNAVAILABLE:
                providers[name] = PreparedProviderEnvironment(
                    identity=health.identity,
                    status=EnvironmentStatus.UNAVAILABLE,
                    session_key=session_key,
                    error_code=health.error_code or "managed_environment_unavailable",
                    message=health.message,
                    prepare_duration_seconds=health.prepare_duration_seconds,
                )
                continue
            try:
                providers[name] = provider.prepare_session(session_key, health)
            except Exception as exc:
                logger.warning(
                    "execution environment provider session prepare failed", exc_info=True
                )
                providers[name] = PreparedProviderEnvironment(
                    identity=provider.identity,
                    status=EnvironmentStatus.UNAVAILABLE,
                    session_key=session_key,
                    error_code=getattr(exc, "code", "managed_environment_prepare_failed"),
                    message=str(exc),
                )
        return PreparedExecutionEnvironmentSnapshot(session_key=session_key, providers=providers)

    def _unavailable_snapshot(
        self,
        session_key: str,
        *,
        code: str,
        message: str,
    ) -> PreparedExecutionEnvironmentSnapshot:
        return PreparedExecutionEnvironmentSnapshot(
            session_key=session_key,
            providers={
                name: PreparedProviderEnvironment(
                    identity=provider.identity,
                    status=EnvironmentStatus.UNAVAILABLE,
                    session_key=session_key,
                    error_code=code,
                    message=message,
                )
                for name, provider in self._providers.items()
            },
        )

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("execution environment manager 已关闭")


def _wait_for_prepare[T](
    future: Future[T], deadline: float, check_waiter: Callable[[], None]
) -> bool:
    """Bound only this caller's wait and leave the shared preparation running."""
    while True:
        check_waiter()
        if future.done():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        wait((future,), timeout=min(remaining, 0.05))


def session_key_for(session_id: str) -> str:
    """把产品 session id 转换为不可逆、固定长度的内部目录 key。"""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]


def environment_root_layout(root: Path) -> dict[str, Path]:
    """集中声明用户数据根下的 owner 边界。"""
    return {
        "sessions": root / "sessions",
        "shared_cache": root / "shared-cache",
        "staging": root / "staging",
        "locks": root / "locks",
    }


__all__ = [
    "EnvironmentProvider",
    "ExecutionEnvironmentManager",
    "environment_root_layout",
    "session_key_for",
]
