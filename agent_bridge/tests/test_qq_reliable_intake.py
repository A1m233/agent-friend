"""QQ gateway -> durable intake -> real receipt, execution and reply, without network."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from agent.runtime.steering import InputTicket
from agent.session_requests.user_input import InputReceipt
from agent.sessions.events import Event
from agent.sessions.input_receipts import confirmed_input_event
from agent_bridge.protocols.im.adapters.qq import QQAdapter
from agent_bridge.protocols.im.adapters.qq_gateway import QQWebSocket
from agent_bridge.protocols.im.credentials import CredentialStore, ImCredential
from agent_bridge.protocols.im.reply_segments import platform_message_keys, user_message_id
from agent_bridge.protocols.im.router import IMRouter
from agent_bridge.protocols.im.runtime import IMRuntime
from agent_bridge.protocols.im.state import IMBindingKey, IMStateStore
from agent_bridge.session_bridge import SessionBridge
from agent_bridge.session_requests import SessionRequestService
from agent_bridge.session_requests import service as request_service
from test_human_input import make_runtime

from agent import JsonlSessionStore
from llm_providers import LanguageModel, LLMStreamEvent, LLMTextDelta, LLMTurnDone, ModelRequest


@pytest.fixture(autouse=True)
def _isolated_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))


def _frame(seq: int) -> dict[str, Any]:
    return {
        "op": 0,
        "s": seq,
        "t": "C2C_MESSAGE_CREATE",
        "d": {
            "id": f"m{seq}",
            "author": {"user_openid": "owner"},
            "content": f"question {seq}",
            "timestamp": datetime.now(UTC).isoformat(),
            "message_type": 0,
        },
    }


async def _wait_for(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(15):
        while not condition():
            await asyncio.sleep(0.01)


async def test_assembled_channel_commits_before_cursor_even_when_unbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only replace online setup and network sends; exercise production callback wiring."""
    from agent_bridge.assembly import build_runtime
    from agent_bridge.protocols.im.credentials import CredentialStore
    from agent_bridge.runtime_config import resolve_bridge_runtime_config
    from agent_bridge.settings import BridgeSettings

    from runtime_config import credential_source_for_mode

    ready: asyncio.Future[QQWebSocket] = asyncio.get_running_loop().create_future()
    post = AsyncMock(return_value={"id": "feedback"})

    async def bootstrap(adapter: QQAdapter, loop: Any, api: Any) -> None:
        api.post_c2c_message = post
        callbacks = adapter._make_ws_callbacks(api, object())
        callbacks.set_session("gateway", 8)
        callbacks.on_connected()
        ready.set_result(QQWebSocket(callbacks))

    monkeypatch.setattr(QQAdapter, "_start_websocket", bootstrap)
    settings = BridgeSettings(
        sessions_dir=tmp_path / "sessions",
        personas_dir=tmp_path / "personas",
        im_state_path=tmp_path / "state.json",
        im_credentials_dir=tmp_path / "creds",
        im_resume_dir=tmp_path / "resume",
        im_reference_alias_path=tmp_path / "aliases.json",
        memory_enabled=False,
        im_enabled=True,
    )
    CredentialStore(settings.im_credentials_dir).save(
        ImCredential("qq", "owner", "mock", "unused", "owner")
    )
    runtime = build_runtime(
        settings,
        runtime_config=resolve_bridge_runtime_config(credential_source_for_mode("env-only")),
    )
    im = runtime.im_runtime
    assert im is not None
    try:
        im.start()
        ws = await asyncio.wait_for(ready, 10)
        frame = _frame(9)
        await asyncio.to_thread(ws._dispatch_payload, frame)
        await asyncio.to_thread(ws._dispatch_payload, frame)
        await _wait_for(lambda: post.await_count == 1)
        path = tmp_path / "im-inbox" / "inbox.db"
        assert path.is_file()
        with closing(sqlite3.connect(path)) as db:
            await _wait_for(
                lambda: db.execute("SELECT phase FROM batches").fetchall() == [("unbound",)]
            )
            assert db.execute("SELECT count(*),count(payload) FROM sources").fetchone() == (1, 0)
        post.assert_awaited_once()
    finally:
        await im.stop()
        runtime.close()


