import base64
import json
import threading
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from agent.attachments import AttachmentStore
from agent.runtime import SessionBusyError
from agent.session_delivery import SessionDeliveryStore
from agent.sessions.access.service import ConversationAccessError, ConversationAccessService
from agent.sessions.events import EventType
from agent.sessions.manager import SessionManager
from agent.sessions.navigation.index import DirectoryPage
from agent.tools.builtin.conversation_access.delivery import SendConversationMessageTool
from agent.tools.registry import ToolRegistry
from agent_bridge.protocols.im.provider import OutboundSendResult
from agent_bridge.protocols.im.state import IMStateReadError
from agent_bridge.session_delivery.service import SessionDeliveryService

from agent import Event, JsonlSessionStore, Session, SessionMetadataStore


@pytest.fixture
def service(tmp_path: Path) -> SessionDeliveryService:
    store = JsonlSessionStore(tmp_path / "sessions")
    for sid in ("source", "target"):
        store.create(Session.new(sid, "default", "test/model", session_id=sid))
    presence = SimpleNamespace(
        destination_id="qq-owner",
        session_id="target",
        binding_id="original",
        session_created_at=store.session_head("target").created_at,
        im_type="qq",
        chat_scope="c2c",
        chat_id="owner",
        provider_bind_id="owner",
        online=True,
        last_interaction_at=None,
    )
    runtime = SimpleNamespace(
        settings=SimpleNamespace(sessions_dir=tmp_path / "sessions"),
        persistent_session_manager=SessionManager(
            store, metadata_store=SessionMetadataStore(tmp_path / "metadata.json")
        ),
        im_runtime=SimpleNamespace(
            presence_snapshots=lambda: [presence],
            send_proactive=Mock(return_value=OutboundSendResult("delivered", "provider-id")),
        ),
        agent_runtime=SimpleNamespace(
            try_reserve_session_mutation=lambda _: nullcontext(),
            offer_session_receipt=lambda *_: False,
        ),
        attachment_store=None,
        notification_service=None,
    )
    return SessionDeliveryService(runtime)  # type: ignore[arg-type]


def submit(service: SessionDeliveryService) -> dict[str, Any]:
    return service.submit(
        {
            "__agent_friend_current_session_id": "source",
            "__agent_friend_run_id": "wake",
            "__agent_friend_tool_call_id": "call",
            "target_session_id": "target",
            "content": "Prepared content",
            "notify_im": True,
            "destination_id": "qq-owner",
        }
    )


def test_source_reference_requires_actual_read_by_current_caller(
    service: SessionDeliveryService,
) -> None:
    manager = service.runtime.persistent_session_manager
    manager.append_delivered_message(
        "target",
        delivery_id="original",
        content="原始结果",
        source_session_id="source",
        source_run_id="previous",
    )
    access = ConversationAccessService(manager._store)
    service.source_was_read = access.has_read_message
    message = next(
        e for e in manager.query("target").active_events if e.type == "assistant_message"
    )
    args = {
        "__agent_friend_current_session_id": "source",
        "__agent_friend_run_id": "wake",
        "__agent_friend_tool_call_id": "share",
        "target_session_id": "target",
        "content": "更新",
        "source_messages": [{"session_id": "target", "message_id": message.uuid}],
    }
    with pytest.raises(ConversationAccessError, match="来源未读取"):
        service.submit(args)
    access.read_conversation(session_id="target", current_session_id="other")
    with pytest.raises(ConversationAccessError):
        service.submit(args)
    access.read_conversation(session_id="target", current_session_id="source")
    result = service.submit(args)
    assert (
        service.store.get(result["delivery_id"])["request"]["source_messages"]
        == args["source_messages"]
    )


@pytest.mark.parametrize(
    ("source", "options", "expected"),
    [
        ("inner", {}, "delivered"),
        ("inner", {"notify_im": False}, "not_requested"),
        ("source", {}, "not_requested"),
    ],
)
def test_default_notification_depends_on_origin(
    service: SessionDeliveryService, source: str, options: dict[str, bool], expected: str
) -> None:
    service.runtime.persistent_session_manager.create(
        "default", "test/model", session_id="inner", origin_kind="inner_world"
    )
    args = {
        "__agent_friend_current_session_id": source,
        "__agent_friend_run_id": "wake",
        "__agent_friend_tool_call_id": "call",
        "target_session_id": "target",
        "content": "Prepared",
        **options,
    }
    row = service.submit(args)
    service.deliver_pending()
    receipt = service.store.get(row["delivery_id"])
    assert (receipt["conversation_state"], receipt["im_state"]) == ("committed", expected)
    im = service.runtime.im_runtime
    assert im is not None
    assert im.send_proactive.call_count == int(expected == "delivered")  # type: ignore[attr-defined]
    im.presence_snapshots = lambda: ()  # type: ignore[method-assign]
    assert service.submit(args)["delivery_id"] == row["delivery_id"]


