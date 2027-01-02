"""014 · bridge agent→桌面 push 通道（``GET /push/subscribe``）。

长 SSE 端点：客户端 connect → bridge 注册一个 :class:`Subscriber` 到
:class:`agent.runtime.AgentRuntime` 的 listener registry → AgentRuntime
每完成一轮 dispatch 把 envelope 推到 subscriber 的 asyncio.Queue →
本端点把 queue 里的 envelope 编码为 SSE 推给客户端。

15 秒无事件时发一个 heartbeat 防代理掐连接；客户端 disconnect 时反注册。

详见 docs/requirements/014-engine-main-loop-and-bridge-push/design.md §8.4。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from agent.runtime import PushEnvelope, Subscriber
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from ..protocols.streaming import BridgeStream
from .protocol import encode_envelope_sse

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi import FastAPI

    from ..assembly import BridgeRuntime
    from ..lifecycle import BridgeLifecycleController


HEARTBEAT_INTERVAL_SECONDS = 15.0


def register_routes(app: FastAPI, runtime: BridgeRuntime) -> None:
    """挂 push 通道路由（``GET /push/subscribe``）到 FastAPI app。"""
    router = APIRouter()

    @router.get("/push/subscribe")
    async def push_subscribe(
        kinds: str = Query(
            "agent_turn,user_turn",
            description=(
                "逗号分隔的 envelope kind 过滤：agent_turn / user_turn / "
                "session_changed / session_directory_changed / run_changed / "
                "filesystem_approval_changed"
            ),
        ),
    ) -> StreamingResponse:
        if runtime.agent_runtime is None:
            raise HTTPException(
                status_code=503,
                detail="agent_runtime 未装配——bridge 当前不接受 push 订阅",
            )

        accept_kinds = frozenset(k.strip() for k in kinds.split(",") if k.strip())
        if not accept_kinds:
            raise HTTPException(status_code=400, detail="kinds 不能为空")

        sub = Subscriber(
            loop=asyncio.get_running_loop(),
            accept_kinds=accept_kinds,
        )
        listeners = runtime.agent_runtime.listeners

        # A healthy SSE client may remain connected indefinitely. The server
        # waits for responses to finish *before* lifespan teardown, so wake
        # this stream at committed shutdown, never at a reversible drain.
        def finish() -> None:
            sub.disconnected.set()
            if sub.queue.empty():
                sub.queue.put_nowait(_heartbeat())

        def wake() -> None:
            try:
                sub.loop.call_soon_threadsafe(finish)
            except RuntimeError:
                # The connection's event loop already closed.
                listeners.unregister(sub.id)

        controller: BridgeLifecycleController | None = getattr(
            app.state, "lifecycle_controller", None
        )
        release = controller.track_subscription(wake) if controller is not None else None

        def unregister() -> None:
            if release is not None:
                release()
            listeners.unregister(sub.id)

        async def gen() -> AsyncGenerator[bytes, None]:
            if not sub.disconnected.is_set():
                yield encode_envelope_sse(_heartbeat())
            while not sub.disconnected.is_set():
                try:
                    env = await asyncio.wait_for(
                        sub.queue.get(), timeout=HEARTBEAT_INTERVAL_SECONDS
                    )
                except TimeoutError:
                    env = _heartbeat()
                if not sub.disconnected.is_set():
                    yield encode_envelope_sse(env)

        try:
            listeners.register(sub)
            stream = BridgeStream(gen(), on_close=unregister)
            stream.headers["X-Bridge-Instance-Id"] = (
                runtime.agent_runtime.runtime_identity.bridge_instance_id
            )
            return stream
        except BaseException:
            unregister()
            raise

    app.include_router(router)


def _heartbeat() -> PushEnvelope:
    return PushEnvelope(
        kind="heartbeat",
        session_id="",
        seq=0,
        source_kind=None,
        events=[],
    )