class _Exchange:
    """Keep only the fake model and QQ HTTP observations across Bridge restarts."""

    context_window = 128_000

    def __init__(self, root: Path) -> None:
        self.root = root
        self.inbox = root / "inbox.db"
        self.release = threading.Event()
        self.requests: list[ModelRequest] = []
        self.sent: list[tuple[str, str, str]] = []

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.requests.append(request)
        assert self.release.wait(20)
        yield LLMTextDelta(text="answer")
        yield LLMTurnDone(stop_reason="end_turn")

    async def post(self, chat: str, msg: Any, *, keyboard: Any) -> dict[str, str]:
        self.sent.append((chat, msg.msg_id, msg.markdown.content if msg.markdown else msg.content))
        return {"id": f"reply-{len(self.sent)}"}

    @asynccontextmanager
    async def connected(self) -> AsyncIterator[QQWebSocket]:
        runtime, manager, engine = make_runtime(self.root, lambda _: cast(LanguageModel, self))
        if not manager.exists("room"):
            manager.create("default", runtime.default_model, session_id="room")
        service = SessionRequestService(runtime)
        router = IMRouter(
            SessionBridge(runtime),
            "default",
            runtime.default_model,
            request_service=service,
            reply_db=self.root / "replies.db",
        )
        service.add_output_listener(router.on_runtime_event)
        service.add_terminal_listener(router.on_runtime_terminal)
        state = IMStateStore(self.root / "im.json", session_created_at=manager.reader.created_at)
        key = IMBindingKey("qq", "owner", "c2c", "owner")
        if state.get_binding(key) is None:
            state.set_binding(key, "room")
        im = IMRuntime(
            router=router,
            credentials=CredentialStore(base_dir=self.root / "credentials"),
            resume_base_dir=self.root / "resume",
            state_store=state,
            session_exists=manager.exists,
            lookup_input_source=service.lookup_human_source,
            inbox_path=self.inbox,
        )
        adapter = QQAdapter(
            ImCredential("qq", "owner", "mock", "unused", "owner"), self.root / "resume", state
        )
        im._event_loop = asyncio.get_running_loop()
        im._providers[("qq", "owner")] = adapter
        im._attach_inbox(adapter)
        # Skip only live networking and select a single static reply for exact dispatch counts.
        api = Mock(post_c2c_message=self.post)
        adapter._api = api
        adapter.open_text_stream = Mock(return_value=None)  # type: ignore[method-assign]
        callbacks = adapter._make_ws_callbacks(api, object())
        if callbacks.get_session() == (None, None):
            callbacks.set_session("gateway", 8)
        ws = QQWebSocket(callbacks)
        engine.start()
        try:
            await asyncio.to_thread(callbacks.on_connected)
            yield ws
        finally:
            self.release.set()
            await im.stop()
            engine.stop()
            manager.close()

    def drained(self) -> bool:
        with closing(sqlite3.connect(self.inbox)) as db:
            return db.execute("SELECT 1 FROM batches WHERE pending=1 LIMIT 1").fetchone() is None

    def delivered(self, total: int) -> bool:
        if len(self.sent) < total:
            return False
        with closing(sqlite3.connect(self.root / "replies.db")) as db:
            row = db.execute("SELECT count(*) FROM reply_parts WHERE state='delivered'").fetchone()
            return bool(row[0] >= total)

    def verify(self, *seqs: int) -> None:
        """Check independent facts instead of inferring execution from the gateway cursor."""
        binding = IMStateStore(self.root / "im.json").get_binding(
            IMBindingKey("qq", "owner", "c2c", "owner")
        )
        assert binding is not None
        sources = platform_message_keys(binding, tuple(f"m{seq}" for seq in seqs))
        ids = [user_message_id(source) for source in sources]
        events = JsonlSessionStore(self.root / "sessions").load("room").events
        receipts = [event for event in events if event.type == "user_input_received"]
        assert [event.uuid for event in receipts] == ids
        assert [event.payload["content"] for event in receipts] == [
            f"question {seq}" for seq in seqs
        ]
        assert [event.meta["input_source"]["platform_message_keys"] for event in receipts] == [
            [source] for source in sources
        ]
        assert [
            mid
            for event in events
            if event.type == "input_applied"
            for mid in event.payload["message_ids"]
        ] == ids
        assert len(self.requests) == len(ids)
        assert self.sent == [("owner", f"m{seq}", "answer") for seq in seqs]
        runs = [event.meta["run_id"] for event in receipts]
        assert [event.meta["run_id"] for event in events if event.type == "run_started"] == runs
        terminals = [event for event in events if event.type == "run_terminal"]
        assert [event.meta["run_id"] for event in terminals] == runs
        assert all(event.payload["status"] == "completed" for event in terminals)