@pytest.mark.parametrize("im_unreadable", [False, True])
def test_default_binding_lost_still_keeps_desktop_message(
    service: SessionDeliveryService, im_unreadable: bool
) -> None:
    service.runtime.persistent_session_manager.create(
        "default", "test/model", session_id="inner", origin_kind="inner_world"
    )
    row = service.submit(
        {
            "__agent_friend_current_session_id": "inner",
            "__agent_friend_run_id": "w",
            "__agent_friend_tool_call_id": "a",
            "target_session_id": "target",
            "content": "new",
        }
    )
    presence = Mock(return_value=(), side_effect=IMStateReadError() if im_unreadable else None)
    service.runtime.im_runtime.presence_snapshots = presence  # type: ignore[union-attr,method-assign]
    service.deliver_pending()
    receipt = service.store.get(row["delivery_id"])
    assert (receipt["conversation_state"], receipt["im_state"]) == ("committed", "failed")
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]


@pytest.mark.parametrize("outcome", ["delivered", "failed", "unknown"])
def test_im_result_is_separate_from_committed_message_and_never_resent(
    service: SessionDeliveryService, outcome: str
) -> None:
    service.runtime.im_runtime.send_proactive.return_value = OutboundSendResult(outcome)  # type: ignore[union-attr,arg-type]
    row = submit(service)
    service.deliver_pending()
    receipt = service.store.get(row["delivery_id"])
    assert receipt["conversation_state"] == "committed"
    assert receipt["im_state"] == outcome
    service.deliver_pending()
    service.runtime.im_runtime.send_proactive.assert_called_once()  # type: ignore[union-attr]
    events = service.runtime.persistent_session_manager.open("target").events
    assert len([e for e in events if e.type == "assistant_message"]) == 1


def test_paused_contact_cancels_stale_queue_even_after_resume(
    service: SessionDeliveryService,
) -> None:
    row = submit(service)
    stale = service.store.get(row["delivery_id"])
    service.store.cancel_source("source")
    service._deliver(stale)
    assert service.store.get(row["delivery_id"])["conversation_state"] == "cancelled"
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]
    assert not any(
        e.type == "assistant_message"
        for e in service.runtime.persistent_session_manager.open("target").events
    )


def test_binding_change_keeps_receipt_without_redirect(service: SessionDeliveryService) -> None:
    row = submit(service)
    service.runtime.im_runtime.presence_snapshots = lambda: ()  # type: ignore[union-attr,method-assign]
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["conversation_state"] == "committed"
    assert service.store.get(row["delivery_id"])["im_state"] == "failed"
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]


def test_unavailable_writer_never_authorizes_im_and_legacy_sent_row_repairs_after_expiry(
    service: SessionDeliveryService,
) -> None:
    row = submit(service)
    service.runtime.agent_runtime.try_reserve_session_mutation = Mock(  # type: ignore[union-attr,method-assign]
        side_effect=SessionBusyError("target")
    )
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["conversation_state"] == "queued"
    assert service.store.get(row["delivery_id"])["im_state"] == "pending"
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]
    with service.store.connection() as db:
        db.execute(
            "UPDATE deliveries SET expires_at=?,im_state='delivered'",
            ((datetime.now(UTC) - timedelta(hours=2)).isoformat(),),
        )
    service.store = SessionDeliveryStore(service.store.path)
    service.runtime.agent_runtime.try_reserve_session_mutation = lambda _: nullcontext()  # type: ignore[union-attr,method-assign]
    service.deliver_pending()
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["conversation_state"] == "committed"
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]
    messages = [
        e
        for e in service.runtime.persistent_session_manager.open("target").events
        if e.type == "assistant_message"
    ]
    assert len(messages) == 1


def test_deleted_source_purges_retained_prepared_body(service: SessionDeliveryService) -> None:
    row = submit(service)
    service.store.forget_session("source")
    assert service.store.pending() == []
    with pytest.raises(ValueError, match="delivery_not_found"):
        service.store.get(row["delivery_id"])


@pytest.mark.parametrize("change", ["reconnect", "rebound", "recreated", "missing"])
def test_share_freezes_original_identity_across_restart(
    service: SessionDeliveryService, change: str
) -> None:
    im = cast(Any, service.runtime.im_runtime)
    presence = im.presence_snapshots()[0]
    presence.online = False
    did = submit(service)["delivery_id"]
    service.deliver_pending()
    original_created_at = presence.session_created_at
    if change == "rebound":
        presence.binding_id = "returned-to-original-account"
    elif change == "recreated":
        presence.session_created_at += timedelta(seconds=1)
    elif change == "missing":
        presence.binding_id = None
    presence.online = True
    restarted = SessionDeliveryService(service.runtime)
    assert submit(restarted)["delivery_id"] == did
    restarted.deliver_pending()
    restarted.deliver_pending()
    saved = restarted.store.get(did)
    assert saved["conversation_state"] == "committed"
    for public in (saved, saved["request"], restarted.store.recent("source")[0]):
        assert "im_binding_id" not in public and "target_created_at" not in public
    assert "binding_id" not in restarted.destinations()[0]
    if change == "reconnect":
        assert saved["im_state"] == "delivered"
        im.send_proactive.assert_called_once()
        assert im.send_proactive.call_args.kwargs["expected_binding_id"] == "original"
        assert im.send_proactive.call_args.kwargs["expected_created_at"] == original_created_at
    else:
        im.send_proactive.assert_not_called()
        assert (saved["im_state"], saved["error"]) == ("failed", "binding_changed")


