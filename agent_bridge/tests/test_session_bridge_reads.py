"""Lightweight IM polling and outbound reads never restore full session history."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from agent.errors import AgentError
from agent.sessions.mutations import serialized_session
from agent.sessions.reading.snapshot import SessionRead
from agent_bridge.attachment_reconciliation import reconcile_attachments
from agent_bridge.session_bridge import SessionBridge

from agent import AttachmentStore, Event, JsonlSessionStore, Session, SessionManager


@pytest.mark.parametrize("deactivate", [False, True])
def test_outbound_point_read_retries_with_current_active_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deactivate: bool
) -> None:
    store = JsonlSessionStore(tmp_path)
    session = Session.new("probe", "default", "test/model")
    store.create(session)
    answer = Event(
        type="assistant_message", uuid="answer", ts=session.created_at, payload={"content": "hello"}
    )
    store.append_event(session.session_id, answer)
    runtime = MagicMock(persistent_store=store)
    bridge = SessionBridge(runtime)
    original = SessionRead.event
    reads = 0

    def read_while_appending(
        read: SessionRead, event_id: str, *, active: bool = True
    ) -> Event | None:
        nonlocal reads
        result = original(read, event_id, active=active)
        reads += 1
        if reads == 1:
            store.append_event(
                session.session_id,
                Event(
                    type="turn_rewrite" if deactivate else "assistant_message",
                    uuid="concurrent",
                    ts=session.created_at,
                    payload={"inactive_event_uuids": ["answer"]}
                    if deactivate
                    else {"content": "next segment"},
                ),
            )
        return result

    monkeypatch.setattr(SessionRead, "event", read_while_appending)
    assert bridge.persistent_event(session.session_id, "answer") == (None if deactivate else answer)
    assert reads == 2


@pytest.mark.parametrize("message,attempts", [("history_changed", 3), ("invalid_event", 1)])
def test_outbound_point_read_preserves_errors_and_bounds_retries(
    monkeypatch: pytest.MonkeyPatch, message: str, attempts: int
) -> None:
    reader = MagicMock()
    reader.event.side_effect = ValueError(message)
    monkeypatch.setattr("agent_bridge.session_bridge.session_reader", lambda _: reader)
    with pytest.raises(ValueError, match=message):
        SessionBridge(MagicMock()).persistent_event("session", "answer")
    assert reader.event.call_count == attempts


def test_only_last_outbound_probe_excludes_a_competing_local_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    session = Session.new("probe", "default", "test/model")
    store.create(session)
    sid = session.session_id
    answer = Event("assistant_message", "answer", session.created_at, {"content": "on QQ"})
    store.append_event(sid, answer)
    bridge = SessionBridge(MagicMock(persistent_store=store))
    guarded = False
    probes: list[bool] = []
    original = SessionRead.event

    @contextmanager
    def observed_guard(target: str) -> Iterator[None]:
        nonlocal guarded
        assert target == sid
        with serialized_session(target):
            guarded = True
            try:
                yield
            finally:
                guarded = False

    def concurrent_read(read: SessionRead, event_id: str, *, active: bool = True) -> Event | None:
        item = original(read, event_id, active=active)
        probes.append(guarded)
        if not guarded:
            # Advance each unprotected snapshot before it returns, as a
            # desktop continuation does during delivery of a QQ segment.
            store.append_event(
                sid,
                Event(
                    "assistant_message",
                    f"desktop-{len(probes)}",
                    session.created_at,
                    {"content": "on desktop"},
                ),
            )
        return item

    monkeypatch.setattr("agent_bridge.session_bridge.serialized_session", observed_guard)
    monkeypatch.setattr(SessionRead, "event", concurrent_read)
    assert bridge.persistent_event(sid, "answer") == answer
    assert probes == [False, False, True]
    assert not guarded


def test_polling_and_outbound_reads_use_presence_and_active_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path)
    session = Session.new("probe", "default", "test/model")
    store.create(session)
    user = Event(type="user_message", uuid="user", ts=session.created_at, payload={"content": "hi"})
    answer = Event(
        type="assistant_message", uuid="answer", ts=session.created_at, payload={"content": "hello"}
    )
    store.append_events(session.session_id, [user, answer])
    manager = SessionManager(store=store)
    runtime = MagicMock()
    runtime.persistent_session_manager = manager
    runtime.persistent_store = store
    bridge = SessionBridge(runtime)

    def no_full_load(*args: object, **kwargs: object) -> Session:
        raise AssertionError("polling must not load full history")

    monkeypatch.setattr(manager, "open", no_full_load)
    monkeypatch.setattr(store, "load", no_full_load)
    assert bridge.session_exists(session.session_id)
    assert not bridge.session_exists("missing")
    assert bridge.persistent_model(session.session_id, default="fallback") == "test/model"
    assert bridge.persistent_model("missing", default="fallback") == "fallback"
    assert bridge.persistent_event(session.session_id, "answer") == answer
    assert bridge.assistant_events_after(session.session_id, "user") == (answer,)

    store.append_event(
        session.session_id,
        Event(
            type="turn_rewrite",
            uuid="rewrite",
            ts=session.created_at,
            payload={"inactive_event_uuids": ["answer"]},
        ),
    )
    assert bridge.persistent_event(session.session_id, "answer") is None
    assert bridge.assistant_events_after(session.session_id, "user") == ()
    store.delete(session.session_id)
    assert not bridge.session_exists(session.session_id)


def test_generated_image_ownership_integrity_gc_and_receipt(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    assets = AttachmentStore(tmp_path / "assets", draft_ttl_seconds=0)
    _, ref = assets.import_image_bytes(b"\x89PNG\r\n\x1a\noriginal", display_name="generated.png")
    os.utime(assets.metadata_dir / f"{ref.asset_id}.json", (0, 0))
    session = Session.new("image", "default", "test/model")
    store.create(session)
    store.append_event(
        session.session_id,
        Event(
            type="assistant_message",
            uuid="image",
            ts=session.created_at,
            payload={
                "generated_image": {"error_code": None},
                "attachments": [ref.to_dict()],
                "content": "host fact",
                "item_index": 0,
            },
            meta={"run_id": "run"},
        ),
    )
    runtime = MagicMock()
    runtime.persistent_session_manager = SessionManager(store=store)
    runtime.persistent_store = store
    runtime.attachment_store = assets
    runtime.session_delivery = None
    runtime.scheduled_task_store = None
    runtime.session_request_service = None
    bridge = SessionBridge(runtime)
    reconciled = reconcile_attachments(runtime)
    assert reconciled is not None and reconciled["removed_assets"] == 0
    path, name = bridge.generated_image_path(session.session_id, "image")
    assert path.read_bytes().endswith(b"original") and name == "generated.png"
    with pytest.raises(ValueError, match="image_reference_invalid"):
        bridge.generated_image_path("other-session", "image")
    bridge.record_image_delivery(
        session.session_id,
        run_id="run",
        source="image",
        part_index=0,
        outcome="unknown",
        error_kind="timeout",
    )
    saved = store.load(session.session_id)
    receipt = saved.events[-1]
    assert receipt.type == "image_delivery" and receipt.payload["outcome"] == "unknown"
    assert receipt.payload["source_message_ref"] == "image"
    assert len(saved.messages) == 1
    path.write_bytes(b"\x89PNG\r\n\x1a\nmodified")
    with pytest.raises(ValueError, match="image_integrity_failed"):
        bridge.generated_image_path(session.session_id, "image")


@pytest.mark.parametrize("source", ["image", None])
def test_late_image_receipt_cannot_attach_to_recreated_session(
    tmp_path: Path, source: str | None
) -> None:
    store = JsonlSessionStore(tmp_path)
    original = Session.new("old", "default", "test/model")
    store.create(original)
    store.append_event(
        original.session_id,
        Event("assistant_message", "image", original.created_at, {"content": "image"}),
    )
    bridge = SessionBridge(MagicMock(persistent_session_manager=SessionManager(store)))
    store.delete(original.session_id)
    store.create(Session.new("new", "default", "test/model", session_id=original.session_id))
    with pytest.raises(AgentError, match="delivery_source_missing"):
        bridge.record_image_delivery(
            original.session_id,
            run_id="old-run",
            source=source,
            anchor_message_id="image",
            part_index=0 if source else -1,
            outcome="delivered",
            error_kind=None,
        )
    assert [event.type for event in store.load(original.session_id).events] == ["session_meta"]
