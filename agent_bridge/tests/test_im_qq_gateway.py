from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from agent_bridge.protocols.im.adapters.qq import QQAdapter
from agent_bridge.protocols.im.adapters.qq_gateway import DISPATCH_EVENT_ID, QQWebSocket
from agent_bridge.protocols.im.credentials import ImCredential
from agent_bridge.protocols.im.dispatch_guard import dispatch_allowed
from agent_bridge.protocols.im.event import InboundEvent, InboundInteraction
from aiohttp import WSMsgType


def _message(seq: int) -> dict[str, Any]:
    return {
        "op": 0,
        "s": seq,
        "t": "C2C_MESSAGE_CREATE",
        "d": {
            "author": {"user_openid": "owner"},
            "id": f"m{seq}",
            "timestamp": "2026-12-17T11:00:00+08:00",
            "content": "hello",
        },
    }


@pytest.fixture
def adapter(tmp_path: Path) -> QQAdapter:
    return QQAdapter(ImCredential("qq", "owner", "app", "secret", "owner"), tmp_path)


@pytest.mark.asyncio
async def test_gateway_discards_neither_input_nor_cursor_on_inbox_failure(
    adapter: QQAdapter,
) -> None:
    """Exercise the SDK reader and reconnect loop with in-memory sockets."""
    api = MagicMock()
    adapter._api = api
    forwarded = AsyncMock()
    adapter._on_inbound = forwarded
    adapter._save_resume_token("session", 8)
    committed: list[str] = []
    attempts: list[str] = []
    main_thread = threading.get_ident()
    wakeups: list[int] = []

    def persist(event: InboundEvent) -> None:
        assert threading.get_ident() != main_thread
        assert event.raw is not None and event.raw["id"] == event.message_id
        attempts.append(event.message_id)
        if len(attempts) == 1:
            raise OSError("private storage detail")
        committed.append(event.message_id)

    adapter.set_durable_inbound(persist)
    adapter.set_online_callback(lambda: wakeups.append(threading.get_ident()))
    callbacks = adapter._make_ws_callbacks(api, object())
    gateway = QQWebSocket(callbacks)
    gateway._main_loop = asyncio.get_running_loop()
    gateway._running = True
    resumes: list[tuple[str | None, int | None]] = []
    checkpoints: list[tuple[int | None, list[str]]] = []

    def save(sid: str | None, seq: int | None) -> None:
        checkpoints.append((seq, committed.copy()))
        adapter._save_resume_token(sid, seq)

    def socket(*events: dict[str, Any]) -> Any:
        frames: list[Any] = [
            SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(frame)) for frame in events
        ]
        frames.append(asyncio.CancelledError())
        return SimpleNamespace(closed=False, receive=AsyncMock(side_effect=frames))

    async def reconnect(_: int) -> bool:
        resumes.append(callbacks.get_session())
        assert len(resumes) == 1
        gateway._ws = socket({"op": 0, "t": "RESUMED", "d": {}}, _message(10))
        return True

    callbacks.set_session = save
    first = socket(_message(9), _message(10))
    gateway._ws = first
    with patch.object(gateway, "_reconnect", reconnect):
        await asyncio.to_thread(asyncio.run, gateway._listen_loop())
    assert first.receive.await_count == 1
    assert resumes == [("session", 8)]
    assert attempts == ["m9", "m9", "m10"]
    assert checkpoints == [(10, ["m9", "m10"])]
    assert adapter._load_resume_token() == ("session", 10)
    assert len(wakeups) == 1 and wakeups[0] != main_thread
    forwarded.assert_not_awaited()


def test_gateway_failed_write_prevents_later_frames_from_advancing(adapter: QQAdapter) -> None:
    adapter._save_resume_token("session", 8)
    rejected = MagicMock(side_effect=OSError("private storage detail"))
    adapter.set_durable_inbound(rejected)
    api = MagicMock()
    callbacks = adapter._make_ws_callbacks(api, object())
    gateway = QQWebSocket(callbacks)
    for seq in [9, 10]:
        with pytest.raises(RuntimeError, match=r"^QQ input not saved \(OSError\)$"):
            gateway._dispatch_payload(_message(seq))
        assert callbacks.get_session() == ("session", 8)
    assert [call.args[0].message_id for call in rejected.call_args_list] == ["m9", "m9"]
    # A late write from a retired WS thread must not clobber its replacement.
    replacement = adapter._make_ws_callbacks(api, object())
    replacement.set_session("new", 2)
    gateway._dispatch_payload(_message(11))
    callbacks.set_session(None, None)
    assert adapter._load_resume_token() == ("new", 2)
    assert rejected.call_count == 2


