"""IMRouter 单测(M22.3)。

覆盖 design.md §3.2 + progress.md §M22.3 单测点:

- ``session_id_for`` 稳定输出 + 同 chat_id 同结果
- ``handle_inbound`` 调用 ``session_bridge.bind_persistent`` 时 ``thread_id`` ==
  ``session_id_for(...)``
- mock ``Conversation.stream`` 返回 ``[TextDelta("hello"), TextDelta(" world"),
  TurnDone()]`` → ``send_fn`` 收到 ``OutboundContent.text == "hello world"``
- agent 主链路正常输出声明为 Markdown,channel fallback 仍声明为纯文本
- mock ``Conversation.stream`` 抛错 → ``send_fn`` 收到
  ``OutboundContent.text == FALLBACK_TEXT``
- ``ToolCallRequest`` / ``ToolCallResult`` 不污染 outbound(只 TextDelta 进 buffer)
- ``send_fn`` 收到的 ``chat_id`` / ``chat_scope`` / ``reply_to_message_id`` 跟
  inbound event 一致
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest
from agent.conversation_events import (
    AssistantImage,
    AssistantImageStart,
    AssistantSegmentStarted,
    InputReceived,
)
from agent.session_requests.user_input import InputReceipt
from agent.system_prompt import IM_QQ_SURFACE
from agent_bridge.protocols.im.adapters.qq import QQAdapter
from agent_bridge.protocols.im.adapters.qq_streaming import QQC2CStreamSession
from agent_bridge.protocols.im.content import OutboundContent
from agent_bridge.protocols.im.credentials import ImCredential
from agent_bridge.protocols.im.event import InboundEvent
from agent_bridge.protocols.im.media import InboundMedia
from agent_bridge.protocols.im.provider import OutboundSendResult
from agent_bridge.protocols.im.router import FALLBACK_TEXT, IMRouter, _IMRunCancelled
from agent_bridge.protocols.im.streaming import OutboundStreamContext
from agent_bridge.session_bridge import PersistentBootstrap
from qqbot_agent_sdk.dto import QQMessageType

from agent import (
    AssistantMessageMetadata,
    ContextCompactionStatus,
    TextDelta,
    ToolCallRequest,
    ToolCallResult,
    TurnDone,
)
from llm_providers import LLMTransientProviderError


class StubStreamSession:
    def __init__(self, *, fail_first: bool = False) -> None:
        self.updates: list[str] = []
        self.finishes: list[str] = []
        self.aborts: list[tuple[str, str]] = []
        self._fail_first = fail_first
        self._failed = False

    @property
    def has_started(self) -> bool:
        return bool(self.updates)

    @property
    def is_completed(self) -> bool:
        return bool(self.finishes)

    @property
    def is_failed(self) -> bool:
        return self._failed

    async def update(self, full_text: str) -> None:
        if self._fail_first:
            self._failed = True
            return
        self.updates.append(full_text)

    async def finish(self, full_text: str) -> None:
        self.finishes.append(full_text)

    async def abort(self, full_text: str, reason: str) -> None:
        self.aborts.append((full_text, reason))


class StubStreamingProvider:
    def __init__(self, stream: StubStreamSession | None) -> None:
        self.stream = stream
        self.sent: list[OutboundContent] = []
        self.contexts: list[Any] = []

    async def send(self, content: OutboundContent) -> None:
        self.sent.append(content)

    def open_text_stream(self, context: Any) -> StubStreamSession | None:
        self.contexts.append(context)
        return self.stream


class StubBoundProvider:
    type = "qq"
    bind_id = "BOUND-ACCOUNT"

    def __init__(self) -> None:
        self.sent: list[OutboundContent] = []

    async def send(self, content: OutboundContent) -> None:
        self.sent.append(content)


class ReceiptStreamingProvider:
    type = "qq"
    bind_id = "BOUND-ACCOUNT"

    def __init__(self, responses: list[object]) -> None:
        self.api = AsyncMock()
        self.api.request.side_effect = responses
        self.sent: list[OutboundContent] = []
        self.receipt = OutboundSendResult("delivered", "static-message")
        self.stream: QQC2CStreamSession | None = None

    def open_text_stream(self, context: OutboundStreamContext) -> QQC2CStreamSession:
        self.stream = QQC2CStreamSession(
            api=self.api, bind_id=self.bind_id, context=context, msg_seq=1
        )
        return self.stream

    async def send(self, content: OutboundContent) -> OutboundSendResult:
        self.sent.append(content)
        return self.receipt


# ---------- fixtures ----------


@pytest.fixture
def session_bridge() -> MagicMock:
    """mock SessionBridge;`bind_persistent` 返回 mock Conversation。"""
    return MagicMock()


@pytest.fixture
def router(session_bridge: MagicMock) -> IMRouter:
    return IMRouter(
        session_bridge=session_bridge,
        default_persona="default-persona",
        default_model="default-model",
    )


def _make_event(
    *,
    chat_id: str = "OPENID-USER-A",
    content: str = "你好",
    message_id: str = "MSG-001",
    chat_scope: str = "c2c",
    user_id: str | None = None,
) -> InboundEvent:
    """构造 InboundEvent test fixture(qqbot_agent_sdk dataclass)。"""
    return InboundEvent(
        event_type="C2C_MESSAGE_CREATE",
        chat_id=chat_id,
        user_id=user_id or chat_id,
        chat_scope=chat_scope,
        content=content,
        message_id=message_id,
        timestamp="2026-06-17T10:00:00Z",
        message_type=0,
    )


def _make_conv(events: list[Any] | Exception) -> MagicMock:
    """构造 mock Conversation:``stream(user_input)`` 返回 generator(或抛 exc)。"""
    conv = MagicMock()
    if isinstance(events, Exception):

        def _raise(_user_input: str, **_kwargs: Any) -> Any:
            raise events

        conv.stream.side_effect = _raise
    else:
        conv.stream.return_value = iter(events)
    return conv


@pytest.mark.asyncio
async def test_shared_inbound_routes_only_segments_owned_by_qq(
    session_bridge: MagicMock, tmp_path: Path
) -> None:
    from agent_bridge.protocols.im.reply_segments import platform_message_keys
    from agent_bridge.protocols.im.state import IMBindingKey, IMStateStore

    provider = StubBoundProvider()
    state = IMStateStore(tmp_path / "state.json")
    binding = state.set_binding(IMBindingKey("qq", provider.bind_id, "c2c", "OPENID-USER-A"), "s")
    service = MagicMock()
    router = IMRouter(session_bridge, "persona", "model", request_service=service)
    entries: list[str] = []
    session_bridge.persistent_event.return_value = None

    def receive(**kwargs: Any) -> InputReceipt:
        uid = kwargs["user_event_id"]
        entries.append(uid)
        router.on_runtime_event(
            "s", "r", InputReceived(uid, "r", None, kwargs["boot"].new_user_input)
        )
        return InputReceipt("s", "r", uid, None)

    def output(owner: str, sid: str, surface: str, text: str) -> None:
        router.on_runtime_event(
            "s",
            "r",
            AssistantSegmentStarted(
                sid,
                "r",
                owner,
                surface,
                "qq|BOUND-ACCOUNT|c2c|OPENID-USER-A|s" if surface == "im:qq" else None,
            ),
        )
        router.on_runtime_event(
            "s",
            "r",
            TextDelta(
                text,
                message_id=f"item-{sid}",
                assistant_segment_id=sid,
                reply_to_user_message_id=owner,
            ),
        )

    service.receive_human.side_effect = receive
    output("desktop-initial", "segment-0", "desktop_chat", "desktop private")
    for index in range(3):
        event = _make_event(message_id=f"qq-{index}")
        await router.handle_inbound(
            "qq",
            event,
            provider,
            session_id="s",
            binding=binding,
            binding_current=lambda: state.matches_binding(binding),
            source_message_ids=(("photo", event.message_id) if index == 0 else (event.message_id,)),
        )
        if index != 1:  # Consecutive user corrections need no empty fallback reply.
            output(entries[-1], f"segment-{index + 1}", "im:qq", f"answer-{index}")
    router.on_runtime_event("s", "r", InputReceived("desktop-new", "r", None, "switch here"))
    output("desktop-new", "segment-4", "desktop_chat", "desktop only")
    router.on_runtime_terminal("s", "r", "completed")
    async with asyncio.timeout(2):
        while len(provider.sent) < 2:
            await asyncio.sleep(0.001)
    assert [(x.reply_to_message_id, x.text) for x in provider.sent] == [
        ("qq-0", "answer-0"),
        ("qq-2", "answer-2"),
    ]
    assert service.receive_human.call_args_list[0].kwargs["source"][
        "platform_message_keys"
    ] == list(platform_message_keys(binding, ("photo", "qq-0")))
    assert len(set(entries)) == 3
    session_bridge.bind_persistent.assert_not_called()
    session_bridge.assistant_events_after.assert_not_called()


# ---------- session_id_for ----------


def test_session_id_for_stable_output(router: IMRouter) -> None:
    """同 (im_type, chat_id) 同结果。"""
    ev = _make_event(chat_id="OPENID-A")
    assert router.session_id_for("qq", ev) == "im:qq:OPENID-A"
    # 同入参再算一次还应一样
    assert router.session_id_for("qq", ev) == "im:qq:OPENID-A"


def test_im_sources_are_readable_and_unsafe_links_unavailable(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    session_bridge.bind_persistent.return_value = _make_conv(
        [
            TextDelta("Answer", message_id="a"),
            AssistantMessageMetadata(
                "a",
                [
                    {
                        "annotations": [
                            {
                                "type": "url_citation",
                                "title": "Source",
                                "url": "https://example.com",
                            },
                            {
                                "type": "file_citation",
                                "filename": "notes.txt",
                                "file_id": "private-id",
                            },
                            {
                                "type": "url_citation",
                                "title": "Blocked",
                                "url": "javascript:alert(1)",
                            },
                        ]
                    }
                ],
            ),
            TurnDone(),
        ]
    )
    boot = PersistentBootstrap(
        thread_id="im:qq:fixture",
        new_user_input="hi",
        default_persona="default-persona",
        default_model="default-model",
    )
    result = router._run_turn_sync(boot)
    assert "Source: https://example.com" in str(result)
    assert "notes.txt（当前无法打开）" in str(result)
    assert "javascript:" not in str(result) and "private-id" not in str(result)


def test_session_id_for_different_chat_id_different(router: IMRouter) -> None:
    a = _make_event(chat_id="OPENID-A")
    b = _make_event(chat_id="OPENID-B")
    assert router.session_id_for("qq", a) != router.session_id_for("qq", b)


def test_session_id_for_different_im_type_different(router: IMRouter) -> None:
    ev = _make_event(chat_id="OPENID-X")
    assert router.session_id_for("qq", ev) != router.session_id_for("feishu", ev)


# ---------- handle_inbound 调用 bind_persistent ----------


@pytest.mark.asyncio
async def test_handle_inbound_passes_session_id_to_bind_persistent(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    """``thread_id`` == ``session_id_for(im_type, event)``。"""
    session_bridge.bind_persistent.return_value = _make_conv([TurnDone()])
    ev = _make_event(chat_id="OPENID-XYZ", content="hi")

    captured: list[OutboundContent] = []

    async def send(c: OutboundContent) -> None:
        captured.append(c)

    await router.handle_inbound("qq", ev, send)

    session_bridge.bind_persistent.assert_called_once()
    boot = session_bridge.bind_persistent.call_args.args[0]
    assert boot.thread_id == "im:qq:OPENID-XYZ"
    assert boot.new_user_input == "hi"
    assert boot.default_persona == "default-persona"
    assert boot.default_model == "default-model"


@pytest.mark.asyncio
async def test_natural_reply_rewrites_only_final_and_sends_independent_bubbles(
    session_bridge: MagicMock,
) -> None:
    from agent_bridge.protocols.im.reply_style import IMReplyStyle

    from llm_providers import ModelResponse

    model = MagicMock()
    model.generate.return_value = ModelResponse(
        '[{"source":"刚找到视频。","bubbles":["我找到视频啦。"]},{"source":"还没验证。","bubbles":["还没验证哦。"]}]'
    )
    style = IMReplyStyle(lambda: True, lambda _: model, lambda: "自然简洁")
    router = IMRouter(session_bridge, "persona", "model", reply_style=style)
    session_bridge.bind_persistent.return_value = _make_conv(
        [
            TextDelta("去查查看", phase="commentary"),
            TextDelta("刚找到视频。还没验证。", phase="final_answer"),
            TurnDone(),
        ]
    )
    final = SimpleNamespace(
        uuid="final", payload={"phase": "final_answer", "content": "刚找到视频。还没验证。"}
    )
    session_bridge.assistant_events_after.return_value = (
        SimpleNamespace(uuid="progress", payload={"phase": "commentary", "content": "去查查看"}),
        final,
    )
    session_bridge.assistant_event_after.return_value = final
    provider = ReceiptStreamingProvider([])
    await router.handle_inbound("qq", _make_event(), provider)
    model.generate.assert_called_once()
    assert "去查查看" not in str(model.generate.call_args.args[0].messages)
    assert [part.text for part in provider.sent] == ["我找到视频啦。", "还没验证哦。"]
    assert provider.stream is None
    assert provider.sent[0].controls is None and provider.sent[-1].controls is not None


# ---------- 文本聚合 ----------


@pytest.mark.asyncio
async def test_image_barrier_keeps_order_and_durable_receipts(
    router: IMRouter,
    session_bridge: MagicMock,
    tmp_path: Path,
) -> None:
    session_bridge.bind_persistent.return_value = _make_conv(
        [
            TextDelta("before", message_id="before", item_index=0),
            AssistantImageStart("image", 1),
            AssistantImage("image", 1, ()),
            TextDelta("after", message_id="after", item_index=2),
            TurnDone(),
        ]
    )
    session_bridge.assistant_events_after.return_value = (
        SimpleNamespace(uuid="image", payload={"generated_image": {}, "item_index": 1}),
        SimpleNamespace(uuid="before", payload={"content": "before", "item_index": 0}),
        SimpleNamespace(uuid="after", payload={"content": "after", "item_index": 2}),
    )
    session_bridge.generated_image_path.return_value = (tmp_path / "image.png", "image.png")
    provider = ReceiptStreamingProvider([{"id": "prefix"}] * 10)
    await router.handle_inbound("qq", _make_event(), provider)
    assert provider.stream is not None
    assert provider.stream.delivery_state().accepted_text == "before"
    assert len(provider.sent) == 2
    assert provider.sent[0].image is not None and provider.sent[1].text == "after"
    receipts = session_bridge.record_image_delivery.call_args_list
    assert [call.kwargs["outcome"] for call in receipts] == ["delivered"] * 3
    assert [call.kwargs["source"] for call in receipts] == ["before", "image", "after"]
    session_bridge.bind_persistent.return_value.stream.assert_called_once()


@pytest.mark.asyncio
async def test_text_delta_aggregation(router: IMRouter, session_bridge: MagicMock) -> None:
    """``[TextDelta("hello"), TextDelta(" world"), TurnDone()]`` → "hello world"。"""
    session_bridge.bind_persistent.return_value = _make_conv(
        [TextDelta(text="hello"), TextDelta(text=" world"), TurnDone()]
    )

    captured: list[OutboundContent] = []

    async def send(c: OutboundContent) -> None:
        captured.append(c)

    await router.handle_inbound("qq", _make_event(), send)

    assert len(captured) == 1
    assert captured[0].text == "hello world"
    assert captured[0].text_format == "markdown"
    session_bridge.bind_persistent.return_value.stream.assert_called_once_with(
        "你好",
        attachments=[],
        references=[],
        user_event_id=ANY,
        channel="text",
        turn_context=None,
        surface=IM_QQ_SURFACE,
        interaction_destination_id=None,
    )


@pytest.mark.asyncio
async def test_bound_provider_freezes_exact_im_destination_for_agent_tools(
    router: IMRouter,
    session_bridge: MagicMock,
) -> None:
    conv = _make_conv([TextDelta(text="请回电脑端授权。"), TurnDone()])
    session_bridge.bind_persistent.return_value = conv
    provider = StubBoundProvider()
    event = _make_event(chat_id="OPENID-USER-A", chat_scope="c2c")

    await router.handle_inbound("qq", event, provider)

    conv.stream.assert_called_once_with(
        "你好",
        attachments=[],
        references=[],
        user_event_id=ANY,
        channel="text",
        turn_context=None,
        surface=IM_QQ_SURFACE,
        interaction_destination_id=("qq|BOUND-ACCOUNT|c2c|OPENID-USER-A|im:qq:OPENID-USER-A"),
    )
    assert provider.sent[0].text == "请回电脑端授权。"


@pytest.mark.asyncio
async def test_media_boundary_is_given_to_model_and_prefixed_for_user(
    router: IMRouter,
    session_bridge: MagicMock,
) -> None:
    conv = _make_conv([TextDelta(text="先回答你的文字。"), TurnDone()])
    session_bridge.bind_persistent.return_value = conv
    media = (
        InboundMedia(
            source="im_attachment",
            kind="animated_image",
            fidelity="unsupported",
            reason="media_gif_unsupported",
            display_name="sticker.gif",
        ),
    )
    captured: list[OutboundContent] = []

    async def send(content: OutboundContent) -> None:
        captured.append(content)

    await router.handle_inbound(
        "qq",
        _make_event(content="先看文字"),
        send,
        media=media,
    )

    assert captured[0].text.startswith("（你发的 GIF 我暂时看不了")
    assert captured[0].text.endswith("先回答你的文字。")
    turn_context = conv.stream.call_args.kwargs["turn_context"]
    assert '"fidelity": "unsupported"' in turn_context
    assert "不得声称看到了未提供的图像" in turn_context


@pytest.mark.asyncio
async def test_text_aggregated_until_generator_exhausts(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    """不在 TurnDone 处 break,让 generator 自然耗尽。

    设计约定:跟 ag_ui/openai encoder 同款,for ev in stream 不 break — 否则
    Conversation.stream 的 finally 会把 GeneratorExit 误判为业务中断,落一份
    partial=True 的 assistant_event,LLM 下一轮自洽地把回复说两遍(issue 由
    022 真跑发现并已修)。
    """
    exhausted = False
    closed_early = False

    def stream(_user_input: str, **kwargs: Any) -> Any:
        nonlocal exhausted, closed_early
        try:
            yield TextDelta(text="part1 ")
            yield TextDelta(text="part2")
            yield TurnDone()
        except GeneratorExit:
            closed_early = True
            raise
        else:
            exhausted = True

    conv = MagicMock()
    conv.stream.side_effect = stream
    session_bridge.bind_persistent.return_value = conv

    captured: list[OutboundContent] = []

    async def send(c: OutboundContent) -> None:
        captured.append(c)

    await router.handle_inbound("qq", _make_event(), send)
    assert captured[0].text == "part1 part2"
    assert exhausted is True
    assert closed_early is False


# ---------- 异常兜底 ----------


def test_fallback_text_is_plain_without_robot_emoji() -> None:
    assert FALLBACK_TEXT == "这轮回答中断了，没有生成完整回复。请稍后重试。"


@pytest.mark.asyncio
async def test_stream_exception_falls_back(router: IMRouter, session_bridge: MagicMock) -> None:
    """``Conversation.stream`` 抛错 → 持久化失败状态并回 ``FALLBACK_TEXT``。"""
    conv = _make_conv(RuntimeError("LLM broke"))
    session_bridge.bind_persistent.return_value = conv

    captured: list[OutboundContent] = []

    async def send(c: OutboundContent) -> None:
        captured.append(c)

    await router.handle_inbound("qq", _make_event(), send)
    assert captured[0].text == FALLBACK_TEXT
    assert captured[0].text_format == "plain_text"
    conv.append_run_error_event.assert_called_once_with(
        code="internal_error",
        message="这轮回答中断了，没有生成完整回复。请稍后重试。",
        recoverable=False,
        source="im",
        run_id=None,
        sanitize_failed_model_call=False,
        reason=None,
        recovery_action=None,
    )


@pytest.mark.asyncio
async def test_engine_overload_uses_specific_fallback(
    router: IMRouter,
    session_bridge: MagicMock,
) -> None:
    conv = _make_conv(
        LLMTransientProviderError(
            "provider busy",
            provider_error_type="engine_overloaded_error",
            status_code=429,
            provider_request_id="request-overload-1",
        )
    )
    session_bridge.bind_persistent.return_value = conv
    captured: list[OutboundContent] = []

    async def send(content: OutboundContent) -> None:
        captured.append(content)

    await router.handle_inbound("qq", _make_event(), send)

    expected = "模型服务暂时过载，这次没能生成回答。稍后再试一下。"
    assert captured[0].text == expected
    assert captured[0].text_format == "plain_text"
    conv.append_run_error_event.assert_called_once_with(
        code="upstream_transient",
        message=expected,
        recoverable=True,
        source="im",
        run_id=None,
        sanitize_failed_model_call=False,
        reason=None,
        recovery_action=None,
    )


@pytest.mark.asyncio
async def test_unregistered_adapter_mapping_fails_before_llm(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    captured: list[OutboundContent] = []

    async def send(content: OutboundContent) -> None:
        captured.append(content)

    await router.handle_inbound("test-im", _make_event(), send)

    session_bridge.bind_persistent.assert_not_called()
    assert captured[0].text == FALLBACK_TEXT
    assert captured[0].text_format == "plain_text"


@pytest.mark.asyncio
async def test_bind_persistent_exception_falls_back(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    """``SessionBridge.bind_persistent`` 抛错也走 fallback。"""
    session_bridge.bind_persistent.side_effect = RuntimeError("session corrupt")

    captured: list[OutboundContent] = []

    async def send(c: OutboundContent) -> None:
        captured.append(c)

    await router.handle_inbound("qq", _make_event(), send)
    assert captured[0].text == FALLBACK_TEXT
    assert captured[0].text_format == "plain_text"


@pytest.mark.asyncio
async def test_empty_output_falls_back(router: IMRouter, session_bridge: MagicMock) -> None:
    """LLM 跑通但一字未输出 → 回 ``FALLBACK_TEXT`` 而非空字符串。"""
    session_bridge.bind_persistent.return_value = _make_conv([TurnDone()])

    captured: list[OutboundContent] = []

    async def send(c: OutboundContent) -> None:
        captured.append(c)

    await router.handle_inbound("qq", _make_event(), send)
    assert captured[0].text == FALLBACK_TEXT
    assert captured[0].text_format == "plain_text"


# ---------- ToolCall* 不污染 outbound，但保留文本边界 ----------


@pytest.mark.asyncio
async def test_tool_call_events_not_in_outbound(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    """工具载荷不进入 buffer，工具前后的 assistant 文本保留段落边界。"""
    session_bridge.bind_persistent.return_value = _make_conv(
        [
            TextDelta(text="thinking..."),
            ToolCallRequest(tool_call_id="call-1", tool_name="web_search", args={"q": "天气"}),
            ToolCallResult(tool_call_id="call-1", tool_name="web_search", text="晴天 28°C"),
            TextDelta(text="今天是晴天 28°C"),
            TurnDone(),
        ]
    )

    captured: list[OutboundContent] = []

    async def send(c: OutboundContent) -> None:
        captured.append(c)

    await router.handle_inbound("qq", _make_event(), send)
    # 只 TextDelta 进 buffer,tool 文本(``晴天 28°C`` 在 ToolCallResult.text)不进
    assert captured[0].text == "thinking...\n\n今天是晴天 28°C"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["host_process_start", "exec_command", "session_files"])
async def test_workspace_guidance_is_once_per_im_reply_without_private_fields(
    router: IMRouter, session_bridge: MagicMock, tool: str
) -> None:
    code = (
        "session_workspace_access_denied_recoverable"
        if tool == "session_files"
        else "session_workspace_usage_unavailable"
    )
    result = ToolCallResult(
        tool_name=tool,
        is_error=True,
        error_code=code,
        text=json.dumps(
            {
                "error": code,
                "process_status": "not_started",
                "workspace": {
                    "reason": "access_denied",
                    "recovery_state": "requires_confirmation",
                    "relative_path": "PRIVATE",
                },
            }
        ),
    )
    session_bridge.bind_persistent.return_value = _make_conv(
        [result, result, TextDelta(text="请检查目录。"), TurnDone()]
    )
    provider = StubBoundProvider()
    await router.handle_inbound("qq", _make_event(), provider)
    (item,) = provider.sent
    assert item.text.startswith("请检查目录。")
    assert item.text.count("设置 → 系统权限 → 会话工作区") == 1
    assert "PRIVATE" not in item.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_segment", ["desktop-segment", "im-segment"])
async def test_shared_im_workspace_notice_is_bound_to_current_segment(
    session_bridge: MagicMock, tmp_path: Path, failed_segment: str
) -> None:
    from agent_bridge.protocols.im.state import IMBindingKey, IMStateStore

    state = IMStateStore(tmp_path / "state.json")
    provider = StubBoundProvider()
    binding = state.set_binding(IMBindingKey("qq", provider.bind_id, "c2c", "OPENID-USER-A"), "s")
    requests = MagicMock()
    router = IMRouter(session_bridge, "persona", "model", request_service=requests)
    session_bridge.persistent_event.return_value = None

    def receive(**kwargs: Any) -> InputReceipt:
        owner = kwargs["user_event_id"]
        router.on_runtime_event("s", "r", InputReceived(owner, "r", None, "input"))
        router.on_runtime_event(
            "s",
            "r",
            AssistantSegmentStarted(
                "im-segment", "r", owner, "im:qq", "qq|BOUND-ACCOUNT|c2c|OPENID-USER-A|s"
            ),
        )
        router.on_runtime_event(
            "s",
            "r",
            ToolCallResult(
                assistant_segment_id=failed_segment,
                tool_name="host_process_start",
                is_error=True,
                error_code="session_workspace_usage_unavailable",
                text=json.dumps(
                    {
                        "error": "session_workspace_usage_unavailable",
                        "process_status": "not_started",
                        "workspace": {
                            "reason": "access_denied",
                            "recovery_state": "requires_confirmation",
                        },
                    }
                ),
            ),
        )
        router.on_runtime_event(
            "s",
            "r",
            TextDelta(
                "回复正文", assistant_segment_id="im-segment", reply_to_user_message_id=owner
            ),
        )
        return InputReceipt("s", "r", owner, None)

    requests.receive_human.side_effect = receive
    await router.handle_inbound(
        "qq",
        _make_event(),
        provider,
        session_id="s",
        binding=binding,
        binding_current=lambda: state.matches_binding(binding),
    )
    router.on_runtime_terminal("s", "r", "completed")
    async with asyncio.timeout(2):
        while not provider.sent:
            await asyncio.sleep(0.001)
    (outbound,) = provider.sent
    assert outbound.text.startswith("回复正文")
    assert outbound.text.count("设置 → 系统权限 → 会话工作区") == int(
        failed_segment == "im-segment"
    )
    session_bridge.bind_persistent.assert_not_called()


@pytest.mark.asyncio
async def test_tool_boundary_reuses_existing_newlines(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    session_bridge.bind_persistent.return_value = _make_conv(
        [
            TextDelta(text="正在处理\n"),
            ToolCallRequest(tool_call_id="call-1", tool_name="todo_manage", args={}),
            ToolCallResult(tool_call_id="call-1", tool_name="todo_manage", text="ok"),
            TextDelta(text="\n已完成"),
            TurnDone(),
        ]
    )

    captured: list[OutboundContent] = []

    async def send(content: OutboundContent) -> None:
        captured.append(content)

    await router.handle_inbound("qq", _make_event(), send)

    assert captured[0].text == "正在处理\n\n已完成"


@pytest.mark.asyncio
async def test_native_stream_includes_tool_boundary_in_updates_and_finish(
    router: IMRouter, session_bridge: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_bridge.bind_persistent.return_value = _make_conv(
        [
            TextDelta(text="好，添加一条 todo。"),
            ToolCallRequest(tool_call_id="call-1", tool_name="todo_manage", args={}),
            ToolCallResult(tool_call_id="call-1", tool_name="todo_manage", text="ok"),
            TextDelta(text="搞定了。"),
            TurnDone(),
        ]
    )
    stream = StubStreamSession()
    provider = StubStreamingProvider(stream)

    async def no_delay(_delay: float) -> None:
        return None

    monkeypatch.setattr("agent_bridge.protocols.im.router.asyncio.sleep", no_delay)

    await router.handle_inbound("qq", _make_event(), provider)

    expected = "好，添加一条 todo。\n\n搞定了。"
    assert stream.updates[-1] == expected
    assert stream.finishes == [expected]


# ---------- outbound 字段从 inbound 映射 ----------


@pytest.mark.asyncio
async def test_outbound_chat_fields_match_inbound(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    """``OutboundContent`` 的 ``chat_id`` / ``chat_scope`` /
    ``reply_to_message_id`` 跟 inbound event 一致。"""
    session_bridge.bind_persistent.return_value = _make_conv([TextDelta(text="ok"), TurnDone()])
    ev = _make_event(
        chat_id="OPENID-DEST",
        message_id="MSG-INBOUND-123",
        chat_scope="c2c",
    )

    captured: list[OutboundContent] = []

    async def send(c: OutboundContent) -> None:
        captured.append(c)

    await router.handle_inbound("qq", ev, send)
    assert captured[0].chat_id == "OPENID-DEST"
    assert captured[0].chat_scope == "c2c"
    assert captured[0].reply_to_message_id == "MSG-INBOUND-123"


# ---------- send 抛错不被吞 ----------


@pytest.mark.asyncio
async def test_send_callback_exception_propagates(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    """``send_fn`` 抛错应该向上抛(adapter 层处理),不应该被 Router 吞掉。

    理由:``send_fn`` 失败语义 = "回写 QQ 平台失败",这是 adapter 的责任域,
    Router 吞了会让 adapter 不知道 send 失败,无法记 status。
    """
    session_bridge.bind_persistent.return_value = _make_conv([TextDelta(text="hi"), TurnDone()])

    async def send_fail(_c: OutboundContent) -> None:
        raise ConnectionError("network down")

    with pytest.raises(ConnectionError, match="network down"):
        await router.handle_inbound("qq", _make_event(), send_fail)


# ---------- native stream routing ----------


def immutable_stream_error() -> RuntimeError:
    return RuntimeError(
        "QQ Bot API error [404] /v2/users/user/stream_messages: 已经提交的消息内容不可修改"
    )


@pytest.mark.asyncio
async def test_qq_compaction_progress_does_not_block_full_answer_recovery(
    router: IMRouter,
    session_bridge: MagicMock,
) -> None:
    session_bridge.bind_persistent.return_value = _make_conv(
        [
            ContextCompactionStatus(activity_id="a", phase="started"),
            ContextCompactionStatus(activity_id="a", phase="completed"),
            TextDelta(text="完整回答"),
            TurnDone(),
        ]
    )
    provider = ReceiptStreamingProvider([immutable_stream_error()])
    await router.handle_inbound("qq", _make_event(), provider)
    assert [item.text for item in provider.sent] == [
        "正在整理较长对话，稍后继续回复。",
        "完整回答",
    ]
    assert provider.api.request.await_count == 1
    assert provider.api.request.await_args.args[2]["content_raw"] == "完整回答"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        immutable_stream_error(),
        RuntimeError(
            "QQ Bot API error [400] /v2/users/user/stream_messages: 流式消息已经结束，不能继续发送"
        ),
        RuntimeError(
            "QQ Bot API error [400] /v2/users/user/stream_messages: 同一流式消息发送超过时间限制"
        ),
        TimeoutError("timeout"),
    ],
)
@pytest.mark.parametrize("receipt_outcome", ["delivered", "failed", "unknown"])
async def test_qq_partial_answer_recovery_uses_confirmed_prefix_once(
    router: IMRouter,
    session_bridge: MagicMock,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
    receipt_outcome: str,
) -> None:
    import logging

    first_sent = threading.Event()
    provider = ReceiptStreamingProvider([])
    aliases = MagicMock()
    router._reference_aliases = aliases
    session_bridge.assistant_event_after.return_value = SimpleNamespace(uuid="assistant-event")

    async def request(_method: str, _path: str, payload: dict[str, object]) -> dict[str, str]:
        if payload["index"] == 0:
            first_sent.set()
            return {"id": "native-message"}
        raise failure

    provider.api.request.side_effect = request
    provider.receipt = OutboundSendResult(cast(Any, receipt_outcome), "recovery-message")

    def generate(_text: str, **_kwargs: Any) -> Any:
        yield TextDelta(text="已收到😀")
        assert first_sent.wait(timeout=3)
        yield TextDelta(text="剩余回答")
        yield TurnDone()

    session_bridge.bind_persistent.return_value.stream.side_effect = generate
    with caplog.at_level(logging.INFO):
        await router.handle_inbound("qq", _make_event(), provider)
    assert provider.api.request.await_count == 2
    assert provider.sent[0].text == "接上条：\n剩余回答"
    assert provider.sent[0].text_format == "plain_text"
    assert sum("剩余回答" in item.text for item in provider.sent) == 1
    assert len(provider.sent) == (1 if receipt_outcome == "delivered" else 2)
    assert f"outcome={receipt_outcome}" in caplog.text
    if isinstance(failure, TimeoutError):
        assert "duplicate_risk=True" in caplog.text
    registered = [call.kwargs["message_aliases"] for call in aliases.put.call_args_list]
    assert registered == (
        [["native-message"], ["recovery-message"]]
        if receipt_outcome == "delivered"
        else [["native-message"]]
    )


@pytest.mark.asyncio
async def test_qq_full_body_accepted_but_done_rejected_does_not_resend(
    router: IMRouter,
    session_bridge: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.protocols.im.router._STREAM_MENU_DELAY_SECONDS", 0)
    session_bridge.bind_persistent.return_value = _make_conv([TextDelta(text="全文"), TurnDone()])
    provider = ReceiptStreamingProvider([{"id": "native-message"}, immutable_stream_error()])
    await router.handle_inbound("qq", _make_event(), provider)
    assert all(item.text != "全文" for item in provider.sent)
    assert provider.api.request.await_count == 2


@pytest.mark.asyncio
async def test_qq_permission_failure_does_not_send_new_body_or_notice(
    router: IMRouter,
    session_bridge: MagicMock,
) -> None:
    session_bridge.bind_persistent.return_value = _make_conv([TextDelta(text="回答"), TurnDone()])
    provider = ReceiptStreamingProvider(
        [RuntimeError("QQ Bot API error [403] /v2/users/user/stream_messages: forbidden")]
    )
    await router.handle_inbound("qq", _make_event(), provider)
    assert provider.sent == []
    assert provider.api.request.await_count == 1


@pytest.mark.asyncio
async def test_qq_cancel_does_not_flush_queued_normal_body(
    router: IMRouter,
    session_bridge: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from agent_bridge.protocols.im import router as router_module

    in_flight = threading.Event()
    release_receipt = asyncio.Event()
    original_finish = router_module._finish_relay

    async def finish_after_cancel(*args: Any) -> str:
        release_receipt.set()
        return await original_finish(*args)

    monkeypatch.setattr(router_module, "_finish_relay", finish_after_cancel)

    def generate(_text: str, **_kwargs: Any) -> Any:
        yield TextDelta(text="已发出正文")
        assert in_flight.wait(timeout=3)
        yield TextDelta(text="不可发送的尾部")
        raise _IMRunCancelled()

    session_bridge.bind_persistent.return_value.stream.side_effect = generate
    provider = ReceiptStreamingProvider([])

    async def request(_method: str, _path: str, payload: dict[str, object]) -> dict[str, str]:
        if payload["index"] == 0:
            in_flight.set()
            await asyncio.wait_for(release_receipt.wait(), timeout=3)
        return {"id": "native-message"}

    provider.api.request.side_effect = request
    await router.handle_inbound("qq", _make_event(), provider)
    assert provider.api.request.await_count == 2
    final_payload = provider.api.request.await_args_list[-1].args[2]
    assert final_payload["content_raw"] == "已发出正文\n\n本轮已取消。"
    assert final_payload["input_state"] == 10
    assert provider.sent == []


@pytest.mark.asyncio
async def test_qq_outbound_alias_failure_does_not_break_delivery(
    router: IMRouter,
    session_bridge: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.protocols.im.router._STREAM_MENU_DELAY_SECONDS", 0)
    session_bridge.bind_persistent.return_value = _make_conv([TextDelta(text="回答"), TurnDone()])
    provider = ReceiptStreamingProvider([{"id": "native-message"}, {"id": "native-message"}])
    aliases = MagicMock()
    aliases.put.side_effect = OSError("disk full")
    router._reference_aliases = aliases
    monkeypatch.setattr(router, "_register_user_alias", lambda *_args, **_kwargs: None)
    await router.handle_inbound("qq", _make_event(), provider)
    assert provider.stream is not None and provider.stream.is_completed
    aliases.put.assert_called_once()


@pytest.mark.asyncio
async def test_qq_native_stream_sends_body_once_then_markdown_menu(
    router: IMRouter,
    session_bridge: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    session_bridge.bind_persistent.return_value = _make_conv(
        [TextDelta(text="hello"), TextDelta(text=" world"), TurnDone()]
    )
    provider = QQAdapter(
        cred=ImCredential(
            im_type="qq",
            bind_id="OPENID-USER-A",
            app_id="APPID-1",
            client_secret="test-secret",
            user_openid="OPENID-USER-A",
        ),
        resume_base_dir=tmp_path / "im_resume",
    )
    api = MagicMock()
    api.request = AsyncMock(return_value={"id": "native-message"})
    api.post_c2c_message = AsyncMock(return_value={"id": "menu-message"})
    provider._api = api
    send = AsyncMock(wraps=provider.send)
    monkeypatch.setattr(provider, "send", send)
    monkeypatch.setattr("agent_bridge.protocols.im.router._STREAM_MENU_DELAY_SECONDS", 0)

    await router.handle_inbound("qq", _make_event(), provider)

    final_stream_payload = api.request.await_args_list[-1].args[2]
    assert final_stream_payload["content_raw"] == "hello world"
    assert final_stream_payload["input_state"] == 10
    send.assert_awaited_once()
    assert send.await_args is not None
    menu = send.await_args.args[0]
    assert menu.text == "操作"
    assert menu.text_format == "markdown"
    assert menu.controls is not None
    assert menu.controls.rows[0][0].label == "☰ 菜单"
    api.post_c2c_message.assert_awaited_once()
    message = api.post_c2c_message.await_args.args[1]
    assert message.msg_type == QQMessageType.MARKDOWN
    assert message.markdown is not None
    assert message.markdown.content == "操作"
    keyboard = api.post_c2c_message.await_args.kwargs["keyboard"]
    assert keyboard is not None
    buttons = keyboard.to_dict()["content"]["rows"][0]["buttons"]
    assert buttons[0]["render_data"]["label"] == "☰ 菜单"
    assert buttons[0]["action"]["data"] == menu.controls.rows[0][0].payload


@pytest.mark.asyncio
async def test_native_stream_sends_body_once_then_separate_menu(
    router: IMRouter, session_bridge: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_bridge.bind_persistent.return_value = _make_conv(
        [TextDelta(text="hello"), TextDelta(text=" world"), TurnDone()]
    )
    stream = StubStreamSession()
    provider = StubStreamingProvider(stream)
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr("agent_bridge.protocols.im.router.asyncio.sleep", fake_sleep)

    await router.handle_inbound("qq", _make_event(), provider)

    assert stream.updates
    assert stream.updates[-1] == "hello world"
    assert stream.finishes == ["hello world"]
    assert [item.text for item in provider.sent] == ["操作"]
    assert provider.sent[0].text_format == "markdown"
    assert provider.sent[0].controls is not None
    assert all(item.text != "hello world" for item in provider.sent)
    assert sleep_delays[-1] == pytest.approx(0.8)
    assert provider.contexts[0].session_id == "im:qq:OPENID-USER-A"
    assert isinstance(provider.contexts[0].latency_started_ms, int)


@pytest.mark.asyncio
async def test_native_stream_separates_compaction_progress_from_answer(
    router: IMRouter, session_bridge: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_bridge.bind_persistent.return_value = _make_conv(
        [
            ContextCompactionStatus(activity_id="activity-1", phase="started"),
            ContextCompactionStatus(activity_id="activity-1", phase="completed"),
            TextDelta(text="最终回答"),
            TurnDone(),
        ]
    )
    stream = StubStreamSession()
    provider = StubStreamingProvider(stream)

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("agent_bridge.protocols.im.router.asyncio.sleep", fake_sleep)

    await router.handle_inbound("qq", _make_event(), provider)

    assert stream.updates == ["最终回答"]
    assert stream.finishes == ["最终回答"]
    assert provider.sent[0].text == "正在整理较长对话，稍后继续回复。"
    assert all(item.text != "最终回答" for item in provider.sent)


@pytest.mark.asyncio
async def test_native_stream_first_failure_falls_back_to_static_body(
    router: IMRouter, session_bridge: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_bridge.bind_persistent.return_value = _make_conv(
        [TextDelta(text="complete answer"), TurnDone()]
    )
    stream = StubStreamSession(fail_first=True)
    provider = StubStreamingProvider(stream)
    sleep_delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    monkeypatch.setattr("agent_bridge.protocols.im.router.asyncio.sleep", fake_sleep)

    await router.handle_inbound("qq", _make_event(), provider)

    assert stream.has_started is False
    assert stream.finishes == []
    assert [item.text for item in provider.sent] == ["complete answer"]
    assert provider.sent[0].controls is not None
    assert 0.8 not in sleep_delays


@pytest.mark.asyncio
async def test_native_stream_agent_error_aborts_partial_without_static_duplicate(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    def stream(_user_input: str, **_kwargs: Any) -> Any:
        yield TextDelta(text="partial answer")
        raise RuntimeError("agent failed")

    conv = MagicMock()
    conv.stream.side_effect = stream
    session_bridge.bind_persistent.return_value = conv
    stream_session = StubStreamSession()
    provider = StubStreamingProvider(stream_session)

    await router.handle_inbound("qq", _make_event(), provider)

    assert stream_session.has_started is True
    assert len(stream_session.aborts) == 1
    assert stream_session.aborts[0][0].startswith("partial answer")
    assert "回复生成中断" in stream_session.aborts[0][0]
    assert provider.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_id",
    ("kimi/kimi-k2.7-code", "deepseek/deepseek-flash"),
)
async def test_inbound_attachments_allow_text_output_streaming(
    router: IMRouter,
    session_bridge: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    model_id: str,
) -> None:
    from agent.attachments import AttachmentRef

    router._session_files_available = lambda: True
    session_bridge.persistent_model.return_value = model_id
    session_bridge.bind_persistent.return_value = _make_conv(
        [TextDelta(text="attachment answer"), TurnDone()]
    )
    stream = StubStreamSession()
    provider = StubStreamingProvider(stream)
    attachment = AttachmentRef(
        asset_id="asset-1",
        kind="image",
        media_type="image/png",
        display_name="a.png",
        size_bytes=10,
        sha256="0" * 64,
    )

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("agent_bridge.protocols.im.router.asyncio.sleep", fake_sleep)

    await router.handle_inbound("qq", _make_event(), provider, attachments=(attachment,))

    assert len(provider.contexts) == 1
    assert stream.updates[-1] == "attachment answer"
    assert stream.finishes == ["attachment answer"]
    assert [item.text for item in provider.sent] == ["操作"]


@pytest.mark.asyncio
async def test_unavailable_file_processing_does_not_open_stream(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    from agent.attachments import AttachmentRef

    session_bridge.persistent_model.return_value = "deepseek/deepseek-v4-pro"
    provider = StubStreamingProvider(StubStreamSession())
    attachment = AttachmentRef(
        asset_id="asset-unsupported",
        kind="image",
        media_type="image/png",
        display_name="a.png",
        size_bytes=10,
        sha256="0" * 64,
    )

    await router.handle_inbound("qq", _make_event(), provider, attachments=(attachment,))

    assert provider.contexts == []
    assert "文件处理能力不可用" in provider.sent[0].text


@pytest.mark.asyncio
async def test_deepseek_vision_rejects_oversized_inbound_image_before_stream(
    router: IMRouter, session_bridge: MagicMock
) -> None:
    from agent.attachments import AttachmentRef

    router._session_files_available = lambda: True
    session_bridge.persistent_model.return_value = "deepseek/deepseek-flash"
    provider = StubStreamingProvider(StubStreamSession())
    attachment = AttachmentRef(
        asset_id="asset-oversized",
        kind="image",
        media_type="image/png",
        display_name="large.png",
        size_bytes=100 * 1024 * 1024 + 1,
        sha256="0" * 64,
    )

    await router.handle_inbound("qq", _make_event(), provider, attachments=(attachment,))

    assert provider.contexts == []
    assert [item.text for item in provider.sent] == ["单个附件大小超过限制。"]


@pytest.mark.asyncio
async def test_text_model_pdf_uses_available_session_files(
    router: IMRouter,
    session_bridge: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.attachments import AttachmentRef

    session_bridge.persistent_model.return_value = "deepseek/deepseek-v4-pro"
    session_bridge.bind_persistent.return_value = _make_conv(
        [TextDelta(text="file answer"), TurnDone()]
    )
    router._session_files_available = lambda: True
    stream = StubStreamSession()
    provider = StubStreamingProvider(stream)
    attachment = AttachmentRef(
        "a" * 64, "report.pdf", "document", "application/pdf", 50000, "a" * 64
    )

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("agent_bridge.protocols.im.router.asyncio.sleep", fake_sleep)
    await router.handle_inbound("qq", _make_event(), provider, attachments=(attachment,))
    assert stream.finishes == ["file answer"]