@pytest.mark.parametrize("failure", ["none", "once", "until_restart"])
async def test_gateway_replay_before_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    exchange = _Exchange(tmp_path)
    exchange.release.set()
    failed = threading.Event()

    def flaky(*args: Any, **kwargs: Any) -> Event | None:
        if failure == "until_restart" or (failure == "once" and not failed.is_set()):
            failed.set()
            raise PermissionError("first receipt lookup unavailable")
        return confirmed_input_event(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(request_service, "confirmed_input_event", flaky)
        async with exchange.connected() as ws:
            first = _frame(9)
            await asyncio.to_thread(ws._dispatch_payload, first)
            assert ws._cb.get_session() == ("gateway", 9)
            if failure != "none":
                await _wait_for(failed.is_set)
            await asyncio.to_thread(ws._dispatch_payload, first)
            if failure == "until_restart":
                assert not exchange.drained()
                assert not exchange.requests and not exchange.sent
            else:
                await _wait_for(lambda: exchange.delivered(1) and exchange.drained())

    async with exchange.connected() as ws:
        # READY alone must recover the unsubmitted message, even if QQ never replays it.
        assert ws._cb.get_session() == ("gateway", 9)
        await _wait_for(lambda: exchange.delivered(1) and exchange.drained())
        await asyncio.to_thread(ws._dispatch_payload, first)
        await asyncio.to_thread(ws._dispatch_payload, _frame(10))
        await _wait_for(lambda: exchange.delivered(2) and exchange.drained())
    exchange.verify(9, 10)


@pytest.mark.parametrize(
    "unavailable", [0, 1, 2, None], ids=["first", "second", "later", "restart"]
)
async def test_gateway_recovers_lost_receipt_without_repeating_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unavailable: int | None
) -> None:
    exchange = _Exchange(tmp_path)
    committed: list[InputReceipt] = []
    checks = 0
    wait = InputTicket.wait

    def lose_ack(ticket: InputTicket, timeout: float | None = None) -> InputReceipt:
        committed.append(wait(ticket, timeout))
        raise OSError("lost ACK after journal commit")

    def recheck(*args: Any, **kwargs: Any) -> Event | None:
        nonlocal checks
        if committed:
            checks += 1
            if unavailable is None or checks <= unavailable:
                raise PermissionError("receipt temporarily unavailable")
        return confirmed_input_event(*args, **kwargs)

    monkeypatch.setattr(InputTicket, "wait", lose_ack)
    with monkeypatch.context() as patch:
        patch.setattr(request_service, "confirmed_input_event", recheck)
        async with exchange.connected() as ws:
            frame = _frame(9)
            await asyncio.to_thread(ws._dispatch_payload, frame)
            if unavailable is None:
                await _wait_for(lambda: checks >= 2)
            else:
                await _wait_for(lambda: checks > unavailable and exchange.drained())
            # The model was deliberately held until the ACK and its rechecks finished.
            # The old router discarded the target and told the user to retry.
            await asyncio.to_thread(ws._dispatch_payload, frame)
            exchange.release.set()
            await _wait_for(lambda: exchange.delivered(1))
            if unavailable is None:
                assert not exchange.drained()

    if unavailable is None:
        # The reply reached QQ even though intake still had an uncertain receipt.
        # Reconciliation must not repeat the run or the external send.
        async with exchange.connected() as ws:
            await asyncio.to_thread(ws._dispatch_payload, frame)
            await _wait_for(exchange.drained)
    assert len(committed) == 1
    exchange.verify(9)
