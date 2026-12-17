"""QQAdapter 单测(M22.4)。

覆盖 design.md §3.5 + progress.md §M22.4 单测点。**不接真 QQ gateway**,所有 SDK
调用 mock 掉。

测试点:

- mock QQWebSocket + QQApiClient,验证 start 调用顺序(setup → get_gateway_url_sync
  → ws.start)
- 首次 token/gateway/READY 暂态故障退避自愈;明确 4xx 鉴权错误停止重试
- WSCallbacks.on_connected → status active;on_disconnected → degraded;
  on_fatal_error → error
- _on_message 调用 EventParser.parse → 仅 chat_scope=="c2c" 转发(group/guild 不转发)
- send 错误码非零(43xxx / 11xxx)仅 log warning 不抛
- send 网络异常 catch + log exception 不抛
- _load_resume_token 空文件 → (None, None);有效文件 → (session_id, last_seq)
- _save_resume_token 写出后 _load_resume_token 能读回
- stop 幂等性
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from agent_bridge.protocols.im.adapters.qq import QQAdapter, _guard_dispatch
from agent_bridge.protocols.im.adapters.qq_delivery_errors import DispatchRevoked
from agent_bridge.protocols.im.adapters.qq_media_logging import private_media_transport
from agent_bridge.protocols.im.content import (
    OutboundAction,
    OutboundContent,
    OutboundControls,
    OutboundImage,
)
from agent_bridge.protocols.im.control import menu_controls
from agent_bridge.protocols.im.credentials import ImCredential
from agent_bridge.protocols.im.dispatch_guard import dispatch_guard
from agent_bridge.protocols.im.event import InboundEvent
from agent_bridge.protocols.im.state import IMStateStore
from agent_bridge.protocols.im.streaming import OutboundStreamContext
from qqbot_agent_sdk.dto import MessageAttachment, QQMessageType


@pytest.mark.asyncio
async def test_last_http_check_yields_for_ledger_and_revalidates_target() -> None:
    loop_thread = threading.get_ident()
    active = threading.Event()
    active.set()

    def check_ledger() -> bool:
        assert threading.get_ident() != loop_thread
        active.clear()  # An unbind occurred while reading the business record.
        return True

    with dispatch_guard(active.is_set, storage_check=check_ledger), pytest.raises(DispatchRevoked):
        await _guard_dispatch(httpx.Request("POST", "https://example.invalid/v2/users/u/messages"))
    assert not active.is_set()


# ---------- fixtures ----------


@pytest.mark.asyncio
async def test_progress_body_and_recovery_allocate_distinct_ordered_sequences(
    adapter: QQAdapter,
) -> None:
    api = MagicMock()
    api.post_c2c_message = AsyncMock(return_value={"id": "static"})
    api.request = AsyncMock(return_value={"id": "stream"})
    adapter._api = api
    context = OutboundStreamContext(
        chat_id="user",
        chat_scope="c2c",
        reply_to_message_id="inbound",
        text_format="markdown",
        stream_trace="trace",
    )
    stream = adapter.open_text_stream(context)
    assert stream is not None
    await adapter.send(
        OutboundContent(
            chat_id="user",
            chat_scope="c2c",
            reply_to_message_id="inbound",
            text="progress",
        )
    )
    await stream.update("body")
    await adapter.send(
        OutboundContent(
            chat_id="user",
            chat_scope="c2c",
            reply_to_message_id="inbound",
            text="rest",
        )
    )
    sequences = [
        api.post_c2c_message.await_args_list[0].args[1].msg_seq,
        api.request.await_args_list[0].args[2]["msg_seq"],
        api.post_c2c_message.await_args_list[1].args[1].msg_seq,
    ]
    assert sequences == sorted(set(sequences))


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [{}, {"code": 0}])
async def test_send_missing_receipt_is_unknown(adapter: QQAdapter, reply: dict[str, int]) -> None:
    api = MagicMock()
    api.post_c2c_message = AsyncMock(return_value=reply)
    adapter._api = api
    result = await adapter.send(OutboundContent(chat_id="user", chat_scope="c2c", text="body"))
    assert result.outcome == "unknown"
    assert result.error_kind == "missing_receipt"


@pytest.mark.asyncio
async def test_approval_event_reply_preserves_exact_body_and_controls_receipt(
    adapter: QQAdapter,
) -> None:
    api = MagicMock()
    api.post_c2c_message = AsyncMock(return_value={"id": "approval-message"})
    adapter._api = api
    content = OutboundContent(
        chat_id="user",
        chat_scope="c2c",
        text="exact command > file.txt",
        text_format="markdown",
        controls=menu_controls(),
        reply_to_event_id="interaction-id",
    )
    receipt = await adapter.send(content)
    wire = api.post_c2c_message.await_args.args[1].to_dict()
    assert wire["event_id"] == "interaction-id"
    assert "msg_id" not in wire
    assert wire["markdown"]["content"] == content.text
    assert receipt.controls == "accepted"
    api.post_c2c_message = AsyncMock(
        side_effect=[
            {"code": 400, "message": "keyboard rejected"},
            {"id": "text-only"},
        ]
    )
    receipt = await adapter.send(content)
    assert receipt.outcome == "delivered" and receipt.controls == "omitted"
    assert (
        api.post_c2c_message.await_args_list[-1].args[1].to_dict()["event_id"] == "interaction-id"
    )
    api.post_c2c_message = AsyncMock(return_value={"id": "no-controls"})
    assert (await adapter.send(content)).controls == "omitted"


@pytest.mark.asyncio
async def test_send_explicit_http_denial_is_failed(adapter: QQAdapter) -> None:
    api = MagicMock()
    api.post_c2c_message = AsyncMock(
        side_effect=RuntimeError("QQ Bot API error [403] /v2/users/user/messages: forbidden")
    )
    adapter._api = api
    result = await adapter.send(OutboundContent(chat_id="user", chat_scope="c2c", text="body"))
    assert result.outcome == "failed"
    assert result.error_kind == "http_rejected"


@pytest.fixture
def cred() -> ImCredential:
    return ImCredential(
        im_type="qq",
        bind_id="OPENID-USER",
        app_id="APPID-1",
        client_secret="SECRET-X",
        user_openid="OPENID-USER",
    )


@pytest.fixture
def resume_dir(tmp_path: Path) -> Path:
    return tmp_path / "im_resume"


@pytest.fixture
def adapter(cred: ImCredential, resume_dir: Path) -> QQAdapter:
    return QQAdapter(cred=cred, resume_base_dir=resume_dir)


@pytest.mark.asyncio
async def test_recheck_target_after_sdk_token_wait(adapter: QQAdapter) -> None:
    sent: list[str] = []
    active = True

    async def token() -> str:
        nonlocal active
        active = False
        return "token"

    async def transport(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        return httpx.Response(200, json={"id": "sent"})

    client = httpx.AsyncClient
    with (
        patch(
            "agent_bridge.protocols.im.adapters.qq.httpx.AsyncClient",
            side_effect=lambda **kwargs: client(transport=httpx.MockTransport(transport), **kwargs),
        ),
        patch.object(adapter, "_start_websocket", new_callable=AsyncMock),
    ):
        adapter.start(AsyncMock())
        assert adapter._startup_task is not None
        await adapter._startup_task
    try:
        api = adapter._api
        assert api is not None
        with patch.object(api, "ensure_token", token), dispatch_guard(lambda: active):
            result = await adapter.send(OutboundContent(chat_id="user", chat_scope="c2c", text="x"))
            assert (result.outcome, result.error_kind) == ("failed", "binding_changed")
            assert sent == []
            # The same client can still ACK a button independently.
            await api.acknowledge_interaction("button", code=0)
            assert len(sent) == 1 and sent[0].endswith("/interactions/button")
    finally:
        await adapter.stop()


@pytest.mark.asyncio
async def test_late_keyboard_receipt_cannot_restore_cache_after_stop(adapter: QQAdapter) -> None:
    async def late_receipt(*args: Any, **kwargs: Any) -> dict[str, str]:
        await adapter.stop()
        return {"id": "accepted"}

    api = MagicMock()
    api.post_c2c_message = AsyncMock(side_effect=late_receipt)
    adapter._api = api
    result = await adapter.send(
        OutboundContent(chat_id="user", chat_scope="c2c", text="x", controls=menu_controls())
    )
    assert (result.outcome, result.provider_message_id) == ("delivered", "accepted")
    assert adapter.controls_capability() == "unknown"


@pytest.mark.asyncio
async def test_recheck_target_after_image_upload(adapter: QQAdapter, tmp_path: Path) -> None:
    api = MagicMock()
    api.post_c2c_message = AsyncMock()
    adapter._api = api
    adapter._http_client = MagicMock()
    active = True

    async def upload(**_: Any) -> str:
        nonlocal active
        active = False
        return "file-info"

    with (
        patch("agent_bridge.protocols.im.adapters.qq.MediaUploader") as uploader,
        dispatch_guard(lambda: active),
    ):
        uploader.return_value.upload = upload
        result = await adapter.send(
            OutboundContent(
                chat_id="user",
                chat_scope="c2c",
                text="",
                image=OutboundImage(tmp_path / "photo.png", "photo.png"),
            )
        )
    assert (result.outcome, result.error_kind) == ("failed", "binding_changed")
    api.post_c2c_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_recheck_target_before_keyboard_fallback(adapter: QQAdapter) -> None:
    active = True

    async def reject(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal active
        active = False
        return {"code": 400, "message": "keyboard rejected"}

    api = MagicMock()
    api.post_c2c_message = AsyncMock(side_effect=reject)
    adapter._api = api
    with dispatch_guard(lambda: active):
        result = await adapter.send(
            OutboundContent(chat_id="user", chat_scope="c2c", text="x", controls=menu_controls())
        )
    assert (result.outcome, result.error_kind) == ("failed", "binding_changed")
    api.post_c2c_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_stream_guard_keeps_accepted_prefix_without_further_send(adapter: QQAdapter) -> None:
    api = MagicMock()
    api.request = AsyncMock(return_value={"id": "stream"})
    adapter._api = api
    stream = adapter.open_text_stream(
        OutboundStreamContext(
            chat_id="user",
            chat_scope="c2c",
            reply_to_message_id="origin",
            text_format="markdown",
            stream_trace="trace",
        )
    )
    assert stream is not None
    await stream.update("accepted")
    with dispatch_guard(lambda: False):
        await stream.update("accepted tail")
        await stream.finish("accepted tail")
    api.request.assert_awaited_once()
    assert stream.is_failed
    assert not stream.is_completed


@pytest.mark.asyncio
async def test_capability_cache_failure_preserves_receipt_and_button_callback(
    cred: ImCredential, tmp_path: Path
) -> None:
    path = tmp_path / "im_state.json"
    path.write_bytes(b"{")
    adapter = QQAdapter(cred=cred, resume_base_dir=tmp_path, state_store=IMStateStore(path))
    assert adapter.controls_capability() == "unknown"
    api = MagicMock()
    api.post_c2c_message = AsyncMock(return_value={"id": "sent-id"})
    api.acknowledge_interaction = AsyncMock()
    adapter._api = api
    forwarded = AsyncMock()
    adapter._on_interaction = forwarded

    receipt = await adapter.send(
        OutboundContent(
            chat_id=adapter.bind_id, chat_scope="c2c", text="menu", controls=menu_controls()
        )
    )
    assert (receipt.outcome, receipt.provider_message_id, receipt.controls) == (
        "delivered",
        "sent-id",
        "accepted",
    )
    api.post_c2c_message.assert_awaited_once()
    await adapter._on_interaction_event(
        "INTERACTION_CREATE",
        {
            "id": "clicked",
            "type": 11,
            "chat_type": 2,
            "user_openid": adapter.bind_id,
            "data": {"resolved": {"button_data": "menu", "button_id": "button"}},
        },
    )
    api.acknowledge_interaction.assert_awaited_once_with("clicked", code=0)
    forwarded.assert_awaited_once()
    assert adapter.controls_capability() == "supported"
    assert path.read_bytes() == b"{"


@pytest.mark.asyncio
async def test_capability_write_failure_preserves_provider_receipt(
    cred: ImCredential, tmp_path: Path
) -> None:
    store = IMStateStore(tmp_path / "im_state.json")
    adapter = QQAdapter(cred=cred, resume_base_dir=tmp_path, state_store=store)
    api = MagicMock()
    api.post_c2c_message = AsyncMock(return_value={"id": "sent-id"})
    adapter._api = api
    with patch.object(Path, "replace", side_effect=PermissionError):
        receipt = await adapter.send(
            OutboundContent(
                chat_id=adapter.bind_id, chat_scope="c2c", text="menu", controls=menu_controls()
            )
        )
    assert receipt.provider_message_id == "sent-id"
    api.post_c2c_message.assert_awaited_once()
    assert adapter.controls_capability() == "supported"
    assert store.capability("qq", adapter.bind_id).status == "unknown"


def _make_c2c_event(
    chat_id: str = "OPENID-X",
    content: str = "你好",
    *,
    attachments: list[MessageAttachment] | None = None,
) -> InboundEvent:
    return InboundEvent(
        event_type="C2C_MESSAGE_CREATE",
        chat_id=chat_id,
        user_id=chat_id,
        chat_scope="c2c",
        content=content,
        message_id="MSG-1",
        timestamp="2026-06-17T10:00:00Z",
        message_type=0,
        attachments=attachments or [],
    )


# ---------- 初始 status ----------


def test_media_transport_logs_do_not_expose_upload_credentials(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        caplog.at_level(logging.DEBUG, logger="httpx"),
        caplog.at_level(logging.DEBUG, logger="qqbot_agent_sdk.media_loader"),
    ):
        with private_media_transport():
            logging.getLogger("httpx").info("https://upload.example?secret=private")
            logging.getLogger("qqbot_agent_sdk.media_loader").warning("failed secret-url")
        logging.getLogger("httpx").info("ordinary request")
    assert "private" not in caplog.text and "secret-url" not in caplog.text
    assert "ordinary request" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,outcome",
    [({"id": "image-message"}, "delivered"), ({}, "unknown"), ({"code": 11001}, "failed")],
)
async def test_generated_image_upload_and_receipt(
    adapter: QQAdapter, tmp_path: Path, reply: dict[str, Any], outcome: str
) -> None:
    adapter._api = MagicMock()
    adapter._api.post_c2c_message = AsyncMock(return_value=reply)
    adapter._http_client = MagicMock()
    path = tmp_path / "image.png"
    path.write_bytes(b"fixture")
    with patch("agent_bridge.protocols.im.adapters.qq.MediaUploader") as uploader:
        uploader.return_value.upload = AsyncMock(return_value="file-info")
        receipt = await adapter.send(
            OutboundContent(
                chat_id="user",
                chat_scope="c2c",
                text="",
                reply_to_message_id="incoming",
                image=OutboundImage(path, "image.png"),
            )
        )
        assert receipt.outcome == outcome
        uploader.return_value.upload.assert_awaited_once()
        adapter._api.post_c2c_message.assert_awaited_once()
        message = adapter._api.post_c2c_message.await_args.args[1]
        assert message.msg_type == QQMessageType.RICH_MEDIA
        assert message.media.file_info == "file-info"
        assert message.msg_id == "incoming"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies,outcome,error,send_count",
    [
        ([{"id": "caption"}, {"id": "picture"}], "delivered", None, 2),
        ([{"code": 11001}], "failed", "platform_rejected", 1),
        ([{}], "unknown", "missing_receipt", 1),
        ([{"id": "caption"}, {"code": 11001}], "unknown", "partial_delivery", 2),
        ([{"id": "caption"}, {}], "unknown", "partial_delivery", 2),
    ],
)
async def test_mixed_image_preserves_caption_and_requires_both_receipts(
    adapter: QQAdapter,
    tmp_path: Path,
    replies: list[dict[str, Any]],
    outcome: str,
    error: str | None,
    send_count: int,
) -> None:
    adapter._api = MagicMock()
    adapter._api.post_c2c_message = AsyncMock(side_effect=replies)
    adapter._http_client = MagicMock()
    with patch("agent_bridge.protocols.im.adapters.qq.MediaUploader") as uploader:
        uploader.return_value.upload = AsyncMock(return_value="file-info")
        result = await adapter.send(
            OutboundContent(
                chat_id="user",
                chat_scope="c2c",
                text="**A small discovery**",
                text_format="markdown",
                image=OutboundImage(tmp_path / "image.png", "image.png"),
            )
        )
        assert result.outcome == outcome
        assert result.error_kind == error
        calls = adapter._api.post_c2c_message.await_args_list
        assert len(calls) == send_count
        assert calls[0].args[1].markdown.content == "**A small discovery**"
        if send_count == 2:
            assert calls[1].args[1].msg_type == QQMessageType.RICH_MEDIA
            assert calls[1].args[1].msg_seq > calls[0].args[1].msg_seq
        else:
            uploader.return_value.upload.assert_not_awaited()
        if outcome == "delivered":
            assert result.provider_message_id == "caption"


def test_initial_status_stopped(adapter: QQAdapter) -> None:
    assert adapter.status() == "stopped"


def test_adapter_type_is_qq(adapter: QQAdapter) -> None:
    assert adapter.type == "qq"


def test_bind_id_from_user_openid(cred: ImCredential, resume_dir: Path) -> None:
    a = QQAdapter(cred=cred, resume_base_dir=resume_dir)
    assert a.bind_id == "OPENID-USER"


def test_open_text_stream_only_for_ready_c2c(adapter: QQAdapter) -> None:
    context = OutboundStreamContext(
        chat_id="OPENID-X",
        chat_scope="c2c",
        reply_to_message_id="MSG-1",
        text_format="markdown",
        stream_trace="TRACE-1",
    )

    assert adapter.open_text_stream(context) is None
    adapter._api = MagicMock()
    stream = adapter.open_text_stream(context)
    assert stream is not None
    assert stream.has_started is False

    group_context = OutboundStreamContext(
        chat_id="GROUP-X",
        chat_scope="group",
        reply_to_message_id="MSG-2",
        text_format="markdown",
        stream_trace="TRACE-2",
    )
    assert adapter.open_text_stream(group_context) is None


# ---------- start 调用顺序 ----------


@pytest.mark.asyncio
async def test_start_setup_and_gateway_then_ws_start(adapter: QQAdapter, resume_dir: Path) -> None:
    """start 本地装配后异步取 gateway，再启动 QQWebSocket。"""
    mock_api = MagicMock()
    mock_api.get_gateway_url_sync.return_value = "wss://api.sgroup.qq.com/websocket"
    mock_ws = MagicMock()

    def mark_connected(*_args: Any, **_kwargs: Any) -> None:
        callbacks = ws_cls.call_args.kwargs["callbacks"]
        callbacks.on_connected()

    mock_ws.start.side_effect = mark_connected

    with (
        patch(
            "agent_bridge.protocols.im.adapters.qq.QQApiClient", return_value=mock_api
        ) as api_cls,
        patch("agent_bridge.protocols.im.adapters.qq.QQWebSocket", return_value=mock_ws) as ws_cls,
        patch("agent_bridge.protocols.im.adapters.qq.httpx.AsyncClient") as http_cls,
    ):
        mock_http = MagicMock()
        http_cls.return_value = mock_http
        adapter.start(on_inbound=AsyncMock())
        # start() itself stays local/non-blocking; the optional external connection runs later.
        mock_api.get_gateway_url_sync.assert_not_called()
        startup_task = adapter._startup_task
        assert startup_task is not None
        await startup_task

    # QQApiClient 用 cred 构造
    api_cls.assert_called_once()
    assert api_cls.call_args.kwargs["app_id"] == "APPID-1"
    assert api_cls.call_args.kwargs["client_secret"] == "SECRET-X"
    # setup 收到 httpx client
    mock_api.setup.assert_called_once_with(mock_http)
    # gateway url 拿到
    mock_api.get_gateway_url_sync.assert_called_once()
    # ws 用 callbacks 构造
    ws_cls.assert_called_once()
    # ws.start 拿到 gateway url + main loop
    mock_ws.start.assert_called_once()
    args = mock_ws.start.call_args.args
    assert args[0] == "wss://api.sgroup.qq.com/websocket"


# ---------- status 由 WSCallbacks 驱动 ----------


@pytest.mark.asyncio
async def test_on_connected_sets_status_active(adapter: QQAdapter) -> None:
    captured: dict[str, Any] = {}

    def grab_callbacks(*_args: Any, **kwargs: Any) -> MagicMock:
        captured["callbacks"] = kwargs.get("callbacks")
        mock_ws = MagicMock()
        mock_ws.start.side_effect = lambda *_start_args, **_start_kwargs: captured[
            "callbacks"
        ].on_connected()
        return mock_ws

    with (
        patch(
            "agent_bridge.protocols.im.adapters.qq.QQWebSocket",
            side_effect=grab_callbacks,
        ),
        patch("agent_bridge.protocols.im.adapters.qq.QQApiClient"),
        patch("agent_bridge.protocols.im.adapters.qq.httpx.AsyncClient"),
    ):
        adapter.start(on_inbound=AsyncMock())
        startup_task = adapter._startup_task
        assert startup_task is not None
        await startup_task

    cbs = captured["callbacks"]
    assert adapter.status() == "active"
    cbs.on_disconnected()
    assert adapter.status() == "degraded"
    cbs.on_fatal_error("4914", "Bot is locked")
    assert adapter.status() == "error"


@pytest.mark.asyncio
async def test_bootstrap_retries_transient_gateway_failure_until_active(
    adapter: QQAdapter,
) -> None:
    mock_api = MagicMock()
    mock_api.get_gateway_url_sync.side_effect = [
        httpx.ConnectError("proxy is not ready"),
        "wss://api.sgroup.qq.com/websocket",
    ]
    mock_ws = MagicMock()

    def make_ws(*_args: Any, **kwargs: Any) -> MagicMock:
        callbacks = kwargs["callbacks"]
        mock_ws.start.side_effect = lambda *_start_args, **_start_kwargs: callbacks.on_connected()
        return mock_ws

    with (
        patch("agent_bridge.protocols.im.adapters.qq.QQApiClient", return_value=mock_api),
        patch("agent_bridge.protocols.im.adapters.qq.QQWebSocket", side_effect=make_ws),
        patch("agent_bridge.protocols.im.adapters.qq.httpx.AsyncClient"),
        patch(
            "agent_bridge.protocols.im.adapters.qq._bootstrap_retry_delay",
            return_value=0,
        ) as retry_delay,
        patch("agent_bridge.protocols.im.adapters.qq.asyncio.sleep", new_callable=AsyncMock),
    ):
        adapter.start(on_inbound=AsyncMock())
        startup_task = adapter._startup_task
        assert startup_task is not None
        await startup_task

    assert mock_api.get_gateway_url_sync.call_count == 2
    retry_delay.assert_called_once_with(0)
    mock_ws.start.assert_called_once()
    assert adapter.status() == "active"


@pytest.mark.asyncio
async def test_bootstrap_stops_retrying_on_permanent_http_client_error(
    adapter: QQAdapter,
) -> None:
    request = httpx.Request("POST", "https://bots.qq.com/app/getAppAccessToken")
    response = httpx.Response(401, request=request)
    status_error = httpx.HTTPStatusError(
        "invalid credentials",
        request=request,
        response=response,
    )
    wrapped_error = RuntimeError("Failed to get QQ Bot access token")
    wrapped_error.__cause__ = status_error
    mock_api = MagicMock()
    mock_api.get_gateway_url_sync.side_effect = wrapped_error

    with (
        patch("agent_bridge.protocols.im.adapters.qq.QQApiClient", return_value=mock_api),
        patch("agent_bridge.protocols.im.adapters.qq.QQWebSocket") as ws_cls,
        patch("agent_bridge.protocols.im.adapters.qq.httpx.AsyncClient"),
        patch(
            "agent_bridge.protocols.im.adapters.qq.asyncio.sleep", new_callable=AsyncMock
        ) as sleep,
    ):
        adapter.start(on_inbound=AsyncMock())
        startup_task = adapter._startup_task
        assert startup_task is not None
        await startup_task

    mock_api.get_gateway_url_sync.assert_called_once()
    ws_cls.assert_not_called()
    sleep.assert_not_awaited()
    assert adapter.status() == "error"


@pytest.mark.asyncio
async def test_bootstrap_rebuilds_websocket_when_first_ready_times_out(
    adapter: QQAdapter,
) -> None:
    mock_api = MagicMock()
    mock_api.get_gateway_url_sync.return_value = "wss://api.sgroup.qq.com/websocket"
    first_ws = MagicMock()
    first_ws.async_stop = AsyncMock()
    second_ws = MagicMock()
    second_ws.async_stop = AsyncMock()
    callbacks_by_attempt: list[Any] = []

    def make_ws(*_args: Any, **kwargs: Any) -> MagicMock:
        callbacks = kwargs["callbacks"]
        callbacks_by_attempt.append(callbacks)
        if ws_cls.call_count == 1:
            return first_ws
        second_ws.start.side_effect = lambda *_start_args, **_start_kwargs: callbacks.on_connected()
        return second_ws

    with (
        patch("agent_bridge.protocols.im.adapters.qq.QQApiClient", return_value=mock_api),
        patch("agent_bridge.protocols.im.adapters.qq.QQWebSocket", side_effect=make_ws) as ws_cls,
        patch("agent_bridge.protocols.im.adapters.qq.httpx.AsyncClient"),
        patch("agent_bridge.protocols.im.adapters.qq._BOOTSTRAP_READY_TIMEOUT_SECONDS", 0.05),
        patch("agent_bridge.protocols.im.adapters.qq._bootstrap_retry_delay", return_value=0),
        patch("agent_bridge.protocols.im.adapters.qq.asyncio.sleep", new_callable=AsyncMock),
    ):
        adapter.start(on_inbound=AsyncMock())
        startup_task = adapter._startup_task
        assert startup_task is not None
        await startup_task

    assert ws_cls.call_count == 2
    first_ws.async_stop.assert_awaited_once()
    second_ws.start.assert_called_once()
    assert adapter.status() == "active"
    callbacks_by_attempt[0].on_fatal_error("4914", "stale connection")
    assert adapter.status() == "active"


# ---------- _on_message chat_scope filter ----------


@pytest.mark.asyncio
async def test_on_message_c2c_forwarded(adapter: QQAdapter) -> None:
    on_inbound = AsyncMock()
    adapter._on_inbound = on_inbound  # bypass start

    fake_event = _make_c2c_event()
    with patch.object(adapter._parser, "parse", return_value=fake_event):
        await adapter._on_message("C2C_MESSAGE_CREATE", {})
    on_inbound.assert_awaited_once_with(fake_event)


@pytest.mark.asyncio
async def test_on_message_group_ignored(adapter: QQAdapter) -> None:
    on_inbound = AsyncMock()
    adapter._on_inbound = on_inbound

    group_event = InboundEvent(
        event_type="GROUP_AT_MESSAGE_CREATE",
        chat_id="GROUP-X",
        user_id="USER-X",
        chat_scope="group",
        content="@bot hi",
        message_id="MSG-G",
        timestamp="2026-06-17T10:00:00Z",
        message_type=0,
    )
    with patch.object(adapter._parser, "parse", return_value=group_event):
        await adapter._on_message("GROUP_AT_MESSAGE_CREATE", {})
    on_inbound.assert_not_awaited()


@pytest.mark.asyncio
async def test_on_message_unparseable_ignored(adapter: QQAdapter) -> None:
    on_inbound = AsyncMock()
    adapter._on_inbound = on_inbound
    with patch.object(adapter._parser, "parse", return_value=None):
        await adapter._on_message("UNKNOWN_EVENT", {})
    on_inbound.assert_not_awaited()


@pytest.mark.asyncio
async def test_on_message_before_start_warns_but_no_raise(adapter: QQAdapter) -> None:
    """start 前收到消息(理论不该发生)→ log warning,不抛。"""
    # _on_inbound 未设置(None);直接调 _on_message
    with patch.object(adapter._parser, "parse", return_value=_make_c2c_event()):
        await adapter._on_message("C2C_MESSAGE_CREATE", {})  # 不抛即通过


# ---------- send ----------


@pytest.mark.asyncio
async def test_send_plain_text_calls_post_c2c_with_text_message(
    adapter: QQAdapter,
) -> None:
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(return_value={"code": 0})
    adapter._api = mock_api
    adapter._next_msg_seq_value = 100

    content = OutboundContent(
        chat_id="OPENID-DEST",
        chat_scope="c2c",
        text="hello",
        reply_to_message_id="MSG-IN-123",
    )
    await adapter.send(content)

    mock_api.post_c2c_message.assert_awaited_once()
    chat_id_arg = mock_api.post_c2c_message.await_args.args[0]
    msg_arg = mock_api.post_c2c_message.await_args.args[1]
    assert chat_id_arg == "OPENID-DEST"
    assert msg_arg.content == "hello"
    assert msg_arg.markdown is None
    assert msg_arg.msg_type == QQMessageType.TEXT
    assert msg_arg.msg_id == "MSG-IN-123"
    assert msg_arg.msg_seq == 100


@pytest.mark.asyncio
async def test_send_markdown_calls_post_c2c_with_markdown_message(
    adapter: QQAdapter,
) -> None:
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(return_value={"code": 0})
    adapter._api = mock_api
    adapter._next_msg_seq_value = 101

    content = OutboundContent(
        chat_id="OPENID-DEST",
        chat_scope="c2c",
        text="**hello**",
        text_format="markdown",
        reply_to_message_id="MSG-IN-456",
    )
    await adapter.send(content)

    mock_api.post_c2c_message.assert_awaited_once()
    chat_id_arg = mock_api.post_c2c_message.await_args.args[0]
    msg_arg = mock_api.post_c2c_message.await_args.args[1]
    assert chat_id_arg == "OPENID-DEST"
    assert msg_arg.content == ""
    assert msg_arg.markdown is not None
    assert msg_arg.markdown.content == "**hello**"
    assert msg_arg.msg_type == QQMessageType.MARKDOWN
    assert msg_arg.msg_id == "MSG-IN-456"
    assert msg_arg.msg_seq == 101


@pytest.mark.asyncio
async def test_send_proactive_markdown_uses_markdown_message_without_reply_id(
    adapter: QQAdapter,
) -> None:
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(return_value={"code": 0})
    adapter._api = mock_api
    adapter._next_msg_seq_value = 102

    await adapter.send(
        OutboundContent(
            chat_id="OPENID-DEST",
            chat_scope="c2c",
            text="**hello**",
            text_format="markdown",
        )
    )

    msg_arg = mock_api.post_c2c_message.await_args.args[1]
    assert msg_arg.content == ""
    assert msg_arg.markdown is not None
    assert msg_arg.markdown.content == "**hello**"
    assert msg_arg.msg_type == QQMessageType.MARKDOWN
    assert msg_arg.msg_id == ""
    assert msg_arg.msg_seq == 102


@pytest.mark.asyncio
async def test_send_msg_seq_increments(adapter: QQAdapter) -> None:
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(return_value={"code": 0})
    adapter._api = mock_api
    adapter._next_msg_seq_value = 41

    await adapter.send(OutboundContent(chat_id="OPENID-DEST", chat_scope="c2c", text="one"))
    await adapter.send(OutboundContent(chat_id="OPENID-DEST", chat_scope="c2c", text="two"))

    first_msg = mock_api.post_c2c_message.await_args_list[0].args[1]
    second_msg = mock_api.post_c2c_message.await_args_list[1].args[1]
    assert first_msg.msg_seq == 41
    assert second_msg.msg_seq == 42


@pytest.mark.asyncio
async def test_send_msg_seq_wraps_within_qq_range(adapter: QQAdapter) -> None:
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(return_value={"code": 0})
    adapter._api = mock_api
    adapter._next_msg_seq_value = 65_535

    await adapter.send(OutboundContent(chat_id="OPENID-DEST", chat_scope="c2c", text="one"))
    await adapter.send(OutboundContent(chat_id="OPENID-DEST", chat_scope="c2c", text="two"))

    first_msg = mock_api.post_c2c_message.await_args_list[0].args[1]
    second_msg = mock_api.post_c2c_message.await_args_list[1].args[1]
    assert first_msg.msg_seq == 65_535
    assert second_msg.msg_seq == 1


@pytest.mark.asyncio
async def test_send_success_logs_response_message_id(
    adapter: QQAdapter, caplog: pytest.LogCaptureFixture
) -> None:
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(return_value={"code": 0, "id": "QQ-OUT-123"})
    adapter._api = mock_api

    with caplog.at_level("INFO"):
        await adapter.send(OutboundContent(chat_id="OPENID-DEST", chat_scope="c2c", text="ok"))

    assert "response_message_id=QQ-OUT-123" in caplog.text


@pytest.mark.asyncio
async def test_send_nonzero_code_logs_warning_no_raise(
    adapter: QQAdapter, caplog: pytest.LogCaptureFixture
) -> None:
    """43xxx / 11xxx 非零 code 不抛。"""
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(return_value={"code": 40034, "message": "内容审核未通过"})
    adapter._api = mock_api

    with caplog.at_level("WARNING"):
        await adapter.send(
            OutboundContent(
                chat_id="X",
                chat_scope="c2c",
                text="敏感",
                reply_to_message_id="MSG",
            )
        )
    assert "40034" in caplog.text
    assert "内容审核未通过" in caplog.text
    mock_api.post_c2c_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_menu_keyboard_marks_capability_supported(
    adapter: QQAdapter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="agent_bridge.protocols.im.adapters.qq")
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(return_value={"code": 0})
    adapter._api = mock_api

    await adapter.send(
        OutboundContent(
            chat_id="OPENID-DEST",
            chat_scope="c2c",
            text="reply",
            controls=menu_controls(),
        )
    )

    keyboard = mock_api.post_c2c_message.await_args.kwargs["keyboard"]
    button = keyboard.content.rows[0].buttons[0]
    assert button.render_data.label == "☰ 菜单"
    wire_button = keyboard.to_dict()["content"]["rows"][0]["buttons"][0]
    assert "group_id" not in wire_button
    assert wire_button["action"]["click_limit"] == 1000
    assert "visited_label" not in wire_button["render_data"]
    assert adapter.controls_capability() == "supported"

    send_log = next(
        record for record in caplog.records if record.getMessage().startswith("QQ outbound send")
    )
    assert isinstance(send_log.args, tuple)
    assert send_log.args[-3:] == (0, 1, 0)


@pytest.mark.asyncio
async def test_keyboard_normalizes_duplicate_and_illegal_button_ids(adapter: QQAdapter) -> None:
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(return_value={"code": 0})
    adapter._api = mock_api
    controls = OutboundControls(
        rows=(
            (
                OutboundAction(
                    id="duplicate:id",
                    label="A",
                    visited_label="A",
                    payload="payload-a",
                    click_limit=2,
                ),
                OutboundAction(
                    id="duplicate:id",
                    label="B",
                    visited_label="B",
                    payload="payload-b",
                ),
            ),
        )
    )

    await adapter.send(
        OutboundContent(chat_id="OPENID-DEST", chat_scope="c2c", text="menu", controls=controls)
    )

    keyboard = mock_api.post_c2c_message.await_args.kwargs["keyboard"]
    buttons = keyboard.content.rows[0].buttons
    assert len({button.id for button in buttons}) == 2
    assert all(button.id.startswith("af-") and len(button.id) == 19 for button in buttons)
    assert [button.action.data for button in buttons] == ["payload-a", "payload-b"]
    wire_buttons = keyboard.to_dict()["content"]["rows"][0]["buttons"]
    assert all("group_id" not in button for button in wire_buttons)
    assert [button["action"]["click_limit"] for button in wire_buttons] == [2, 1000]
    assert wire_buttons[0]["render_data"]["visited_label"] == "A"
    assert "visited_label" not in wire_buttons[1]["render_data"]


@pytest.mark.asyncio
async def test_keyboard_rejection_retries_plain_and_marks_unsupported(adapter: QQAdapter) -> None:
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(
        side_effect=[
            {"code": 11244, "message": "机器人没有 keyboard 权限"},
            {"code": 0},
        ]
    )
    adapter._api = mock_api

    await adapter.send(
        OutboundContent(
            chat_id="OPENID-DEST",
            chat_scope="c2c",
            text="reply",
            controls=menu_controls(),
        )
    )

    assert mock_api.post_c2c_message.await_count == 2
    assert mock_api.post_c2c_message.await_args_list[0].kwargs["keyboard"] is not None
    assert "keyboard" not in mock_api.post_c2c_message.await_args_list[1].kwargs
    assert adapter.controls_capability() == "unsupported"


@pytest.mark.asyncio
async def test_keyboard_http_rejection_retries_plain_and_marks_unsupported(
    adapter: QQAdapter,
) -> None:
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(
        side_effect=[
            RuntimeError("QQ Bot API error [400]: 请求参数rows.buttons.group_id无效"),
            {"code": 0},
        ]
    )
    adapter._api = mock_api

    await adapter.send(
        OutboundContent(
            chat_id="OPENID-DEST",
            chat_scope="c2c",
            text="reply",
            controls=menu_controls(),
        )
    )

    assert mock_api.post_c2c_message.await_count == 2
    assert mock_api.post_c2c_message.await_args_list[0].kwargs["keyboard"] is not None
    assert "keyboard" not in mock_api.post_c2c_message.await_args_list[1].kwargs
    assert adapter.controls_capability() == "unsupported"


@pytest.mark.asyncio
async def test_send_network_exception_caught(
    adapter: QQAdapter, caplog: pytest.LogCaptureFixture
) -> None:
    """网络/HTTP 异常 catch + log,不抛。"""
    mock_api = MagicMock()
    mock_api.post_c2c_message = AsyncMock(side_effect=ConnectionError("DNS failed"))
    adapter._api = mock_api

    with caplog.at_level("ERROR"):
        await adapter.send(OutboundContent(chat_id="X", chat_scope="c2c", text="hi"))
    assert "网络" in caplog.text or "HTTP" in caplog.text or "DNS" in caplog.text


@pytest.mark.asyncio
async def test_send_before_start_warns_no_raise(adapter: QQAdapter) -> None:
    """start 前 send → log warning,不抛。"""
    # _api is None
    await adapter.send(OutboundContent(chat_id="X", chat_scope="c2c", text="hi"))  # 不抛即通过


# ---------- resume token round-trip ----------


def test_resume_token_load_when_missing_returns_none_pair(
    adapter: QQAdapter,
) -> None:
    assert adapter._load_resume_token() == (None, None)


def test_resume_token_save_then_load_round_trip(adapter: QQAdapter) -> None:
    adapter._save_resume_token("SESS-X", 123)
    assert adapter._load_resume_token() == ("SESS-X", 123)


def test_resume_token_overwrites_on_save(adapter: QQAdapter) -> None:
    adapter._save_resume_token("OLD", 1)
    adapter._save_resume_token("NEW", 999)
    assert adapter._load_resume_token() == ("NEW", 999)


def test_resume_token_corrupt_returns_none_pair(adapter: QQAdapter) -> None:
    """坏文件 → (None, None),SDK 走全新 IDENTIFY。"""
    adapter._resume_path.parent.mkdir(parents=True, exist_ok=True)
    adapter._resume_path.write_text("not-json")
    assert adapter._load_resume_token() == (None, None)


def test_resume_token_path_is_hash_prefixed(cred: ImCredential, tmp_path: Path) -> None:
    """文件名 = ``qq_<sha256(bind_id)[:16]>.json``,稳定可定位。"""
    import hashlib

    base = tmp_path / "im_resume"
    a = QQAdapter(cred=cred, resume_base_dir=base)
    expected_hash = hashlib.sha256(b"OPENID-USER").hexdigest()[:16]
    assert a._resume_path == base / f"qq_{expected_hash}.json"


# ---------- stop 幂等 ----------


@pytest.mark.asyncio
async def test_stop_idempotent(adapter: QQAdapter) -> None:
    """重复 stop 不抛。"""
    await adapter.stop()  # 从未 start;不抛
    await adapter.stop()  # 再调一次;不抛
    assert adapter.status() == "stopped"


@pytest.mark.asyncio
async def test_stop_closes_ws_and_http_client(adapter: QQAdapter) -> None:
    """stop 时调 ws.async_stop + http_client.aclose。"""
    mock_ws = MagicMock()
    mock_ws.async_stop = AsyncMock()
    mock_http = MagicMock()
    mock_http.aclose = AsyncMock()
    adapter._ws = mock_ws
    adapter._http_client = mock_http
    adapter._api = MagicMock()

    await adapter.stop()
    mock_ws.async_stop.assert_awaited_once()
    mock_http.aclose.assert_awaited_once()
    assert adapter.status() == "stopped"
    assert adapter._api is None