def test_queued_share_cannot_write_to_recreated_session(service: SessionDeliveryService) -> None:
    did = submit(service)["delivery_id"]
    manager = service.runtime.persistent_session_manager
    manager.delete("target")
    manager.create("default", "test/model", session_id="target")
    service.deliver_pending()
    assert service.store.get(did)["conversation_state"] == "failed"
    assert not any(e.type == "assistant_message" for e in manager.open("target").events)
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]


def test_first_contact_freezes_binding_only_when_target_selected(
    service: SessionDeliveryService,
) -> None:
    im = cast(Any, service.runtime.im_runtime)
    presence = im.presence_snapshots()[0]
    manager = service.runtime.persistent_session_manager
    manager.archive("source")
    manager.create("default", "test/model", session_id="inner", origin_kind="inner_world")
    service.may_introduce = lambda *_: True
    did = service.submit(
        {
            "__agent_friend_current_session_id": "inner",
            "__agent_friend_run_id": "wake",
            "__agent_friend_tool_call_id": "hello",
            "content": "Hello",
        }
    )["delivery_id"]
    assert service.store.get(did, include_identity=True)["im_binding_id"] is None
    presence.binding_id = "at-selection"
    presence.online = False
    service.deliver_pending()
    row = service.store.get(did, include_identity=True)
    assert row["im_binding_id"] == "at-selection"
    assert row["im_state"] == "pending"
    presence.binding_id = "rebound"
    presence.online = True
    restarted = SessionDeliveryService(service.runtime)
    restarted.deliver_pending()
    assert restarted.store.get(did)["error"] == "binding_changed"
    im.send_proactive.assert_not_called()


def test_first_contact_reads_one_verified_target_and_never_scans_on_a_hit(
    service: SessionDeliveryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = service.runtime.persistent_session_manager
    directory = manager.directory
    assert directory is not None
    manager.archive("source")
    manager.create("default", "test/model", session_id="inner", origin_kind="inner_world")
    directory.ensure_current()
    monkeypatch.setattr(manager, "list", Mock(side_effect=AssertionError("full list")))
    page = Mock(wraps=directory.page)
    monkeypatch.setattr(directory, "page", page)
    target, archived = service._first_conversation()
    assert target and target.session_id == "target" and not archived
    page.assert_called_once_with(scope="active", limit=1)
    manager.archive("target")
    assert service._first_conversation() == (None, True)
    page.assert_called_with(scope="archived", limit=1)


def test_empty_or_outdated_directory_cannot_authorize_a_greeting(
    service: SessionDeliveryService, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = service.runtime.persistent_session_manager
    directory = manager.directory
    assert directory is not None
    manager.archive("source")
    directory.ensure_current()
    cached = directory.page(scope="active", limit=1)
    assert cached.items[0].session_id == "target"
    manager.archive("target")
    for stale_page in (cached, DirectoryPage([], None, None, "empty", 0)):
        monkeypatch.setattr(directory, "page", Mock(return_value=stale_page))
        assert service._first_conversation() == (None, True)


def test_late_binding_check_cannot_erase_concurrent_delivery(
    service: SessionDeliveryService,
) -> None:
    did = submit(service)["delivery_id"]
    im = cast(Any, service.runtime.im_runtime)

    def recheck() -> tuple[()]:
        assert service.store.claim_im(did)
        service.store.update(did, im_state="delivered", provider_receipt="other-worker")
        return ()

    im.presence_snapshots = recheck
    service.deliver_pending()
    saved = service.store.get(did)
    assert (saved["im_state"], saved["provider_receipt"], saved["error"]) == (
        "delivered",
        "other-worker",
        None,
    )
    im.send_proactive.assert_not_called()


@pytest.mark.parametrize("after_commit", [False, True])
def test_platform_receipt_failure_only_retries_recording(
    service: SessionDeliveryService, monkeypatch: pytest.MonkeyPatch, after_commit: bool
) -> None:
    did = submit(service)["delivery_id"]
    original = service.store.update
    interrupted = False

    def fail_once(key: str, **values: Any) -> None:
        nonlocal interrupted
        if values.get("im_state") == "delivered" and not interrupted:
            interrupted = True
            if after_commit:
                original(key, **values)
            raise OSError("receipt unavailable")
        original(key, **values)

    monkeypatch.setattr(service.store, "update", fail_once)
    service.deliver_pending()
    assert interrupted
    restarted = SessionDeliveryService(service.runtime)
    restarted.deliver_pending()
    assert restarted.store.get(did)["provider_receipt"] == "provider-id"
    service.runtime.im_runtime.send_proactive.assert_called_once()  # type: ignore[union-attr]


@pytest.mark.parametrize("im_state", ["delivered", "unknown"])
def test_legacy_external_fact_repairs_while_contact_is_paused(
    service: SessionDeliveryService, im_state: str
) -> None:
    did = submit(service)["delivery_id"]
    service.store.update(
        did, im_state=im_state, error="interrupted_send" if im_state == "unknown" else None
    )
    service.contact_allowed = lambda _: False
    service.cancel_source("source")
    restarted = SessionDeliveryService(service.runtime)
    restarted.contact_allowed = service.contact_allowed
    restarted.deliver_pending()
    row = restarted.store.get(did)
    assert (row["im_state"], row["conversation_state"], row["message_id"]) == (
        im_state,
        "committed",
        f"delivery-{did}",
    )
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]


def test_outbox_cannot_send_a_message_missing_from_the_session(
    service: SessionDeliveryService,
) -> None:
    did = submit(service)["delivery_id"]
    service.store.update(did, conversation_state="committed", message_id=f"delivery-{did}")
    service.deliver_pending()
    row = service.store.get(did)
    assert (row["im_state"], row["error"]) == ("failed", "delivery_identity_mismatch")
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]


