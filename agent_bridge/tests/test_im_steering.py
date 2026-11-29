"""A desktop run changes direction twice through the two real ingress paths."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from agent.runtime import AgentRuntime
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.protocols.im.content import OutboundContent
from agent_bridge.protocols.im.event import InboundEvent
from agent_bridge.protocols.im.provider import OutboundSendResult
from agent_bridge.protocols.im.router import IMRouter
from agent_bridge.protocols.im.state import IMBindingKey, IMStateStore
from agent_bridge.session_bridge import PersistentBootstrap, SessionBridge
from agent_bridge.session_requests import SessionRequestService
from agent_bridge.settings import BridgeSettings

from agent import (
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    SessionManager,
    make_default_registry,
)
from llm_providers import (
    LanguageModel,
    LLMStreamEvent,
    LLMTextDelta,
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
