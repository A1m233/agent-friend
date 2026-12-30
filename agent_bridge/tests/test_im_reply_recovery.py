"""Shared runtime, QQ receipt, interruption and restart boundaries."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent.conversation_events import AssistantSegmentStarted, CommandProgressReply, InputReceived
from agent.runtime import RunOutcome
from agent_bridge.protocols.im.adapters.qq_streaming import QQC2CStreamSession
from agent_bridge.protocols.im.content import OutboundContent
from agent_bridge.protocols.im.delivery.images import deliver_images
from agent_bridge.protocols.im.delivery.reply_store import (
    RESUME_SECONDS,
    ReplyPart,
    ReplyRoute,
    ReplyStore,
)
from agent_bridge.protocols.im.event import InboundEvent
from agent_bridge.protocols.im.provider import OutboundSendResult
from agent_bridge.protocols.im.reply_segments import IMReplyTarget, platform_message_keys
from agent_bridge.protocols.im.reply_style import Bubble
from agent_bridge.protocols.im.router import IMRouter
from agent_bridge.protocols.im.state import IMBindingKey, IMSessionBinding, IMStateStore
from agent_bridge.session_bridge import SessionBridge
from agent_bridge.session_requests import SessionRequestService
from test_human_input import make_runtime

from agent import TextDelta
from llm_providers import LanguageModel, LLMStreamEvent, LLMTextDelta, LLMTurnDone, ModelRequest


@pytest.fixture
def state(tmp_path: Path) -> IMStateStore:
    created = datetime(2026, 1, 1, tzinfo=UTC)
    return IMStateStore(tmp_path / "bindings.json", session_created_at=lambda _: created)


@pytest.fixture
def target(state: IMStateStore) -> IMSessionBinding:
    return state.set_binding(IMBindingKey("qq", "bot", "c2c", "chat"), "room")


def _provider() -> MagicMock:
    provider = MagicMock(type="qq", bind_id="bot")
    provider.status.return_value = "active"
    provider.send = AsyncMock(return_value=OutboundSendResult("delivered", "provider-id"))
    provider.open_text_stream = MagicMock(return_value=None)
    return provider


def _bridge(target: IMSessionBinding) -> MagicMock:
    bridge = MagicMock()

    def read(_sid: str, uid: str) -> Any:
        if uid == "input":
            return SimpleNamespace(
                type="user_input_received",
                meta={
                    "input_source": {
                        "platform_message_keys": platform_message_keys(target, ("incoming",))
                    }
                },
            )
        return SimpleNamespace(
            type="assistant_message",
            uuid=uid,
            payload={"content": "one. two.", "phase": "final_answer"},
            meta={
                "run_id": "run",
                "assistant_segment_id": "segment",
                "reply_to_user_message_id": "input",
            },
        )

    bridge.persistent_event.side_effect = read
    return bridge


def _start(router: IMRouter, provider: MagicMock, binding: IMSessionBinding) -> IMReplyTarget:
    event = InboundEvent(
        event_type="C2C_MESSAGE_CREATE",
        chat_id="chat",
        chat_scope="c2c",
        user_id="chat",
        message_id="incoming",
        timestamp="2026-12-17T12:00:00Z",
        message_type=0,
        content="question",
    )
    target = IMReplyTarget(
        binding,
        provider,
        event,
        "input",
        ("incoming",),
        (),
        lambda: True,
        asyncio.get_running_loop(),
        "run",
    )
    router._replies.register(target)
    router.on_runtime_event(
        "room",
        "run",
        AssistantSegmentStarted("segment", "run", "input", "im:qq", target.destination_id),
    )
    return target


def _delta(router: IMRouter, text: str) -> None:
    router.on_runtime_event(
        "room",
        "run",
        TextDelta(
            text,
            message_id="answer",
            assistant_segment_id="segment",
            reply_to_user_message_id="input",
        ),
    )


async def _join(router: IMRouter) -> None:
    await asyncio.sleep(0)
    async with asyncio.timeout(5):
        await asyncio.gather(*tuple(router._replies._tasks.values()))


def _progress(router: IMRouter, uid: str, *, owner: str = "input") -> None:
    router.on_runtime_event(
        "room",
        "run",
        CommandProgressReply(
            message_id=uid,
            text=f"progress {uid}",
            assistant_segment_id="segment",
            reply_to_user_message_id=owner,
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["delivered", "unknown"])
async def test_command_reply_is_not_a_final_or_resumable_body(
    tmp_path: Path,
    state: IMStateStore,
    target: IMSessionBinding,
    outcome: str,
) -> None:
    path = tmp_path / "reply.db"
    aliases = MagicMock()
    provider = _provider()
    bridge = _bridge(target)
    router = IMRouter(bridge, "p", "m", reply_db=path, reference_aliases=aliases)
    progress = asyncio.Event()

    async def send(content: OutboundContent) -> OutboundSendResult:
        if content.text == "progress first":
            progress.set()
            if outcome == "unknown":
                raise TimeoutError
            return OutboundSendResult("delivered", "sent-progress")
        return OutboundSendResult("delivered", "sent-body")

    provider.send.side_effect = send
    _start(router, provider, target)
    _progress(router, "wrong", owner="desktop")
    _progress(router, "first")
    _progress(router, "first")
    await asyncio.wait_for(progress.wait(), 4)
    assert not router.update_reply_confirmed(target, "run", "input", "segment")
    _delta(router, "one. two.")
    router.on_runtime_terminal("room", "run", RunOutcome.COMPLETED)
    await _join(router)
    assert router.update_reply_confirmed(target, "run", "input", "segment")
    with ReplyStore(path).connection() as db:
        rows = db.execute("SELECT slot,state FROM reply_parts ORDER BY rowid").fetchall()
    assert [tuple(row) for row in rows] == [("progress:first", outcome), ("body:0", "delivered")]
    assert [call.kwargs["event_uuid"] for call in aliases.put.call_args_list] == (
        ["first", "input", "answer"] if outcome == "delivered" else ["input", "answer"]
    )
    restarted = IMRouter(bridge, "p", "m", reply_db=path)
    await restarted.recover_replies(provider, state.matches_binding)
    _start(restarted, provider, target)
    _progress(restarted, "first")
    restarted.on_runtime_terminal("room", "run", RunOutcome.COMPLETED)
    await _join(restarted)
    sent = [call.args[0] for call in provider.send.await_args_list]
    assert [item.text for item in sent] == ["progress first", "one. two."]
    assert sent[0].reply_to_message_id == "incoming" and sent[0].controls is None
    assert sent[1].controls is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["cancel", "rebind", "desktop"])
async def test_command_reply_tail_obeys_target_and_stop(
    tmp_path: Path, state: IMStateStore, target: IMSessionBinding, end: str
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    provider = _provider()

    async def send(content: OutboundContent) -> OutboundSendResult:
        started.set()
        await release.wait()
        return OutboundSendResult("delivered", "ack")

    provider.send.side_effect = send
    router = IMRouter(_bridge(target), "p", "m", reply_db=tmp_path / "reply.db")
    target_ref = _start(router, provider, target)
    target_ref.current = lambda: state.matches_binding(target)
    _progress(router, "first")
    await asyncio.wait_for(started.wait(), 4)
    if end == "rebind":
        state.set_binding(target.key, "other")
        state.set_binding(target.key, "room")
    if end == "desktop":
        router.on_runtime_event("room", "run", InputReceived("desktop", "run", None, "switch"))
    _progress(router, "second")
    router.on_runtime_terminal(
        "room", "run", RunOutcome.CANCELLED if end == "cancel" else RunOutcome.COMPLETED
    )
    release.set()
    await _join(router)
    assert [call.args[0].text for call in provider.send.await_args_list] == (
        ["progress first", "本轮已取消。"] if end == "cancel" else ["progress first"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_inflight_qq_frame_does_not_flush_tail_after_shared_stop(
    tmp_path: Path,
    target: IMSessionBinding,
    cancel: bool,
) -> None:
    provider = _provider()
    first = asyncio.Event()
    release = asyncio.Event()
    frames = []
    api = AsyncMock()

    async def request(_method: str, _url: str, payload: dict[str, Any]) -> dict[str, str]:
        frames.append((payload["input_state"], payload["content_raw"]))
        first.set()
        await release.wait()
        return {"id": "ok"}

    api.request.side_effect = request
    provider.open_text_stream.side_effect = lambda ctx: QQC2CStreamSession(
        api=api, bind_id="bot", context=ctx, msg_seq=1
    )
    path = tmp_path / "reply.db"
    router = IMRouter(_bridge(target), "persona", "model", reply_db=path)
    _start(router, provider, target)
    _delta(router, "first")
    await asyncio.wait_for(first.wait(), 4)
    _delta(router, "__tail")
    router.on_runtime_terminal(
        "room", "run", RunOutcome.CANCELLED if cancel else RunOutcome.COMPLETED
    )
    release.set()
    await _join(router)
    assert frames[0] == (1, "first")
    if cancel:
        assert frames[1:] == [(10, "first\n\n本轮已取消。")]
        provider.send.assert_not_awaited()
    else:
        assert frames[-1] == (10, "first__tail")
    store = ReplyStore(path)
    assert not store.pending("qq", "bot")
    with store.connection() as db:
        saved = db.execute(
            "SELECT state,message_id FROM reply_parts WHERE slot LIKE 'stream:%'"
        ).fetchall()
    assert [tuple(item) for item in saved] == [("delivered", "ok")] * len(frames)


@pytest.mark.asyncio
async def test_cancelled_natural_reply_does_not_suggest_repeating_work(
    tmp_path: Path,
    target: IMSessionBinding,
) -> None:
    provider = _provider()
    style = MagicMock()
    router = IMRouter(
        _bridge(target), "persona", "model", reply_style=style, reply_db=tmp_path / "r.db"
    )
    _start(router, provider, target)
    _delta(router, "private tail")
    router.on_runtime_terminal("room", "run", RunOutcome.CANCELLED)
    await _join(router)
    assert [call.args[0].text for call in provider.send.await_args_list] == ["本轮已取消。"]
    style.prepare.assert_not_called()


@pytest.mark.asyncio
async def test_restart_only_continues_unsent_frozen_bubble_without_rewrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "log"))
    requests = []

    class Model:
        context_window = 128000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            requests.append(request)
            yield LLMTextDelta(text="one. two.")
            yield LLMTurnDone(stop_reason="end_turn")

    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, Model()))
    manager.create("default", runtime.default_model, session_id="room")
    state = IMStateStore(
        tmp_path / "bindings.json",
        session_created_at=manager.reader.created_at,
    )
    target = state.set_binding(IMBindingKey("qq", "bot", "c2c", "chat"), "room")
    inbox = SessionRequestService(runtime)
    path = tmp_path / "replies.db"
    style = MagicMock()
    style.prepare.return_value = [Bubble("one", 0, 4), Bubble("two", 5, 9)]
    provider = _provider()
    bridge = SessionBridge(runtime)
    router = IMRouter(
        bridge,
        "default",
        runtime.default_model,
        reply_style=style,
        reply_db=path,
        request_service=inbox,
    )
    inbox.add_output_listener(router.on_runtime_event)
    inbox.add_terminal_listener(router.on_runtime_terminal)
    saved = asyncio.Event()
    from agent_bridge.protocols.im import router as module

    async def partial(bubbles: Any, send: Any) -> None:
        await send(0, bubbles[0])
        saved.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(module, "send_bubbles", partial)
    engine.start()
    try:
        await router.handle_inbound(
            "qq",
            InboundEvent(
                event_type="C2C_MESSAGE_CREATE",
                chat_id="chat",
                chat_scope="c2c",
                user_id="chat",
                message_id="incoming",
                timestamp=datetime.now(UTC).isoformat(),
                message_type=0,
                content="question",
            ),
            provider,
            session_id="room",
            binding=target,
            binding_current=lambda: state.matches_binding(target),
            durable=True,
        )
        await asyncio.wait_for(saved.wait(), 10)
        assert [call.args[0].text for call in provider.send.await_args_list] == ["one"]
        await router.recover_replies(provider, state.matches_binding)
        await router.stop_delivery()
        restarted = IMRouter(bridge, "p", "m", reply_style=style, reply_db=path)
        new = _provider()
        await asyncio.gather(
            *(restarted.recover_replies(new, state.matches_binding) for _ in range(2))
        )
        await restarted.recover_replies(new, state.matches_binding)
    finally:
        await router.stop_delivery()
        engine.stop()
        manager.close()
    assert len(requests) == 1
    new.send.assert_awaited_once()
    resumed = new.send.await_args.args[0]
    assert resumed.text == "two" and resumed.reply_to_message_id == "incoming" and resumed.controls
    style.prepare.assert_called_once()
    with ReplyStore(path).connection() as db:
        rows = db.execute("SELECT state,payload FROM reply_parts").fetchall()
    assert [tuple(r) for r in rows] == [("delivered", None)] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["stale", "expired", "missing", "unknown", "interrupted", "valid"])
async def test_frozen_image_identity_and_prior_attempt_are_rechecked(
    case: str,
    tmp_path: Path,
    target: IMSessionBinding,
    state: IMStateStore,
) -> None:
    path = tmp_path / "replies.db"
    clock = (lambda: time.time() - RESUME_SECONDS - 5) if case == "expired" else time.time
    store = ReplyStore(path, now=clock)
    route = ReplyRoute(target, "run", "segment", "input", "incoming")
    assert store.begin(route)
    assert not store.begin(route)
    store.prepare(
        route.key,
        [
            ReplyPart("prefix", "plain_text", "answer"),
            ReplyPart("", "plain_text", "photo", image=True, image_index=0),
        ],
    )
    assert store.claim(route.key, "body:0", prepared=True)
    if case != "interrupted":
        store.settle(
            route.key,
            "body:0",
            OutboundSendResult("unknown" if case == "unknown" else "delivered", "id"),
        )
    bridge = _bridge(target)
    bridge.generated_image_path.return_value = (tmp_path / "file.png", "file.png")
    provider = _provider()
    if case == "missing":
        bridge.persistent_event.side_effect = None
        bridge.persistent_event.return_value = None
    if case == "stale":
        state.set_binding(target.key, "other")
        state.set_binding(target.key, "room")
    router = IMRouter(bridge, "p", "m", reply_db=path)
    await router.recover_replies(provider, state.matches_binding)
    if case == "valid":
        provider.send.assert_awaited_once()
        assert provider.send.await_args.args[0].image.path == tmp_path / "file.png"
        bridge.record_image_delivery.assert_called_once()
    else:
        provider.send.assert_not_awaited()
    assert store.pending("qq", "bot") == []


@pytest.mark.asyncio
async def test_image_receipt_contention_does_not_block_shared_loop() -> None:
    entered = threading.Event()
    release = threading.Event()

    def record(_n: int, _receipt: OutboundSendResult) -> None:
        entered.set()
        release.wait(4)

    provider = _provider()
    item = OutboundContent("chat", "c2c", "image")
    task = asyncio.create_task(
        deliver_images(
            OutboundContent("chat", "c2c", ""),
            [item],
            None,
            provider.send,
            should_stop=lambda: False,
            on_receipt=record,
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert not task.done()
    finally:
        release.set()
        await task
    provider.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_reply_receipt_repair_does_not_repeat_dispatch(
    tmp_path: Path,
    target: IMSessionBinding,
    state: IMStateStore,
    committed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "reply.db"
    bridge = _bridge(target)
    provider = _provider()
    router = IMRouter(bridge, "p", "m", reply_db=path)
    saved = ReplyStore.settle
    calls = 0

    def interrupted(
        store: ReplyStore, key: str, slot: str, result: OutboundSendResult, chars: int = 0
    ) -> None:
        nonlocal calls
        calls += 1
        if committed or calls > 1:
            saved(store, key, slot, result, chars)
        if calls == 1:
            raise OSError("write interrupted")

    monkeypatch.setattr(ReplyStore, "settle", interrupted)
    _start(router, provider, target)
    _delta(router, "answer")
    router.on_runtime_terminal("room", "run", RunOutcome.COMPLETED)
    await _join(router)
    await IMRouter(bridge, "p", "m", reply_db=path).recover_replies(provider, state.matches_binding)
    provider.send.assert_awaited_once()
    assert calls == 2
    with ReplyStore(path).connection() as db:
        row = db.execute("SELECT state,message_id FROM reply_parts").fetchone()
        assert tuple(row) == ("delivered", "provider-id")


def test_pending_reply_cost_does_not_grow_with_settled_history(
    tmp_path: Path,
    target: IMSessionBinding,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ReplyStore(tmp_path / "reply.db")
    route = ReplyRoute(target, "run", "segment", "input", "incoming")
    assert store.begin(route)
    store.prepare(route.key, [ReplyPart("one", "plain_text", "answer")])
    connect = sqlite3.connect
    steps = 0

    def count() -> int:
        nonlocal steps
        steps += 1
        return 0

    def measured(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db: sqlite3.Connection = connect(*args, **kwargs)
        db.set_progress_handler(count, 1)
        return db

    monkeypatch.setattr(sqlite3, "connect", measured)
    costs = []
    for size in (10, 1000):
        with store.connection() as db:
            db.executemany(
                """INSERT INTO replies(id,platform,account,scope,chat,session,binding,
                    bound_at,run_id,segment_id,user_id,reply_to)
                    VALUES (?,'qq','bot','c2c','chat','room','old','past','r','s','u','m')""",
                [(f"old-{size}-{n}",) for n in range(size)],
            )
        steps = 0
        assert store.pending("qq", "bot") == [route.key]
        costs.append(steps)
    assert costs[1] <= costs[0] + 10