@pytest.mark.parametrize("editing", [False, True])
def test_receipt_after_status_polls_with_or_without_real_editing(
    service: SessionDeliveryService,
    monkeypatch: pytest.MonkeyPatch,
    editing: bool,
) -> None:
    from agent.sessions import preparation

    manager = service.runtime.persistent_session_manager
    manager.prepare_execution("target")
    try:
        deadline = monotonic() + 4
        while manager.preparation_status("target") == "preparing":
            assert monotonic() < deadline
            threading.Event().wait(0.005)
        clock = monotonic()
        monkeypatch.setattr(preparation, "monotonic", lambda: clock)
        for i in range(396):
            clock += 10
            if editing and i % 3 == 2:
                assert manager.prepare_execution("target") == "ready"
            assert manager.preparation_status("target") == ("ready" if editing or i < 5 else "idle")
        row = submit(service)
        started = monotonic()
        service.deliver_pending()
        assert monotonic() - started < 3
        assert service.store.get(row["delivery_id"])["im_state"] == "delivered"
        assert manager.preparation_status("target") == "idle"
        assert not any(e.type == "user_input_received" for e in manager.open("target").events)
    finally:
        manager.close()


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("rebuild_index", [False, True])
def test_receipt_with_long_history_and_cold_index(
    service: SessionDeliveryService,
    prepared: bool,
    rebuild_index: bool,
) -> None:
    manager = service.runtime.persistent_session_manager
    store = cast(JsonlSessionStore, manager._store)
    now = datetime.now(UTC)
    kinds: tuple[EventType, ...] = ("user_message", "assistant_message")
    events = [
        Event(kind, f"{kind}-{i}", now, {"content": "fixed history " * 20})
        for i in range(256)
        for kind in kinds
    ]
    store.append_events("target", events)
    assert manager.reader.event("target", "assistant_message-255") is not None
    try:
        if prepared:
            manager.prepare_execution("target")
            until = monotonic() + 10
            while manager.preparation_status("target") == "preparing":
                assert monotonic() < until
                threading.Event().wait(0.01)
            assert manager.preparation_status("target") == "ready"
        if rebuild_index:
            store.discard_business_index("target")
        did = submit(service)["delivery_id"]
        started = monotonic()
        service.deliver_pending()
        assert monotonic() - started < 5
        assert service.store.get(did)["im_state"] == "delivered"
    finally:
        manager.close()


@pytest.mark.parametrize("action", ["expire", "pause", "mute"])
def test_recover_written_message_before_closing_unsent_im(
    service: SessionDeliveryService,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    notice: dict[str, Any],
) -> None:
    did = (service.submit(notice) if action == "mute" else submit(service))["delivery_id"]
    update = service.store.update

    def fail_receipt(key: str, **values: Any) -> None:
        if values.get("conversation_state") == "committed":
            raise RuntimeError("interrupted after journal fsync")
        update(key, **values)

    monkeypatch.setattr(service.store, "update", fail_receipt)
    with pytest.raises(RuntimeError, match="after journal"):
        service.deliver_pending()
    restarted = SessionDeliveryService(service.runtime)
    if action == "expire":
        with restarted.store.connection() as db:
            db.execute(
                "UPDATE deliveries SET expires_at=?",
                ((datetime.now(UTC) - timedelta(hours=1)).isoformat(),),
            )
    elif action == "mute":
        restarted.sync_update_events(_update_snapshot(1, notify=False))
        restarted.sync_update_events(_update_snapshot(2))
        assert restarted.pending_update_events() == []
    else:
        restarted.cancel_source("source")
    restarted.deliver_pending()
    row = restarted.store.get(did)
    assert (row["conversation_state"], row["message_id"], row["im_state"]) == (
        "committed",
        f"delivery-{did}",
        "cancelled",
    )
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]


