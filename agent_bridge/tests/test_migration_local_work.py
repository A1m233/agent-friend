"""Real isolated stores. Never connect a provider or run a model."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest
from agent.notifications import NotificationFact, NotificationStore
from agent.paths import notifications_db_path, session_delivery_db_path, session_requests_db_path
from agent.scheduled_tasks import ScheduledTaskError, ScheduledTaskService, ScheduledTaskStore
from agent.scheduling import FixedIntervalSchedule, OnceSchedule
from agent.session_delivery import SessionDeliveryStore
from agent.session_requests import SessionRequestStore
from agent.sessions.events import run_terminal_event
from agent.sessions.manager import SessionManager
from agent.sessions.metadata import SessionMetadataStore
from agent.todos import TodoService, TodoStore
from agent_bridge.assembly import BridgeRuntime
from agent_bridge.migration_local import ledgers
from agent_bridge.migration_local.operation import LocalWork, OperationConflict
from agent_bridge.protocols.im.credentials import CredentialStore, ImCredential
from agent_bridge.protocols.im.delivery.reply_store import ReplyPart, ReplyRoute, ReplyStore
from agent_bridge.protocols.im.inbox import Inbox
from agent_bridge.protocols.im.runtime import IMRuntime
from agent_bridge.protocols.im.state import IMBindingKey, IMStateStore
from agent_bridge.settings import BridgeSettings
from qqbot_agent_sdk.event_parser import EventParser

from agent import JsonlSessionStore, Session

OPERATION = "1797520000000-1122334455667788"
KEY = IMBindingKey("qq", "owner", "c2c", "owner")
CREATED = datetime(2025, 1, 1, tzinfo=UTC)
CREDENTIAL = ImCredential("qq", "owner", "bot", "test-secret", "owner")


def device(root: Path) -> tuple[LocalWork, IMStateStore]:
    settings = BridgeSettings(
        sessions_dir=root / "sessions",
        todos_db=root / "todos.db",
        scheduled_tasks_db=root / "tasks.db",
        session_requests_db=session_requests_db_path(root),
        im_resume_dir=root / "im_resume",
        im_state_path=root / "im_state.json",
        im_credentials_dir=root / "credentials",
        im_reference_alias_path=root / "aliases.json",
    )
    sessions = JsonlSessionStore(settings.sessions_dir)
    manager = SessionManager(sessions)
    state = IMStateStore(settings.im_state_path, session_created_at=manager.reader.created_at)
    im = IMRuntime(
        router=Mock(),
        state_store=state,
        credentials=CredentialStore(settings.im_credentials_dir),
        resume_base_dir=settings.im_resume_dir,
        session_exists=lambda _sid: True,
    )
    runtime = cast(
        BridgeRuntime,
        SimpleNamespace(
            settings=settings,
            persistent_session_manager=manager,
            persistent_store=sessions,
            im_runtime=im,
        ),
    )
    return LocalWork(runtime, im, OPERATION), state


def setup(root: Path) -> tuple[LocalWork, IMStateStore]:
    sessions = JsonlSessionStore(root / "sessions")
    for sid in ("room", "other"):
        sessions.create(
            Session.new(sid, "default", "test/model", session_id=sid, created_at=CREATED)
        )
    work, state = device(root)
    CredentialStore(work.settings.im_credentials_dir).save(CREDENTIAL)
    state.set_binding(KEY, "room")
    return work, state


@pytest.mark.asyncio
async def test_replaced_binding_does_not_reactivate_inbox_or_reply(tmp_path: Path) -> None:
    work, state = setup(tmp_path)
    snapshot = state.snapshot()
    original = state.get_binding(KEY)
    assert original is not None
    inbox = Inbox(tmp_path / "im-inbox" / "inbox.db")
    event = EventParser.parse(
        "C2C_MESSAGE_CREATE",
        {
            "author": {"user_openid": "owner"},
            "id": "one",
            "message_type": 0,
            "timestamp": datetime.now(UTC).isoformat(),
            "content": "hello",
        },
    )
    assert event is not None
    inbox.append(KEY, original, event)
    assert inbox.take("qq", "owner")
    replies = ReplyStore(tmp_path / "im-replies" / "replies.db")
    route = ReplyRoute(original, "run", "part", "user", "one")
    assert replies.begin(route)
    replies.prepare(
        route.key, [ReplyPart("first", "plain_text", "one"), ReplyPart("next", "plain_text", "two")]
    )
    assert replies.claim(route.key, "body:0", prepared=True)
    state.set_binding(KEY, "other")
    planned = work.prepare(snapshot)
    assert work.prepare(snapshot) == planned
    assert planned["bindings"][0]["binding_id"] != original.binding_id
    assert await work.replace("import", [CREDENTIAL], snapshot) == planned
    work, state = device(tmp_path)
    assert await work.replace("import", [CREDENTIAL], snapshot) == planned
    assert not state.matches_binding(original)
    assert work.retire() == 0
    assert not replies.pending("qq", "owner")
    with replies.connection() as db:
        assert [
            tuple(row) for row in db.execute("SELECT state,payload FROM reply_parts ORDER BY slot")
        ] == [("unknown", None), ("skipped", None)]
    # Replay on a new gateway must not reinterpret an old event as a new input.
    inbox.append(KEY, state.get_binding(KEY), event)
    assert inbox.take("qq", "owner") is None
    assert "test-secret" not in work.path.read_text(encoding="utf8")
    assert work.retire() == 0
    with pytest.raises(OperationConflict):
        await work.replace("rollback", [CREDENTIAL], snapshot)


@pytest.mark.asyncio
async def test_rollback_and_reopen_preserve_existing_delivery_rights(tmp_path: Path) -> None:
    work, state = setup(tmp_path)
    original = state.get_binding(KEY)
    assert original is not None
    before = state.snapshot()
    replies = ReplyStore(tmp_path / "im-replies" / "replies.db")
    route = ReplyRoute(original, "run", "part", "user", "one")
    assert replies.begin(route)
    replies.prepare(route.key, [ReplyPart("first", "plain_text", "one")])
    planned = work.prepare(None)
    assert planned["bindings"] == []
    await work.replace("import", [CREDENTIAL], None)
    work.im._reconcile_legacy_binding(CREDENTIAL)
    assert state.get_binding(KEY) is None
    work, state = device(tmp_path)
    with pytest.raises(OperationConflict):
        await work.replace("rollback", [], before)
    await work.replace("rollback", [CREDENTIAL], before)
    assert state.matches_binding(original)
    assert replies.resume(route.key) is not None
    with pytest.raises(OperationConflict):
        work.retire()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_retirement_checks_archive_without_changing_sealed_session_files(
    tmp_path: Path, legacy: bool
) -> None:
    work, state = setup(tmp_path)
    clock = datetime.now(UTC)
    tasks = ScheduledTaskStore(tmp_path / "tasks.db")
    service = ScheduledTaskService(tasks, clock=lambda: clock)
    task = service.create(
        name="later",
        instruction="work",
        model_id="test/model",
        persona_name="default",
        target_session_id="room",
        schedule=FixedIntervalSchedule(clock + timedelta(hours=1), 3600),
    )
    snapshot = state.snapshot()
    work.prepare(snapshot)
    root = tmp_path / "sessions"
    marker = root / "metadata.json"
    marker.write_bytes(b'{"sessions":{"room":{"archived_at":"2025-01-01T01:00:00Z"}}}')
    if not legacy:
        assert SessionMetadataStore(marker).get("room").archived_at is not None
    await work.replace("import", [CREDENTIAL], snapshot)
    before = {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}
    work, _ = device(tmp_path)
    assert work.retire() == 1
    assert tasks.get_task(task.id).status == "paused"
    assert {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()} == before


@pytest.mark.asyncio
async def test_local_schedule_and_unselected_delivery_cannot_follow_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, state = setup(tmp_path)
    old = state.snapshot()
    clock = datetime.now(UTC) - timedelta(hours=3)
    tasks = ScheduledTaskStore(tmp_path / "tasks.db")
    service = ScheduledTaskService(tasks, clock=lambda: clock)

    def create(sid: str, *, notify: bool = False) -> str:
        return service.create(
            name="recurring",
            instruction="work",
            model_id="test/model",
            persona_name="default",
            target_session_id=sid,
            notify_bound_im=notify,
            schedule=FixedIntervalSchedule(clock + timedelta(minutes=30), 3600),
        ).id

    valid = create("room")
    lost = create("other")
    changed_im = create("room", notify=True)
    paused = create("room")
    service.pause(paused, revision=tasks.get_task(paused).revision)
    pending = service.run_now(valid)
    claim = tasks.claim_pending(clock)[0].occurrence
    assert pending.id == claim.id
    notify = service.run_now(changed_im)
    assert tasks.notifications.plan(notify.id).state == "pending"
    todos = TodoStore(tmp_path / "todos.db")
    todo_service = TodoService(todos, clock=lambda: clock)
    todo = todo_service.create(title="test", description="")
    todo_service.add_reminder(
        todo.todo.id,
        origin_session_id="other",
        schedule=OnceSchedule((clock + timedelta(minutes=5)).replace(tzinfo=None), "UTC"),
    )
    todos.create_due_occurrences(clock + timedelta(minutes=10))
    due = todos.claim_pending(clock + timedelta(minutes=10))[0]
    shares = SessionDeliveryStore(session_delivery_db_path(tmp_path))
    first = shares.submit("first", {"first_contact": True, "target_session_id": None})
    sent = shares.submit("sent", {"destination_id": "someone"})
    shares.update(
        sent["delivery_id"],
        conversation_state="committed",
        im_state="delivered",
        provider_receipt="receipt",
    )
    notices = NotificationStore(notifications_db_path(tmp_path))
    item = notices.accept(NotificationFact("test", "reply_ready", "ready", "persona"))
    requests = SessionRequestStore(session_requests_db_path(tmp_path))
    assert requests.admit("original", "room", "input", {})
    imported = {**old, "bindings": []}
    work.prepare(imported)
    # The imported root contains the same room, but another conversation called other.
    (tmp_path / "sessions").rename(tmp_path / "original-sessions")
    sessions = JsonlSessionStore(tmp_path / "sessions")
    for sid, created in (("room", CREATED), ("other", CREATED + timedelta(days=1))):
        sessions.create(
            Session.new(sid, "default", "test/model", session_id=sid, created_at=created)
        )
    work, state = device(tmp_path)
    await work.replace("import", [CREDENTIAL], imported)
    with monkeypatch.context() as patch:
        patch.setattr(ledgers, "_retire_reminders", Mock(side_effect=OSError("interrupted")))
        with pytest.raises(OSError):
            work.retire()
    work, state = device(tmp_path)
    assert work.retire() == 2
    assert work.retire() == 2
    assert tasks.get_task(valid).status == "active"
    assert tasks.get_task(valid).fire_count == 3
    assert tasks.get_task(lost).status == "paused"
    assert tasks.get_task(lost).target_session_id is None
    with pytest.raises(ScheduledTaskError) as blocked:
        service.run_now(lost)
    assert blocked.value.kind == "target_confirmation_required"
    with closing(sqlite3.connect(tasks.path)) as db:
        assert db.execute(
            "SELECT session_id,session_created_at FROM scheduled_replaced_targets WHERE task_id=?",
            (lost,),
        ).fetchone() == ("other", CREATED.isoformat())
    assert tasks.get_task(changed_im).status == "paused"
    assert tasks.get_task(paused).status == "paused"
    assert not tasks.claim_pending(datetime.now(UTC))
    assert tasks.notifications.plan(notify.id).state == "skipped"
    assert not todos.claim_pending(datetime.now(UTC))
    assert todos.get_occurrence(due.id).invalidated_at is not None
    assert not notices.has_pending_generation()
    assert notices.get(item.notification_id).delivery["status"] == "invalidated"
    assert shares.get(first["delivery_id"])["conversation_state"] == "cancelled"
    assert shares.get(sent["delivery_id"])["provider_receipt"] == "receipt"
    assert (requests.get("original") or {})["status"] == "terminal"
    assert not tasks.create_due_occurrences(datetime.now(UTC))


def test_preparation_refuses_later_schema_and_broken_credential(tmp_path: Path) -> None:
    work, state = setup(tmp_path)
    inbox = Inbox(tmp_path / "im-inbox" / "inbox.db")
    with closing(sqlite3.connect(inbox.path)) as db:
        db.execute("PRAGMA user_version=99")
        with pytest.raises(ValueError, match="version"):
            work.prepare(state.snapshot())
        assert db.execute("PRAGMA user_version").fetchone()[0] == 99
        db.execute("PRAGMA user_version=1")
    broken = work.settings.im_credentials_dir / "invalid.json.enc"
    broken.write_bytes(b"broken")
    with pytest.raises(ValueError, match="credential"):
        work.prepare(state.snapshot())
    assert broken.read_bytes() == b"broken"
    assert not work.path.exists()


@pytest.mark.asyncio
async def test_partial_state_write_allows_only_matching_rollback(tmp_path: Path) -> None:
    work, state = setup(tmp_path)
    source = state.snapshot()
    fresh = work.prepare(source)
    await work.replace("import", [], source)
    assert state.snapshot() == fresh
    # Simulate the original credential directory still being present after an
    # interruption between switching the routes and moving the old directory.
    CredentialStore(work.settings.im_credentials_dir).save(CREDENTIAL)
    work, state = device(tmp_path)
    with pytest.raises(OperationConflict):
        await LocalWork(work.runtime, work.im, "1797520000001-1122334455667788").replace(
            "rollback", [CREDENTIAL], source
        )
    await work.replace("rollback", [CREDENTIAL], source)
    assert state.snapshot() == source
    changed = state.set_binding(KEY, "other")
    with pytest.raises(OperationConflict):
        await work.replace("rollback", [CREDENTIAL], source)
    assert state.get_binding(KEY) == changed


@pytest.mark.asyncio
@pytest.mark.parametrize("rebound", (True, False))
async def test_matching_addresses_do_not_prove_prior_authorization(
    tmp_path: Path, rebound: bool
) -> None:
    work, state = setup(tmp_path)
    incoming = state.snapshot()
    if rebound:
        state.set_binding(KEY, "other")
        state.set_binding(KEY, "room")
    clock = datetime.now(UTC)
    store = ScheduledTaskStore(tmp_path / "tasks.db")
    service = ScheduledTaskService(store, clock=lambda: clock)
    task = service.create(
        name="tomorrow",
        instruction="test",
        target_session_id="room",
        persona_name="default",
        model_id="test/model",
        schedule=FixedIntervalSchedule(clock + timedelta(days=1), 3600),
        notify_bound_im=True,
    )
    occurrence = service.run_now(task.id)
    claim = store.claim_pending(clock)[0].occurrence
    submitted = store.mark_submitted(
        claim.id,
        now=clock,
        skill_source=None,
        skill_version=None,
        claim=claim,
        session_created_at=CREATED,
    )
    assert submitted.run_id
    requests = SessionRequestStore(session_requests_db_path(tmp_path))
    requests.admit(
        submitted.run_id,
        "room",
        f"scheduled:{occurrence.id}",
        {"source": {"kind": "scheduled_task", "occurrence_id": occurrence.id, "task_id": task.id}},
    )
    JsonlSessionStore(tmp_path / "sessions").append_events(
        "room",
        [
            run_terminal_event(
                run_id=submitted.run_id,
                status="completed",
                reason_code="end_turn",
                owner_runtime_instance_id="previous",
            )
        ],
    )
    store.notifications.prepare(occurrence.id, "done", {"attempted": "old", "never": "old"})
    assert store.notifications.claim(occurrence.id, "attempted")
    work.prepare(incoming)
    await work.replace("import", [CREDENTIAL], incoming)
    work.retire()
    assert store.get_task(task.id).status == ("paused" if rebound else "active")
    assert store.get_occurrence(occurrence.id).outcome == "completed"
    assert (requests.get(submitted.run_id) or {})["outcome"] == "completed"
    rows = store.notifications.summary(occurrence.id)["deliveries"]
    assert [row["state"] for row in rows] == ["unknown", "skipped"]
    assert not store.notifications.pending_ids()


@pytest.mark.asyncio
async def test_stale_completed_receipt_cannot_retire_new_work(tmp_path: Path) -> None:
    work, state = setup(tmp_path)
    store = SessionDeliveryStore(session_delivery_db_path(tmp_path))
    original = state.snapshot()
    work.prepare(original)
    await work.replace("import", [CREDENTIAL], original)
    work.retire()
    later = store.submit("new", {"first_contact": True, "target_session_id": None})
    work.retire()
    assert store.get(later["delivery_id"])["conversation_state"] == "queued"
