"""Exercise the actual ASGI sends and verify the next run, not just the response."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from agent.runtime import AgentRuntime, RunHandle, RunOutcome, Subscriber, UserEvent
from agent.runtime.cancellation import CancelReason
from agent.runtime.models import RunRequest
from agent_bridge.lifecycle import BridgeLifecycleController, DrainPayload
from agent_bridge.protocols.ag_ui.routes import register_routes as register_ag_ui
from agent_bridge.protocols.openai.routes import register_routes as register_openai
from agent_bridge.push import register_routes as register_push
from agent_bridge.routes.meta import register_routes as register_meta
from agent_bridge.routes.runs import register_routes as register_runs
from fastapi import FastAPI, HTTPException
from starlette.types import Message, Send
from test_human_input import make_runtime
from test_startup_input_contention import RecordingModel

from agent import Event, EventType, TextDelta
from llm_providers import LanguageModel
from runtime_config import streaming


@pytest.fixture
def bridge(tmp_path: Path) -> Iterator[tuple[FastAPI, AgentRuntime]]:
    runtime, manager, engine = make_runtime(
        tmp_path, lambda _: cast(LanguageModel, RecordingModel())
    )
    manager.create("default", runtime.default_model, session_id="room")
    seed: list[tuple[EventType, dict[str, Any]]] = [
        ("run_started", {"run_id": "failed", "started_at": datetime.now(UTC).isoformat()}),
        ("user_message", {"content": "original"}),
        ("run_error", {"run_id": "failed", "code": "upstream_transient", "recoverable": True}),
        ("run_terminal", {"run_id": "failed", "status": "failed"}),
    ]
    for kind, payload in seed:
        runtime.persistent_store.append_event(
            "room",
            Event(
                type=kind,
                uuid=f"old-{kind}",
                ts=datetime.now(UTC),
                payload=payload,
                meta={"run_id": "failed"},
            ),
        )
    app = FastAPI()
    register_ag_ui(app, runtime)
    register_meta(app, runtime)
    register_openai(app, runtime)
    register_push(app, runtime)
    engine.start()
    try:
        yield app, engine
    finally:
        engine.stop()
        manager.close()


async def _exchange(app: FastAPI, entry: str, disconnect: asyncio.Event, send: Send) -> None:
    path = "/ag-ui/run"
    headers = [(b"content-type", b"application/json")]
    messages = [{"id": "new", "role": "user", "content": "next text"}]
    payload: dict[str, Any] = {
        "thread_id": "room",
        "run_id": "run",
        "messages": messages,
        "tools": [],
        "context": [],
        "state": {},
        "forwarded_props": {},
    }
    if entry == "edit":
        path = "/v1/sessions/room/edit-resend-latest"
        payload = {"runId": "edit", "text": "replacement"}
    elif entry == "continue":
        path = "/v1/sessions/room/continue-tool-result"
        payload = {"runId": "continued", "sourceRunId": "failed"}
    elif entry in {"openai", "voice", "nonstreaming"}:
        path = "/v1/chat/completions"
        headers.append((b"x-agent-friend-session-id", b"room"))
        if entry == "voice":
            headers.extend(
                [
                    (b"x-agent-friend-voice-trace-id", b"trace"),
                    (b"x-agent-friend-voice-call-id", b"call"),
                    (b"x-agent-friend-voice-round-seq", b"1"),
                ]
            )
        payload = {"model": "test", "stream": entry != "nonstreaming", "messages": messages}
    elif entry == "push":
        path = "/push/subscribe"
    elif entry == "usage":
        path = "/v1/sessions/room/usage"

    sent = False

    async def receive() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": json.dumps(payload).encode()}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async with asyncio.timeout(10):
        await app(
            {
                "type": "http",
                "method": "GET" if entry in {"push", "usage"} else "POST",
                "path": path,
                "headers": headers,
                "query_string": b"",
                "asgi": {"version": "3.0", "spec_version": "2.4"},
            },
            receive,
            send,
        )


@pytest.mark.parametrize("entry", ["ag_ui", "edit", "continue", "openai", "voice"])
@pytest.mark.parametrize("failure", ["headers", "first_frame", "body", "waiting", "full"])
async def test_stream_loss_releases_session_without_another_read(
    bridge: tuple[FastAPI, AgentRuntime],
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    failure: str,
) -> None:
    app, engine = bridge
    release = threading.Event()
    started = threading.Event()
    disconnect = asyncio.Event()
    runs: list[RunHandle] = []

    def execute(request: RunRequest, handle: RunHandle) -> None:
        runs.append(handle)
        if request.run_id == "successor":
            return
        started.set()
        if failure == "full":
            # Fill every slot before the first frame reaches the wire.
            for i in range(128):
                handle.emit(TextDelta(text=str(i)))
            return
        if failure == "body":
            handle.emit(TextDelta(text="partial"))
        assert release.wait(10)
        # Without response-side cleanup this stops the worker at capacity.
        for i in range(256):
            handle.emit(TextDelta(text=str(i)))

    monkeypatch.setattr(engine._scheduler, "_execute", execute)
    frames: list[bytes] = []

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            assert await asyncio.to_thread(started.wait, 3)
            if failure == "headers":
                raise BrokenPipeError
            return
        frame = message["body"]
        frames.append(frame)
        if failure == "waiting":
            disconnect.set()
            return
        if failure == "full":
            assert await asyncio.to_thread(runs[0].wait, 3)
            assert runs[0].consumer_stall_seconds() is not None
        if failure != "body" or b"partial" in frame:
            raise BrokenPipeError

    try:
        if failure == "waiting":
            await _exchange(app, entry, disconnect, send)
            assert len(frames) == 1
        else:
            with pytest.raises(BrokenPipeError):
                await _exchange(app, entry, disconnect, send)
        first = runs[0]
        assert first.consumer_stall_seconds() is None
        cancelled = entry in {"openai", "voice"} and failure != "full"
        assert first.token.is_cancelled is cancelled
        if cancelled:
            assert first.token.cancellation is not None
            assert first.token.cancellation.reason is CancelReason.CONSUMER_ABANDONED
        release.set()
        successor = engine.submit(UserEvent("room", "next"), run_id="successor")
        result = await asyncio.to_thread(successor.wait, 3)
        assert result and result.outcome is RunOutcome.COMPLETED
        assert runs == [first, successor]
        assert first.terminal
        assert first.terminal.outcome is (
            RunOutcome.CANCELLED if cancelled else RunOutcome.COMPLETED
        )
    finally:
        release.set()


async def test_cancelled_http_task_withdraws_queued_openai_only(
    bridge: tuple[FastAPI, AgentRuntime], monkeypatch: pytest.MonkeyPatch
) -> None:
    app, engine = bridge
    started, release = threading.Event(), threading.Event()
    frame = asyncio.Event()
    calls: list[str] = []

    def execute(request: RunRequest, handle: RunHandle) -> None:
        calls.append(request.run_id)
        started.set()
        assert release.wait(10)

    monkeypatch.setattr(engine._scheduler, "_execute", execute)
    busy = engine.submit(UserEvent("room", "busy"), run_id="busy")

    async def send(message: Message) -> None:
        if message.get("body"):
            frame.set()

    try:
        assert await asyncio.to_thread(started.wait, 3)
        response = asyncio.create_task(_exchange(app, "openai", asyncio.Event(), send))
        await asyncio.wait_for(frame.wait(), 3)
        waiting = next(r for r in engine.list_run_snapshots() if r.run_id != "busy")
        assert waiting.started_at is None
        response.cancel()
        with pytest.raises(asyncio.CancelledError):
            await response
        cancelled = engine.get_run_snapshot(waiting.run_id)
        assert cancelled and cancelled.outcome == RunOutcome.CANCELLED
        assert not busy.token.is_cancelled
        release.set()
        successor = engine.submit(UserEvent("room", "next"), run_id="successor")
        terminal = await asyncio.to_thread(successor.wait, 3)
        assert terminal and terminal.outcome == RunOutcome.COMPLETED
        assert calls == ["busy", "successor"]
    finally:
        release.set()


@pytest.mark.parametrize("entry", ["push", "usage"])
async def test_committed_shutdown_ends_idle_subscription_without_waiting_for_the_desktop(
    tmp_path: Path, entry: str
) -> None:
    runtime, manager, engine = make_runtime(
        tmp_path, lambda _: cast(LanguageModel, RecordingModel())
    )
    shutdown = threading.Event()
    controller = BridgeLifecycleController(runtime, token="fixture")
    app = FastAPI()
    app.state.lifecycle_controller = controller
    register_push(app, runtime)
    register_runs(app, runtime)
    heartbeat = asyncio.Event()
    disconnect = asyncio.Event()
    responses: list[int] = []
    ends = 0

    async def send(message: Message) -> None:
        nonlocal ends
        if message["type"] == "http.response.start":
            responses.append(message["status"])
        elif message.get("more_body"):
            heartbeat.set()
        else:
            ends += 1

    engine.start()
    stream = asyncio.create_task(_exchange(app, entry, disconnect, send))
    try:
        await asyncio.wait_for(heartbeat.wait(), 2)
        # Stopping admission alone still permits a return to this same instance.
        await asyncio.to_thread(controller.drain, DrainPayload())
        with pytest.raises(HTTPException, match="controlled shutdown is unavailable"):
            await asyncio.to_thread(controller.shutdown, DrainPayload())
        assert not stream.done()
        assert engine.listeners.subscriber_count() == int(entry == "push")
        assert ("room" in runtime.session_residency._users) == (entry == "usage")
        assert not shutdown.is_set()
        controller.set_shutdown_callback(shutdown.set)
        await asyncio.to_thread(controller.shutdown, DrainPayload())
        assert shutdown.is_set()
        done, _ = await asyncio.wait([stream], timeout=1)
        assert stream in done, "shutdown must not wait for the UI to close its subscription"
        await stream
        assert ends == 1 and not disconnect.is_set()
        assert engine.listeners.subscriber_count() == 0
        assert "room" not in runtime.session_residency._users
        await _exchange(app, entry, disconnect, send)
        assert responses == [200, 503]
        assert engine.listeners.subscriber_count() == 0
        assert "room" not in runtime.session_residency._users
    finally:
        disconnect.set()
        await asyncio.gather(stream, return_exceptions=True)
        engine.stop()
        manager.close()


@pytest.mark.parametrize("failure", ["headers", "ready", "disconnect"])
async def test_usage_releases_only_its_own_pin_and_shutdown_hook(
    tmp_path: Path, failure: str
) -> None:
    runtime, manager, engine = make_runtime(
        tmp_path, lambda _: cast(LanguageModel, RecordingModel())
    )
    controller = BridgeLifecycleController(runtime, token="fixture")
    app = FastAPI()
    app.state.lifecycle_controller = controller
    register_runs(app, runtime)
    disconnect = asyncio.Event()

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            if failure == "headers":
                raise BrokenPipeError
        elif message.get("body"):
            assert message["body"] == b"data: ready\n\n"
            assert len(runtime.session_residency._users["room"]) == 2
            if failure == "ready":
                raise BrokenPipeError
            disconnect.set()

    engine.start()
    try:
        with runtime.session_residency.using("room"):
            original = runtime.session_residency._users["room"].copy()
            if failure == "disconnect":
                await _exchange(app, "usage", disconnect, send)
            else:
                with pytest.raises(BrokenPipeError):
                    await _exchange(app, "usage", disconnect, send)
            assert runtime.session_residency._users["room"] == original
            assert not controller._subscription_closers
    finally:
        engine.stop()
        manager.close()


@pytest.mark.parametrize("failure", ["headers", "heartbeat", "idle"])
async def test_push_unsubscribes_only_its_own_connection(
    bridge: tuple[FastAPI, AgentRuntime], failure: str
) -> None:
    app, engine = bridge
    listeners = engine.listeners
    other = Subscriber(loop=asyncio.get_running_loop(), accept_kinds=frozenset({"user_turn"}))
    listeners.register(other)
    disconnect = asyncio.Event()

    async def send(message: Message) -> None:
        assert listeners.subscriber_count() == 2
        if message["type"] == "http.response.start":
            assert (
                dict(message["headers"])[b"x-bridge-instance-id"].decode()
                == engine.runtime_identity.bridge_instance_id
            )
        if failure == "headers":
            raise BrokenPipeError
        if message["type"] == "http.response.body":
            assert b"heartbeat" in message["body"]
            if failure == "heartbeat":
                raise BrokenPipeError
            disconnect.set()

    try:
        if failure == "idle":
            await _exchange(app, "push", disconnect, send)
        else:
            with pytest.raises(BrokenPipeError):
                await _exchange(app, "push", disconnect, send)
        assert listeners.subscriber_count() == 1
        assert not other.disconnected.is_set()
    finally:
        listeners.unregister(other.id)


class _Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 0.0
        self._alarm = asyncio.Event()
        self._sleeping = asyncio.Event()
        monkeypatch.setattr(streaming, "monotonic", lambda: self.now)
        monkeypatch.setattr(streaming, "sleep", self.sleep)

    async def sleep(self, delay: float) -> None:
        assert 0 < delay <= streaming.STREAM_STALL_SECONDS
        self._sleeping.set()
        await self._alarm.wait()
        self._alarm.clear()

    async def advance(self, seconds: float) -> None:
        await self._sleeping.wait()
        self._sleeping.clear()
        self.now += seconds
        self._alarm.set()
        await asyncio.sleep(0)


@pytest.mark.parametrize("entry", ["ag_ui", "openai", "voice", "nonstreaming"])
async def test_idle_then_slow_but_progressing_delivers_every_delta_in_order(
    bridge: tuple[FastAPI, AgentRuntime], monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    app, engine = bridge
    clock = _Clock(monkeypatch)
    release = threading.Event()
    waiting = asyncio.Event()
    deltas = [f"{index}," for index in range(300)]
    frames: list[bytes] = []

    def execute(request: RunRequest, handle: RunHandle) -> None:
        assert release.wait(10)
        for text in deltas:
            handle.emit(TextDelta(text=text))

    monkeypatch.setattr(engine._scheduler, "_execute", execute)
    wait_readable = RunHandle.wait_readable

    async def observed(handle: RunHandle) -> None:
        waiting.set()
        await wait_readable(handle)

    monkeypatch.setattr(RunHandle, "wait_readable", observed)

    async def send(message: Message) -> None:
        if message["type"] != "http.response.body" or not message["body"]:
            return
        frames.append(message["body"])
        if len(frames) > 1:
            await clock.advance(streaming.STREAM_STALL_SECONDS - 0.01)

    async with asyncio.timeout(10):
        response = asyncio.create_task(_exchange(app, entry, asyncio.Event(), send))
        try:
            await waiting.wait()
            assert len(frames) == (0 if entry == "nonstreaming" else 1)
            if entry != "nonstreaming":
                # No data to consume during model/approval waits.
                await clock.advance(streaming.STREAM_STALL_SECONDS * 10)
                assert not response.done()
        finally:
            release.set()
        await response
    if entry == "nonstreaming":
        assert json.loads(frames[0])["choices"][0]["message"]["content"] == "".join(deltas)
    elif entry == "ag_ui":
        assert b"RUN_STARTED" in frames[0] and b"RUN_FINISHED" in frames[-1]
        assert [
            json.loads(b[6:])["delta"] for b in frames if b"TEXT_MESSAGE_CONTENT" in b
        ] == deltas
    else:
        assert b"assistant" in frames[0] and frames[-1] == b"data: [DONE]\n\n"
        assert [json.loads(b[6:])["choices"][0]["delta"]["content"] for b in frames[1:-2]] == deltas


@pytest.mark.parametrize("entry", ["ag_ui", "openai"])
@pytest.mark.parametrize("stall", ["first_frame", "consumption"])
async def test_no_progress_times_out_only_the_blocked_stream(
    bridge: tuple[FastAPI, AgentRuntime],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    entry: str,
    stall: str,
) -> None:
    app, engine = bridge
    clock = _Clock(monkeypatch)
    blocked, producing = asyncio.Event(), threading.Event()
    release = threading.Event()
    runs: list[RunHandle] = []

    def execute(request: RunRequest, handle: RunHandle) -> None:
        runs.append(handle)
        if request.run_id == "successor":
            return
        assert release.wait(10)
        handle.emit(TextDelta(text="started"))
        producing.set()
        for _ in range(256):
            handle.emit(TextDelta(text="more"))

    monkeypatch.setattr(engine._scheduler, "_execute", execute)

    async def stuck_reader(handle: RunHandle) -> None:
        blocked.set()
        await asyncio.Event().wait()

    if stall == "consumption":
        monkeypatch.setattr(RunHandle, "wait_readable", stuck_reader)
        real_stall = RunHandle.consumer_stall_seconds
        monkeypatch.setattr(
            RunHandle,
            "consumer_stall_seconds",
            lambda handle: clock.now if real_stall(handle) is not None else None,
        )

    async def send(message: Message) -> None:
        if message.get("body") and stall == "first_frame":
            blocked.set()
            await asyncio.Event().wait()

    async with asyncio.timeout(10):
        response = asyncio.create_task(_exchange(app, entry, asyncio.Event(), send))
        try:
            await blocked.wait()
        finally:
            release.set()
        assert await asyncio.to_thread(producing.wait, 3)
        await clock.advance(streaming.STREAM_STALL_SECONDS - 1)
        assert not response.done()
        await clock.advance(1)
        with pytest.raises(TimeoutError, match="stream stalled"):
            await response
        assert f"reason=no_progress stage={stall}" in caplog.text
        successor = engine.submit(UserEvent("room", "next"), run_id="successor")
        terminal = await asyncio.to_thread(successor.wait, 3)
        assert terminal and terminal.outcome is RunOutcome.COMPLETED
        first = runs[0].terminal
        assert first and first.outcome is (
            RunOutcome.CANCELLED if entry == "openai" else RunOutcome.COMPLETED
        )
        assert runs == [runs[0], successor]