def test_slow_im_does_not_block_next_receipt(service: SessionDeliveryService) -> None:
    entered, release = threading.Event(), threading.Event()
    im = cast(Any, service.runtime.im_runtime)
    sent: list[str] = []

    def platform(_dest: str, content: str, **_kwargs: Any) -> OutboundSendResult:
        sent.append(content)
        entered.set()
        assert release.wait(8)
        return OutboundSendResult("delivered", "ack")

    im.send_proactive.side_effect = platform
    service.start()
    try:
        submit(service)
        assert entered.wait(5)
        row = service.submit(
            {
                "__agent_friend_current_session_id": "source",
                "__agent_friend_run_id": "wake",
                "__agent_friend_tool_call_id": "next",
                "target_session_id": "target",
                "content": "second share",
                "notify_im": True,
                "destination_id": "qq-owner",
            }
        )
        deadline = monotonic() + 3
        while service.store.get(row["delivery_id"])["conversation_state"] != "committed":
            assert monotonic() < deadline
            release.wait(0.01)
        assert sent == ["Prepared content"]
        release.set()
        deadline = monotonic() + 5
        while service.store.get(row["delivery_id"])["im_state"] != "delivered":
            assert monotonic() < deadline
            threading.Event().wait(0.01)
        assert sent == ["Prepared content", "second share"]
    finally:
        release.set()
        service.stop()


@pytest.mark.parametrize("busy", [False, True])
def test_offline_submit_recovers_without_duplicate_send(
    service: SessionDeliveryService, busy: bool
) -> None:
    im = service.runtime.im_runtime
    assert im is not None
    presence = im.presence_snapshots()[0]
    presence.online = False  # type: ignore[misc]
    if busy:
        service.runtime.agent_runtime.try_reserve_session_mutation = Mock(  # type: ignore[union-attr,method-assign]
            side_effect=SessionBusyError("target")
        )
    row = submit(service)
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["im_state"] == "pending"
    im.send_proactive.assert_not_called()  # type: ignore[attr-defined]
    presence.online = True  # type: ignore[misc]
    if busy:
        service.deliver_pending()
        im.send_proactive.assert_not_called()  # type: ignore[attr-defined]
        service.runtime.agent_runtime.try_reserve_session_mutation = lambda _: nullcontext()  # type: ignore[union-attr,method-assign]
    service.deliver_pending()
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["im_state"] == "delivered"
    assert service.store.get(row["delivery_id"])["error"] is None
    im.send_proactive.assert_called_once()  # type: ignore[attr-defined]


@pytest.mark.parametrize("error", ["provider_unavailable", "runtime_stopped"])
def test_disconnect_between_presence_check_and_send_is_retried(
    service: SessionDeliveryService, error: str
) -> None:
    im = service.runtime.im_runtime
    assert im is not None
    im.send_proactive.side_effect = [  # type: ignore[attr-defined]
        OutboundSendResult("failed", error_kind=error),
        OutboundSendResult("delivered", "receipt"),
    ]
    row = submit(service)
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["im_state"] == "pending"
    service.deliver_pending()
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["im_state"] == "delivered"
    assert im.send_proactive.call_count == 2  # type: ignore[attr-defined]


@pytest.mark.parametrize("busy", [False, True])
def test_expiry_reports_failure_to_source_and_does_not_send_after_reconnect(
    service: SessionDeliveryService, busy: bool
) -> None:
    im = service.runtime.im_runtime
    assert im is not None
    im.presence_snapshots()[0].online = False  # type: ignore[misc]
    row = submit(service)

    def reserve(sid: str) -> Any:
        if busy and sid == "target":
            raise SessionBusyError("target")
        return nullcontext()

    service.runtime.agent_runtime.try_reserve_session_mutation = reserve  # type: ignore[union-attr,method-assign]
    service.deliver_pending()
    with service.store.connection() as db:
        db.execute(
            "UPDATE deliveries SET expires_at=?",
            ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),),
        )
    service.deliver_pending()
    im.presence_snapshots()[0].online = True  # type: ignore[misc]
    service.deliver_pending()
    saved = service.store.get(row["delivery_id"])
    assert saved["conversation_state"] == ("expired" if busy else "committed")
    assert saved["feedback_state"] == "delivered"
    assert saved["updated_at"]
    im.send_proactive.assert_not_called()  # type: ignore[attr-defined]
    messages = [
        e
        for e in service.runtime.persistent_session_manager.open("source").events
        if e.type == "assistant_message"
    ]
    assert len(messages) == 1
    assert "IM 未发送" in messages[0].payload["content"]
    assert "超过有效期" in messages[0].payload["content"]


def test_uncertain_send_survives_restart_and_reports_once_when_source_idle(
    service: SessionDeliveryService,
) -> None:
    row = submit(service)
    # Crash after claiming an external send while the target is still busy.
    with service.store.connection() as db:
        db.execute(
            "UPDATE deliveries SET im_state='sending' WHERE delivery_id=?", (row["delivery_id"],)
        )
    service.store = SessionDeliveryStore(service.store.path)

    def reserve(sid: str) -> Any:
        if sid == "source":
            raise SessionBusyError("source")
        return nullcontext()

    service.runtime.agent_runtime.try_reserve_session_mutation = reserve  # type: ignore[union-attr,method-assign]
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["feedback_state"] == "pending"
    service.store = SessionDeliveryStore(service.store.path)
    service.runtime.agent_runtime.try_reserve_session_mutation = lambda _: nullcontext()  # type: ignore[union-attr,method-assign]
    service.deliver_pending()
    service.deliver_pending()
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]
    saved = service.store.get(row["delivery_id"])
    assert saved["im_state"] == "unknown"
    assert saved["feedback_state"] == "delivered"
    messages = [
        e
        for e in service.runtime.persistent_session_manager.open("source").events
        if e.type == "assistant_message"
    ]
    assert len(messages) == 1
    assert "发送结果未知" in messages[0].payload["content"]


