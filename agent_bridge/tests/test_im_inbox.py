"""QQ intake is durable before the SDK cursor, but is not a session receipt."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent.session_requests.errors import SessionRequestError
from agent_bridge.protocols.im.coalescing import combine_events
from agent_bridge.protocols.im.coordinator import IMBindingBusyError, IMBindingCoordinator
from agent_bridge.protocols.im.credentials import CredentialStore
from agent_bridge.protocols.im.event import InboundEvent
from agent_bridge.protocols.im.inbox import RECOVERY_SECONDS, Inbox, Intake, MergeWindow
from agent_bridge.protocols.im.intake import IntakeWorker
from agent_bridge.protocols.im.reply_segments import platform_message_keys
from agent_bridge.protocols.im.router import IMRouter
from agent_bridge.protocols.im.runtime import IMRuntime
from agent_bridge.protocols.im.state import IMBindingKey, IMStateStore
from qqbot_agent_sdk.event_parser import EventParser

KEY = IMBindingKey("qq", "owner", "c2c", "owner")


def message(mid: str, *, photo: bool = False) -> InboundEvent:
    raw: dict[str, Any] = {
        "author": {"user_openid": "owner"},
        "id": mid,
        "message_type": 0,
        "timestamp": datetime.now(UTC).isoformat(),
        "content": "" if photo else f"text {mid}",
    }
    if photo:
        raw["attachments"] = [
            {
                "url": f"https://example.invalid/{mid}.png",
                "filename": f"{mid}.png",
                "content_type": "image/png",
            }
        ]
    event = EventParser.parse("C2C_MESSAGE_CREATE", raw)
    assert event is not None
    return event


def test_restart_keeps_attachment_order_and_deadline(tmp_path: Path) -> None:
    now = 100.0
    state = IMStateStore(tmp_path / "state.json")
    binding = state.set_binding(KEY, "s")
    path = tmp_path / "inbox.db"
    inbox = Inbox(path, clock=lambda: now, monotonic=lambda: now)
    first = message("a", photo=True)
    inbox.append(KEY, binding, first)
    now += 2
    inbox.append(KEY, binding, first)
    assert inbox.take("qq", "owner") == MergeWindow(KEY, 1.0)  # Duplicate cannot extend the batch.
    inbox.append(KEY, binding, message("b", photo=True))
    now += 2
    inbox = Inbox(path, clock=lambda: now, monotonic=lambda: now)
    assert inbox.take("qq", "owner") == MergeWindow(KEY, 1.0)
    inbox.append(KEY, binding, message("caption"))
    inbox.append(KEY, binding, message("after"))
    first_batch = inbox.take("qq", "owner")
    assert isinstance(first_batch, Intake)
    assert [e.message_id for e in first_batch.events] == ["a", "b", "caption"]
    merged = combine_events(first_batch.events)
    assert merged.content == "text caption" and merged.message_id == "caption"
    assert [part.filename for part in merged.attachments] == ["a.png", "b.png"]
    inbox.before_submit(first_batch.id)
    inbox = Inbox(path, clock=lambda: now)
    pending = inbox.take("qq", "owner")
    assert isinstance(pending, Intake) and pending.phase == "checking"
    inbox.finish(pending.id, "received")
    inbox.append(KEY, binding, first)
    last = inbox.take("qq", "owner")
    assert isinstance(last, Intake) and [e.message_id for e in last.events] == ["after"]
    inbox.retire("qq", "owner")
    assert inbox.take("qq", "owner") is None
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(payload) FROM sources").fetchone() == (0,)


def test_late_caption_and_rebinding_close_previous_batch(tmp_path: Path) -> None:
    now = 10.0
    state = IMStateStore(tmp_path / "state.json")
    binding = state.set_binding(KEY, "s")
    inbox = Inbox(tmp_path / "inbox.db", clock=lambda: now, monotonic=lambda: now)
    inbox.append(KEY, binding, message("a", photo=True))
    now += 3
    inbox.append(KEY, binding, message("late"))
    inbox.append(KEY, binding, message("b", photo=True))
    state.set_binding(KEY, "another")
    rebound = state.set_binding(KEY, "s")
    inbox.append(KEY, rebound, message("new"))
    for mid in ("a", "late", "b", "new"):
        batch = inbox.take("qq", "owner")
        assert isinstance(batch, Intake)
        assert [e.message_id for e in batch.events] == [mid]
        assert batch.matches(rebound) == (mid == "new")
        inbox.finish(batch.id, "closed")


async def test_failed_intake_is_not_a_receipt_or_an_invitation_to_execute_again(
    tmp_path: Path,
) -> None:
    now = 1.0
    store = IMStateStore(tmp_path / "state.json")
    binding = store.set_binding(KEY, "s")
    inbox = Inbox(tmp_path / "inbox.db", clock=lambda: now)
    inbox.append(KEY, binding, message("notice"))
    item = inbox.take("qq", "owner")
    assert isinstance(item, Intake)
    inbox.before_submit(item.id)
    now += 20
    provider = MagicMock(type="qq", bind_id="owner", send=AsyncMock())
    provider.status.return_value = "active"
    process = AsyncMock(side_effect=[PermissionError(), PermissionError(), "received"])
    worker = IntakeWorker(
        inbox, provider, store, IMBindingCoordinator(), lambda: True, process, AsyncMock()
    )
    await asyncio.wait_for(worker._drain(), 5)
    assert process.await_count == 3
    provider.send.assert_awaited_once()
    notice = provider.send.await_args.args[0]
    assert "不要重复发送" in notice.text and notice.reply_to_message_id == "notice"
    assert inbox.take("qq", "owner") is None


async def test_merge_reservation_survives_until_timeout_or_shutdown(tmp_path: Path) -> None:
    state = IMStateStore(tmp_path / "state.json")
    binding = state.set_binding(KEY, "s")
    inbox = Inbox(tmp_path / "inbox.db", window=30)
    inbox.append(KEY, binding, message("image", photo=True))
    coordinator = IMBindingCoordinator()
    provider = MagicMock(type="qq", bind_id="owner")
    provider.status.return_value = "active"
    worker = IntakeWorker(
        inbox, provider, state, coordinator, lambda: True, AsyncMock(), AsyncMock()
    )
    worker.online()
    try:
        async with asyncio.timeout(5):
            while not coordinator.has_pending_turn(KEY):
                await asyncio.sleep(0.01)
        with pytest.raises(IMBindingBusyError):
            async with coordinator.try_mutation(KEY):
                pytest.fail("unexpected switch")
    finally:
        await asyncio.gather(*worker.halt(), return_exceptions=True)
    assert not coordinator.has_pending_turn(KEY)
    assert isinstance(inbox.take("qq", "owner"), MergeWindow)


async def test_broken_reply_store_does_not_block_bridge_startup(tmp_path: Path) -> None:
    path = tmp_path / "broken.db"
    path.write_bytes(b"bad db" * 30)
    provider = MagicMock(type="qq", bind_id="owner", send=AsyncMock())
    router = IMRouter(MagicMock(), "p", "m", reply_db=path)
    with pytest.raises(sqlite3.DatabaseError):
        await router.recover_replies(provider, lambda _: True)
    provider.send.assert_not_awaited()
    assert path.read_bytes() == b"bad db" * 30


def test_corrupt_intake_does_not_pin_the_next_event(tmp_path: Path) -> None:
    state = IMStateStore(tmp_path / "state.json")
    binding = state.set_binding(KEY, "s")
    inbox = Inbox(tmp_path / "inbox.db")
    inbox.append(KEY, binding, message("bad"))
    inbox.append(KEY, binding, message("good"))
    with closing(sqlite3.connect(inbox.path)) as db:
        db.execute("UPDATE sources SET payload='bad' WHERE id=1")
        db.commit()
    with pytest.raises(ValueError, match="quarantined"):
        inbox.take("qq", "owner")
    item = inbox.take("qq", "owner")
    assert isinstance(item, Intake) and item.events[0].message_id == "good"


@pytest.mark.parametrize("rebound", [False, True])
async def test_storage_retry_preserves_first_arrival_and_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rebound: bool
) -> None:
    now = 20.0
    store = IMStateStore(tmp_path / "state.json")
    original = store.set_binding(KEY, "s")
    inbox = Inbox(tmp_path / "inbox.db", clock=lambda: now)
    provider = MagicMock(type="qq", bind_id="owner")
    provider.status.return_value = "degraded"
    worker = IntakeWorker(
        inbox, provider, store, IMBindingCoordinator(), lambda: True, AsyncMock(), AsyncMock()
    )
    event = message("retry")
    with monkeypatch.context() as patch:
        patch.setattr(inbox, "append", MagicMock(side_effect=OSError("storage unavailable")))
        with pytest.raises(OSError):
            worker.accept(event)
    if rebound:
        store.set_binding(KEY, "different")
        store.set_binding(KEY, "s")
    now += RECOVERY_SECONDS
    worker.accept(event)
    item = inbox.take("qq", "owner")
    assert isinstance(item, Intake) and item.arrived == 20.0
    assert item.matches(original)
    assert item.matches(store.get_binding(KEY)) != rebound
    worker.halt()


def test_unrelated_history_never_scanned_for_next_intake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = IMStateStore(tmp_path / "state.json")
    binding = state.set_binding(KEY, "s")
    inbox = Inbox(tmp_path / "inbox.db")
    original = sqlite3.connect
    steps = []
    for total in (10, 1000, 10000):
        with closing(original(inbox.path)) as db:
            inbox.append(KEY, binding, message(f"seed-{total}"))
            record = db.execute("SELECT id, owner FROM batches WHERE pending=1").fetchone()
            assert record is not None
            inbox.finish(record[0], "received")
            db.executemany(
                """INSERT INTO batches(owner,chat,arrived,ready,tick,clock_id,phase,pending)
                   VALUES(?,'past',0,0,0,'old','received',0)""",
                [(record[1],)] * total,
            )
            db.commit()
        inbox.append(KEY, binding, message(str(total)))
        count = 0

        def tick() -> int:
            nonlocal count
            count += 1
            return 0

        def monitored(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            connection: sqlite3.Connection = original(*args, **kwargs)
            connection.set_progress_handler(tick, 1)
            return connection

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", monitored)
            pending = inbox.take("qq", "owner")
        assert isinstance(pending, Intake) and pending.events[-1].message_id == str(total)
        steps.append(count)
        inbox.finish(pending.id, "received")
    assert max(steps) < 500 and steps[-1] <= steps[0] + 10, steps


@pytest.mark.parametrize("condition", ["expired", "unknown", "rejected", "partial", "changed"])
async def test_durable_admission_boundaries(tmp_path: Path, condition: str) -> None:
    created = datetime.now(UTC) - timedelta(days=1)
    state = IMStateStore(tmp_path / "state.json", session_created_at=lambda _: created)
    binding = state.set_binding(KEY, "s")
    source = platform_message_keys(binding, ("old",))[0]
    now = 100.0
    inbox = Inbox(tmp_path / "inbox.db", clock=lambda: now)
    inbox.append(KEY, binding, message("old", photo=True))
    inbox.append(KEY, binding, message("caption"))
    batch = inbox.take("qq", "owner")
    assert isinstance(batch, Intake)
    seen = MagicMock(
        side_effect=lambda sid, key, **kw: (
            object() if condition == "partial" and key == source else None
        )
    )
    router = MagicMock(handle_inbound=AsyncMock())
    im = IMRuntime(
        router,
        CredentialStore(base_dir=tmp_path / "creds"),
        tmp_path / "resume",
        state_store=state,
        lookup_input_source=seen,
        session_exists=lambda _: True,
    )
    im._inbox = inbox
    provider = MagicMock(type="qq", bind_id="owner", send=AsyncMock())
    im._providers[("qq", "owner")] = provider
    if condition == "expired":
        now += RECOVERY_SECONDS
        assert await im._admit_durable(provider, batch) == "expired"
    elif condition == "unknown":
        seen.side_effect = PermissionError("read")
        with pytest.raises(PermissionError):
            await im._admit_durable(provider, batch)
    elif condition == "rejected":
        router.handle_inbound.side_effect = SessionRequestError("bad_reference", "invalid")
        assert await im._admit_durable(provider, batch) == "rejected"
        provider.send.assert_awaited_once()
        return
    elif condition == "partial":
        assert await im._admit_durable(provider, batch) == "received"
        assert router.handle_inbound.await_args.kwargs["source_message_ids"] == ("caption",)
        assert not router.handle_inbound.await_args.args[1].attachments
        return
    else:
        created = datetime.now(UTC)
        assert await im._admit_durable(provider, batch) == "target_invalid"
    router.handle_inbound.assert_not_awaited()
    provider.send.assert_not_awaited()
