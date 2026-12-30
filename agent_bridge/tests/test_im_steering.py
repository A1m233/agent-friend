"""A shared run changes direction through the desktop and QQ ingress paths."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
import test_human_input
from agent.conversation_events import CommandProgressReply
from agent.runtime import AgentRuntime
from agent.system_prompt import DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.protocols.im.adapters.qq_streaming import QQC2CStreamSession
from agent_bridge.protocols.im.content import OutboundContent
from agent_bridge.protocols.im.event import InboundEvent
from agent_bridge.protocols.im.provider import OutboundSendResult
from agent_bridge.protocols.im.reply_style import Bubble
from agent_bridge.protocols.im.router import IMRouter
from agent_bridge.protocols.im.state import IMBindingKey, IMStateStore
from agent_bridge.session_bridge import PersistentBootstrap, SessionBridge
from agent_bridge.session_requests import SessionRequestService
from agent_bridge.settings import BridgeSettings
from test_desktop_command_progress import WaitingCommand, assert_progress_request

from agent import (
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    SessionManager,
    ToolRegistry,
    make_default_registry,
)
from llm_providers import (
    LanguageModel,
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
    ModelResponse,
)


@pytest.mark.asyncio
async def test_switch_reply_surface_on_running_conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = [threading.Event(), threading.Event()]
    finish = threading.Event()
    requests: list[ModelRequest] = []
    external_post_turn: list[bool] = []
    bind = SessionBridge.bind_persistent

    def observed_bind(
        bridge: SessionBridge, boot: PersistentBootstrap, **kwargs: Any
    ) -> Conversation:
        external_post_turn.append(kwargs["post_turn_external"])
        return bind(bridge, boot, **kwargs)

    monkeypatch.setattr(SessionBridge, "bind_persistent", observed_bind)

    class Model:
        context_window = 128_000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            step = len(requests)
            requests.append(request)
            yield LLMTextDelta(("desktop prefix", "QQ reply so far", "desktop finish")[step])
            if step < len(entered):
                entered[step].set()
                deadline = time.monotonic() + 5
                while not finish.wait(0.005):
                    assert time.monotonic() < deadline, "current sampling was never steered"
                    assert request.control and request.control.cancel_check
                    request.control.cancel_check()
            yield LLMTurnDone(stop_reason="end_turn")

        def generate(self, request: ModelRequest) -> ModelResponse:
            raise AssertionError("unexpected secondary model")

    settings = BridgeSettings(sessions_dir=tmp_path / "sessions", memory_enabled=False)
    store = JsonlSessionStore(settings.sessions_dir)
    registry = make_default_registry()
    manager = SessionManager(
        store=store,
        llm_client_factory=lambda _: cast(LanguageModel, Model()),
        prompt_builder_factory=lambda p: MarkdownPromptBuilder(persona_id=p),
        context_manager_factory=NaiveContextManager,
        tool_registry=registry,
    )
    session_id = manager.create(persona="default", model="deepseek/deepseek-chat").session_id
    worker = AgentRuntime(conversation_factory=lambda _: cast(Conversation, None))
    runtime = BridgeRuntime(
        settings=settings,
        persistent_store=store,
        transient_store=store,
        persistent_session_manager=manager,
        catalog=PersonaCatalog(),
        tool_registry=registry,
        prompt_builder_factory=lambda p: MarkdownPromptBuilder(persona_id=p),
        default_persona="default",
        default_model="deepseek/deepseek-chat",
        agent_runtime=worker,
    )
    service = SessionRequestService(runtime)
    router = IMRouter(
        SessionBridge(runtime), "default", "deepseek/deepseek-chat", request_service=service
    )
    service.add_output_listener(router.on_runtime_event)
    service.add_terminal_listener(router.on_runtime_terminal)
    terminal = threading.Event()
    service.add_terminal_listener(lambda *_: terminal.set())
    binding = IMStateStore(tmp_path / "im.json").set_binding(
        IMBindingKey("qq", "owner", "c2c", "owner"), session_id
    )

    class Provider:
        type = "qq"
        bind_id = "owner"

        def __init__(self) -> None:
            self.sent: list[OutboundContent] = []

        async def send(self, content: OutboundContent) -> OutboundSendResult:
            self.sent.append(content)
            return OutboundSendResult("delivered", "test-message")

    provider = Provider()

    async def desktop(message_id: str, text: str) -> str:
        result = await asyncio.to_thread(
            service.receive_human,
            boot=PersistentBootstrap(
                thread_id=session_id,
                new_user_input=text,
                default_persona="default",
                default_model="deepseek/deepseek-chat",
            ),
            run_id=message_id + "-run",
            user_event_id=message_id,
        )
        return result.run_id

    worker.start()
    try:
        original_run = await desktop("desk-one", "start on desktop")
        assert await asyncio.to_thread(entered[0].wait, 5)
        qq = InboundEvent(
            event_type="C2C_MESSAGE_CREATE",
            chat_scope="c2c",
            chat_id="owner",
            user_id="owner",
            message_id="platform-one",
            content="narrow to QQ",
            message_type=0,
            timestamp=datetime.now(UTC).isoformat(),
        )
        await router.handle_inbound(
            "qq", qq, provider, session_id=session_id, binding=binding, binding_current=lambda: True
        )
        assert await asyncio.to_thread(entered[1].wait, 5)
        assert await desktop("desk-two", "answer on desktop again") == original_run
        assert await asyncio.to_thread(terminal.wait, 5)
        async with asyncio.timeout(2):
            while not provider.sent:
                await asyncio.sleep(0.005)
        assert [(out.reply_to_message_id, out.text) for out in provider.sent] == [
            ("platform-one", "QQ reply so far")
        ]
        assert len(requests) == 3
        assert external_post_turn == [True]  # One post-turn observation owner across all surfaces.
        assert "narrow to QQ" in str(requests[1].messages)
        assert "answer on desktop again" in str(requests[2].messages)
    finally:
        finish.set()
        worker.stop()
        manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("natural", [True, False])
async def test_qq_receives_command_replies_before_worker_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, natural: bool
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr("agent_bridge.protocols.im.router._STREAM_MENU_DELAY_SECONDS", 0)
    command = WaitingCommand()
    requests: list[ModelRequest] = []
    progress: list[ModelRequest] = []

    class Model:
        context_window = 128_000

        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            trace = request.control.trace_context if request.control else None
            if trace and trace.call_kind == "command_progress":
                progress.append(request)
                yield LLMTextDelta(text=f"answer {len(progress)}")
                yield LLMTurnDone(stop_reason="end_turn")
                return
            requests.append(request)
            if len(requests) == 1:
                yield LLMToolCallDelta(
                    index=0,
                    tool_call_id="download",
                    tool_name="exec_command",
                    args_json_delta='{"cmd":"download"}',
                )
                yield LLMTurnDone(stop_reason="tool_calls")
                return
            assert command.finished.is_set()
            yield LLMTextDelta(text="all done")
            yield LLMTurnDone(stop_reason="end_turn")

    monkeypatch.setattr(test_human_input, "make_default_registry", lambda: ToolRegistry([command]))
    runtime, manager, engine = test_human_input.make_runtime(
        tmp_path, lambda _: cast(LanguageModel, Model())
    )
    manager.create("default", runtime.default_model, session_id="room")
    state = IMStateStore(tmp_path / "bindings.json", session_created_at=manager.reader.created_at)
    target = state.set_binding(IMBindingKey("qq", "bot", "c2c", "chat"), "room")
    inbox = SessionRequestService(runtime)
    style = MagicMock()
    style.enabled.return_value = natural
    style.prepare.return_value = [Bubble("done!", 0, 8)]
    router = IMRouter(
        SessionBridge(runtime),
        "default",
        runtime.default_model,
        reply_style=style,
        reply_db=tmp_path / "replies.db",
        request_service=inbox,
    )
    terminal = threading.Event()
    desktop_answer = threading.Event()

    def observe(sid: str, run: str, event: object) -> None:
        if isinstance(event, CommandProgressReply) and event.reply_to_user_message_id == "back":
            desktop_answer.set()

    inbox.add_output_listener(router.on_runtime_event)
    inbox.add_output_listener(observe)
    inbox.add_terminal_listener(router.on_runtime_terminal)
    inbox.add_terminal_listener(lambda *_: terminal.set())
    sent: asyncio.Queue[OutboundContent] = asyncio.Queue()

    async def send(content: OutboundContent) -> OutboundSendResult:
        sent.put_nowait(content)
        return OutboundSendResult("delivered", f"ack-{content.reply_to_message_id}")

    provider = MagicMock(type="qq", bind_id="bot")
    provider.send = send
    api = AsyncMock()
    api.request.return_value = {"id": "stream"}
    provider.open_text_stream = MagicMock(
        side_effect=lambda ctx: QQC2CStreamSession(api=api, bind_id="bot", context=ctx, msg_seq=1)
    )

    async def desktop(uid: str) -> str:
        result = await asyncio.to_thread(
            inbox.receive_human,
            boot=PersistentBootstrap(
                thread_id="room",
                new_user_input=uid,
                default_persona="default",
                default_model=runtime.default_model,
            ),
            run_id=uid + "-run",
            user_event_id=uid,
        )
        return result.run_id

    async def ask_qq(index: int) -> None:
        uid = f"qq-{index}"
        await router.handle_inbound(
            "qq",
            InboundEvent(
                event_type="C2C_MESSAGE_CREATE",
                chat_id="chat",
                chat_scope="c2c",
                user_id="chat",
                message_id=uid,
                message_type=0,
                content=f"status {index}?",
                timestamp=datetime.now(UTC).isoformat(),
            ),
            provider,
            session_id="room",
            binding=target,
            binding_current=lambda: state.matches_binding(target),
            durable=True,
        )
        reply = await asyncio.wait_for(sent.get(), 6)
        assert (reply.reply_to_message_id, reply.text) == (uid, f"answer {index}")
        assert reply.controls is None and not command.finished.is_set() and not terminal.is_set()
        style.prepare.assert_not_called()
        api.request.assert_not_awaited()

    engine.start()
    try:
        run_id = await desktop("start")
        assert await asyncio.to_thread(command.started.wait, 6)
        await ask_qq(1)
        assert await desktop("back") == run_id
        assert await asyncio.to_thread(desktop_answer.wait, 6)
        await ask_qq(3)
        assert provider.open_text_stream.call_count == (0 if natural else 2)
        command.release.set()
        assert await asyncio.to_thread(terminal.wait, 6)
        async with asyncio.timeout(5):
            while router.pending_for_update():
                await asyncio.sleep(0.01)
        expected = (
            ("status 1?", IM_QQ_SURFACE),
            ("back", DESKTOP_CHAT_SURFACE),
            ("status 3?", IM_QQ_SURFACE),
        )
        for request, (question, surface) in zip(progress, expected, strict=True):
            assert_progress_request(request, question)
            assert request.control and request.control.trace_context
            assert request.control.trace_context.surface == surface
            assert all(
                "<interaction_context>" not in str(msg.get("content"))
                for msg in request.messages
                if msg["role"] == "user"
            )
        assert len(requests) == 2
        (final_tool,) = [msg for msg in requests[-1].messages if msg["role"] == "tool"]
        assert final_tool["tool_call_id"] == "download"
        assert final_tool["content"] == "download finished"
        assert command.calls == ["download"]
        last = sent.get_nowait()
        assert last.reply_to_message_id == "qq-3" and last.controls and sent.empty()
        if natural:
            style.prepare.assert_called_once_with("room", "all done", "status 3?")
            assert last.text == "done!"
            api.request.assert_not_awaited()
        else:
            style.prepare.assert_not_called()
            assert last.text == "操作"
            assert api.request.await_args_list[-1].args[2]["input_state"] == 10
            for frame in api.request.await_args_list:
                assert frame.args[2]["content_raw"] == "all done"
                assert frame.args[2]["msg_id"] == "qq-3"
    finally:
        command.release.set()
        await router.stop_delivery()
        engine.stop()
        manager.close()