def test_conversation_only_waits_for_idle_without_sending_im(
    service: SessionDeliveryService,
) -> None:
    row = service.submit(
        {
            "__agent_friend_current_session_id": "source",
            "__agent_friend_run_id": "wake",
            "__agent_friend_tool_call_id": "only-chat",
            "target_session_id": "target",
            "content": "hello",
            "notify_im": False,
        }
    )
    service.runtime.agent_runtime.try_reserve_session_mutation = Mock(  # type: ignore[union-attr,method-assign]
        side_effect=SessionBusyError("target")
    )
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["conversation_state"] == "queued"
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]


def test_feedback_crash_after_append_is_idempotent(
    service: SessionDeliveryService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    im = service.runtime.im_runtime
    assert im is not None
    im.send_proactive.return_value = OutboundSendResult("unknown", error_kind="send_timeout")  # type: ignore[attr-defined]
    row = submit(service)
    update = service.store.update

    def crash_before_receipt(delivery_id: str, **values: Any) -> None:
        if values.get("feedback_state") == "delivered":
            raise RuntimeError("crash after feedback append")
        update(delivery_id, **values)

    monkeypatch.setattr(service.store, "update", crash_before_receipt)
    with pytest.raises(RuntimeError, match="crash after feedback"):
        service.deliver_pending()
    service.store = SessionDeliveryStore(service.store.path)
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["feedback_state"] == "delivered"
    messages = [
        e
        for e in service.runtime.persistent_session_manager.open("source").events
        if e.type == "assistant_message"
    ]
    assert len(messages) == 1
    im.send_proactive.assert_called_once()  # type: ignore[attr-defined]


def test_archived_target_is_not_notified(service: SessionDeliveryService) -> None:
    row = submit(service)
    service.runtime.persistent_session_manager.archive("target")
    assert service.runtime.persistent_session_manager.is_archived("target")
    service.deliver_pending()
    saved = service.store.get(row["delivery_id"])
    assert saved["conversation_state"] == "failed"
    assert saved["feedback_state"] == "delivered"
    service.runtime.im_runtime.send_proactive.assert_not_called()  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "content",
    [
        "前文\n![图片](https://example.invalid/picture.png)\n后文",
        "语法示例：\n```markdown\n![图片](C:/private/image.png)\n```\n\\![转义](file_ref)",
    ],
)
def test_public_markdown_delivery_keeps_body_and_assistant_role_after_reload(
    service: SessionDeliveryService,
    content: str,
) -> None:
    tool = SendConversationMessageTool()
    tool.submit = service.submit
    result = ToolRegistry([tool]).invoke(
        tool.name,
        {
            "__agent_friend_current_session_id": "source",
            "__agent_friend_run_id": "wake",
            "__agent_friend_tool_call_id": "markdown",
            "target_session_id": "target",
            "content": content,
            "notify_im": True,
            "destination_id": "qq-owner",
        },
    )
    assert not result.is_error
    delivery_id = json.loads(result.text)["delivery_id"]
    service.deliver_pending()
    service.deliver_pending()
    receipt = service.store.get(delivery_id)
    assert (receipt["conversation_state"], receipt["im_state"]) == ("committed", "delivered")
    im = service.runtime.im_runtime
    assert im is not None
    send = cast(Mock, im.send_proactive)
    send.assert_called_once()
    assert send.call_args.args == ("qq-owner", content)
    assert send.call_args.kwargs["text_format"] == "markdown"
    assert send.call_args.kwargs["image"] is None

    restored = JsonlSessionStore(service.runtime.settings.sessions_dir).load("target")
    assert not any(e.type == "user_message" for e in restored.events)
    messages = [e for e in restored.events if e.type == "assistant_message"]
    assert len(messages) == 1
    assert messages[0].payload["content"] == content
    assert messages[0].payload["attachments"] == []
    assert messages[0].meta["message_source"]["kind"] == "agent_initiated"
    assert [m.content for m in restored.messages if m.role == "assistant"] == [content]