def test_gateway_durable_ingress_does_not_depend_on_sdk_seen_cache(adapter: QQAdapter) -> None:
    persist = MagicMock()
    adapter.set_durable_inbound(persist)
    callbacks = adapter._make_ws_callbacks(MagicMock(), object())
    gateway = QQWebSocket(callbacks)
    adapter._save_resume_token("session", 8)
    assert not gateway._is_duplicate("m9")
    with patch.object(gateway, "_dispatch_to_main") as dispatch:
        gateway._dispatch_payload(_message(9))
        dispatch.assert_not_called()
    persist.assert_called_once()
    assert persist.call_args.args[0].message_id == "m9"
    assert callbacks.get_session() == ("session", 9)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["stop", "replace", "reconnect"])
async def test_gateway_retires_interaction_waiting_for_ack(
    adapter: QQAdapter, interrupt: str
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def ack(_: str, *, code: int) -> None:
        assert code == 0
        entered.set()
        await release.wait()

    api = MagicMock()
    api.acknowledge_interaction = ack
    adapter._api = api
    forwarded = AsyncMock()
    adapter._on_interaction = forwarded
    callbacks = adapter._make_ws_callbacks(api, object())
    gateway = QQWebSocket(callbacks)
    data = {
        "id": "ack",
        "type": 11,
        "chat_type": 2,
        "user_openid": "owner",
        "data": {"resolved": {"button_data": "action", "button_id": "button"}},
    }
    pending: list[Any] = []
    with patch.object(gateway, "_dispatch_to_main", side_effect=pending.append):
        gateway._dispatch_payload({"op": 0, "s": 9, "t": "INTERACTION_CREATE", "d": data})
    task: asyncio.Task[None] = asyncio.create_task(pending[0])
    await asyncio.wait_for(entered.wait(), timeout=2)
    if interrupt == "stop":
        await adapter.stop()
    elif interrupt == "replace":
        adapter._make_ws_callbacks(api, object())
    else:
        callbacks.on_disconnected()
        callbacks.on_connected()
    release.set()
    await task
    forwarded.assert_not_awaited()
    assert adapter.controls_capability() == "unknown"


@pytest.mark.asyncio
async def test_interaction_cannot_keep_dispatch_permission_across_reconnect(
    adapter: QQAdapter,
) -> None:
    api = MagicMock()
    api.acknowledge_interaction = AsyncMock()
    adapter._api = api
    callbacks = adapter._make_ws_callbacks(api, object())
    permissions: list[bool] = []

    async def change_connection(_: InboundInteraction) -> None:
        permissions.append(dispatch_allowed())
        callbacks.on_disconnected()
        callbacks.on_connected()
        permissions.append(dispatch_allowed())

    adapter._on_interaction = change_connection
    assert callbacks.on_interaction_event is not None
    await callbacks.on_interaction_event(
        "INTERACTION_CREATE",
        {
            "id": "click",
            "type": 11,
            "chat_type": 2,
            "user_openid": "owner",
            "data": {"resolved": {"button_data": "menu", "button_id": "button"}},
        },
    )
    assert permissions == [True, False]
    assert dispatch_allowed()


@pytest.mark.asyncio
@pytest.mark.parametrize("outer_id", ["gateway-event-id", None])
async def test_gateway_dispatch_keeps_ack_and_reply_ids_distinct(
    tmp_path: Any, outer_id: str | None
) -> None:
    adapter = QQAdapter(
        cred=ImCredential("qq", "owner", "app", "secret", "owner"), resume_base_dir=tmp_path
    )
    api = MagicMock()
    api.acknowledge_interaction = AsyncMock()
    adapter._api = api
    forwarded = AsyncMock()
    adapter._on_interaction = forwarded
    callbacks = adapter._make_ws_callbacks(api, object())
    callbacks.get_session = lambda: ("session", None)
    callbacks.set_session = MagicMock()
    gateway = QQWebSocket(callbacks=callbacks)
    raw: dict[str, Any] = {
        "op": 0,
        "s": 9,
        "t": "INTERACTION_CREATE",
        "id": outer_id,
        "d": {
            "id": "ack-interaction-id",
            "type": 11,
            "chat_type": 2,
            "user_openid": "owner",
            DISPATCH_EVENT_ID: "untrusted-inner-id",
            "data": {"resolved": {"button_data": "fixture-token", "button_id": "button"}},
        },
    }
    scheduled: list[Any] = []
    with patch.object(gateway, "_dispatch_to_main", side_effect=scheduled.append):
        gateway._dispatch_payload(raw)
    assert len(scheduled) == 1
    await scheduled[0]
    api.acknowledge_interaction.assert_awaited_once_with("ack-interaction-id", code=0)
    assert forwarded.await_args is not None
    event = forwarded.await_args.args[0]
    assert event.interaction_id == "ack-interaction-id"
    assert event.reply_event_id == outer_id
    assert event.payload == "fixture-token"
    assert raw["d"][DISPATCH_EVENT_ID] == "untrusted-inner-id"