@pytest.mark.parametrize("verified", [True, False])
def test_legacy_queued_image_survives_service_restart_and_delivers_once(
    service: SessionDeliveryService,
    tmp_path: Path,
    verified: bool,
) -> None:
    assets = AttachmentStore(tmp_path / "assets")
    draft, ref = assets.import_image_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
        ),
        display_name="legacy.png",
    )
    # Seed the durable request already accepted by an older public tool contract.
    row = service.store.submit(
        "legacy-accepted",
        {
            "source_session_id": "source",
            "source_run_id": "old-run",
            "target_session_id": "target",
            "content": "旧版已接受的图片",
            "destination_id": "qq-owner",
            "attachments": [ref.to_dict()],
        },
        im_binding_id="original" if verified else None,
        target_created_at=(
            service.runtime.persistent_session_manager.reader.identity("target").created_at
            if verified
            else None
        ),
    )
    cast(SimpleNamespace, service.runtime).attachment_store = AttachmentStore(tmp_path / "assets")
    restarted = SessionDeliveryService(service.runtime)
    import os

    from agent_bridge.attachment_reconciliation import reconcile_attachments

    assets.release_draft(draft)
    os.utime(assets.metadata_dir / f"{ref.asset_id}.json", (1, 1))
    shell = cast(SimpleNamespace, service.runtime)
    shell.persistent_store = JsonlSessionStore(service.runtime.settings.sessions_dir)
    shell.session_request_service = None
    shell.scheduled_task_store = None
    shell.session_delivery = restarted
    swept = reconcile_attachments(restarted.runtime, threading.Event())
    assert swept is not None and swept["removed_assets"] == 0
    restarted.deliver_pending()
    restarted.deliver_pending()
    assert restarted.store.referenced_assets({ref.asset_id}) == set()
    settled = reconcile_attachments(restarted.runtime, threading.Event())
    assert settled is not None and settled["removed_assets"] == 0
    receipt = restarted.store.get(row["delivery_id"])
    assert receipt["conversation_state"] == "committed"
    im = service.runtime.im_runtime
    assert im is not None
    send = cast(Mock, im.send_proactive)
    if verified:
        assert receipt["im_state"] == "delivered"
        send.assert_called_once()
        image = send.call_args.kwargs["image"]
        assert image.path == assets.verify(ref.asset_id)
        assert image.display_name == "legacy.png"
    else:
        assert (receipt["im_state"], receipt["error"]) == ("failed", "binding_changed")
        send.assert_not_called()
    restored = JsonlSessionStore(service.runtime.settings.sessions_dir).load("target")
    messages = [e for e in restored.events if e.type == "assistant_message"]
    assert len(messages) == 1
    assert messages[0].payload["attachments"] == [ref.to_dict()]
    assistant = [m for m in restored.messages if m.role == "assistant"]
    assert len(assistant) == 1
    assert assistant[0].attachments == [ref]


def _update_snapshot(revision: int, *, notify: bool = True) -> dict[str, Any]:
    return {
        "supported": True,
        "revision": revision,
        "currentVersion": "0.4.7",
        "notify": notify,
        "events": [
            {
                "kind": "available",
                "version": "0.4.8",
                "fromVersion": "0.4.7",
                "notes": "现在可以直接更新了。",
                "url": "https://github.com/A1m233/agent-friend/releases/tag/v0.4.8",
            }
        ],
    }


@pytest.fixture
def notice(service: SessionDeliveryService) -> dict[str, Any]:
    service.runtime.persistent_session_manager.create(
        "default", "test/model", session_id="inner", origin_kind="inner_world"
    )
    service.sync_update_events(_update_snapshot(1))
    service.may_share_update = lambda sid, run, event: (
        sid == "inner" and run == "wake" and event == "available:0.4.8"
    )
    return {
        "__agent_friend_current_session_id": "inner",
        "__agent_friend_run_id": "wake",
        "__agent_friend_tool_call_id": "share",
        "target_session_id": "target",
        "content": "有新版可以用了。",
        "update_event_id": "available:0.4.8",
    }


def test_update_snapshot_replaces_stale_versions_and_bounds_wake_data(
    service: SessionDeliveryService,
) -> None:
    assert service.pending_update_events() == []
    snapshot = _update_snapshot(1)
    service.sync_update_events(snapshot)
    event = snapshot["events"][0]
    assert service.pending_update_events()[0]["url"] == event["url"]
    failure = {**event, "kind": "failed", "version": "0.4.10", "reason": "x" * 300}
    snapshot["events"].extend(
        [
            {**event, "kind": "installed", "version": "0.4.7", "fromVersion": "0.4.6"},
            {**event, "kind": "installed", "version": "0.4.7", "fromVersion": None},
            {**event, "kind": "installed", "version": "0.4.7", "fromVersion": "0.4.7"},
            {**event, "version": "0.4.11-rc1"},
            {**event, "version": "0.4.11", "fromVersion": "0.4.6"},
            {**failure, "notes": "a" * 3000},
            {**event, "version": "0.4.10"},
            {"kind": "failed", "version": "0.4.7"},
            None,
        ]
    )
    service.sync_update_events({**snapshot, "revision": 2})
    service.sync_update_events(_update_snapshot(1))
    installed, failed = service.pending_update_events()
    assert installed["event_id"] == "installed:0.4.7"
    assert installed["from_version"] == "0.4.6"
    assert failed["event_id"] == "failed:0.4.10"
    assert failed["url"] is None
    assert len(failed["notes"]) == 2048
    assert len(failed["reason"]) == 256
    service.sync_update_events({**snapshot, "revision": 3, "targetVersion": "0.4.11"})
    assert service.pending_update_events() == [installed]
    service.sync_update_events({**snapshot, "revision": 4, "supported": False})
    assert service.pending_update_events() == []


def test_installed_notes_refresh_does_not_repeat_an_already_delivered_notice(
    service: SessionDeliveryService, notice: dict[str, Any]
) -> None:
    snapshot = _update_snapshot(2)
    snapshot["currentVersion"] = "0.4.8"
    snapshot["events"][0].update(kind="installed", notes="")
    service.sync_update_events(snapshot)
    event_id = "installed:0.4.8"
    assert service.pending_update_events()[0]["event_id"] == event_id
    service.may_share_update = lambda sid, run, event: event == event_id
    row = service.submit({**notice, "update_event_id": event_id, "content": "更新好了。"})
    service.deliver_pending()
    assert service.store.get(row["delivery_id"])["conversation_state"] == "committed"
    snapshot["events"][0]["notes"] = "补齐的版本说明"
    service.sync_update_events({**snapshot, "revision": 3})
    assert service.pending_update_events() == []


def test_update_notice_requires_current_wake_and_one_receipt_across_restarts(
    service: SessionDeliveryService, notice: dict[str, Any]
) -> None:
    for invalid in (
        {"__agent_friend_current_session_id": "source"},
        {"__agent_friend_run_id": "stale"},
        {"target_session_id": ""},
        {"update_event_id": "installed:0.4.7"},
    ):
        with pytest.raises(ConversationAccessError) as error:
            service.submit(notice | invalid)
        assert error.value.code == "update_event_unavailable"
    row = service.submit(notice)
    assert service.submit(notice) == row
    assert service.pending_update_events() == []
    with pytest.raises(ConversationAccessError) as error:
        service.submit({**notice, "__agent_friend_tool_call_id": "second", "content": "再提醒一次"})
    assert error.value.code == "update_event_unavailable"
    restarted = SessionDeliveryService(service.runtime)
    restarted.deliver_pending()
    assert restarted.store.get(row["delivery_id"])["conversation_state"] == "queued"
    restarted.sync_update_events(_update_snapshot(1))
    send = cast(Any, restarted.runtime.im_runtime).send_proactive
    send.return_value = OutboundSendResult("unknown")
    restarted.deliver_pending()
    restarted.deliver_pending()
    receipt = restarted.store.get(row["delivery_id"])
    assert (receipt["conversation_state"], receipt["im_state"]) == ("committed", "unknown")
    send.assert_called_once()
    restarted.store.forget_session("target")
    reopened = SessionDeliveryService(service.runtime)
    reopened.sync_update_events(_update_snapshot(1))
    assert reopened.pending_update_events() == []


@pytest.mark.parametrize("action", ["mute", "pause", "install"])
def test_revoked_notice_cannot_commit_and_unwritten_notice_can_be_reconsidered(
    service: SessionDeliveryService, notice: dict[str, Any], action: str
) -> None:
    row = service.submit(notice)
    stale = service.store.get(row["delivery_id"])
    if action == "mute":
        service.sync_update_events(_update_snapshot(2, notify=False))
        assert service.pending_update_events() == []
        service.sync_update_events(_update_snapshot(3))
    elif action == "pause":
        service.cancel_source("inner")
    else:
        snapshot = _update_snapshot(2)
        snapshot["currentVersion"] = "0.4.8"
        snapshot["events"][0]["kind"] = "installed"
        service.sync_update_events(snapshot)
    service._deliver(stale)
    assert service.store.get(row["delivery_id"])["conversation_state"] == "cancelled"
    cast(Any, service.runtime.im_runtime).send_proactive.assert_not_called()
    if action == "install":
        assert service.pending_update_events()[0]["event_id"] == "installed:0.4.8"
        with pytest.raises(ConversationAccessError):
            service.submit(notice)
    else:
        assert service.pending_update_events()[0]["event_id"] == notice["update_event_id"]
        service.may_share_update = lambda *_args: True
        service.submit({**notice, "__agent_friend_run_id": "later"})
        service.deliver_pending()
        assert service.pending_update_events() == []
        cast(Any, service.runtime.im_runtime).send_proactive.assert_called_once()


def test_update_notice_revoked_after_send_claim_blocks_qq_without_losing_receipt(
    service: SessionDeliveryService, notice: dict[str, Any]
) -> None:
    did = service.submit(notice)["delivery_id"]
    send = cast(Any, service.runtime.im_runtime).send_proactive

    def check_before_send(*_args: Any, **kwargs: Any) -> OutboundSendResult:
        assert kwargs["can_send"]()
        service.sync_update_events(_update_snapshot(2, notify=False))
        service.sync_update_events(_update_snapshot(3))
        assert not kwargs["can_send"]()
        return OutboundSendResult("failed", error_kind="provider_unavailable")

    send.side_effect = check_before_send
    service.deliver_pending()
    service.deliver_pending()
    send.assert_called_once()
    receipt = service.store.get(did)
    assert (receipt["conversation_state"], receipt["im_state"]) == ("committed", "cancelled")
    assert service.pending_update_events() == []


def test_update_notice_resync_failure_requires_successful_reconciliation(
    service: SessionDeliveryService, notice: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    did = service.submit(notice)["delivery_id"]
    with monkeypatch.context() as patch:
        patch.setattr(service.store, "active_notice_deliveries", Mock(side_effect=OSError))
        with pytest.raises(OSError):
            service.sync_update_events(_update_snapshot(2, notify=False))
    service.sync_update_events(_update_snapshot(1))
    service.deliver_pending()
    assert service.store.get(did)["conversation_state"] == "queued"
    service.sync_update_events(_update_snapshot(2, notify=False))
    assert service.store.get(did)["conversation_state"] == "cancelled"
