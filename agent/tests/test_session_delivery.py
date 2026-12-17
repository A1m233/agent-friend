import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from agent.session_delivery import SessionDeliveryStore
from agent.sessions.manager import SessionManager
from agent.sessions.rollout import restore_rollout

from agent import JsonlSessionStore, Session

from .test_session_rollout import _create, _manager, _RecordingLLM, _run


@pytest.mark.parametrize("cold", [False, True])
def test_delivery_extends_existing_rollout_after_runtime_release(
    tmp_path: Path, cold: bool
) -> None:
    manager = _manager(tmp_path, _RecordingLLM())
    sid = _create(manager)
    _run(manager, sid, "previous question")
    store = manager._store
    previous = restore_rollout(store.load(sid))
    assert previous.commit is not None
    if cold:
        manager.close()
        manager = _manager(tmp_path, _RecordingLLM())
    try:
        manager.append_delivered_message(
            sid,
            delivery_id="next",
            content="prepared share",
            source_session_id="inner",
            source_run_id="wake",
        )
        session = store.load(sid)
        commit = [e for e in session.events if e.type == "rollout_commit"][-1]
        assert commit.uuid == previous.commit.commit_id
        restored = restore_rollout(session)
        assert restored.disposition != "corrupt_committed_history"
        assert [m.to_dict() for m in restored.history.items[: len(previous.history.items)]] == [
            m.to_dict() for m in previous.history.items
        ]
        assert any(m.content == "prepared share" for m in restored.history.items)
    finally:
        manager.close()


def test_cold_delivery_recovers_torn_tail_before_persisting(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _RecordingLLM())
    sid = _create(manager)
    _run(manager, sid, "earlier")
    manager.close()
    with (tmp_path / "sessions" / f"{sid}.jsonl").open("ab") as log:
        log.write(b'{"type":"assistant')
    model = _RecordingLLM()
    manager = _manager(tmp_path, model)
    try:
        for _ in range(2):
            manager.append_delivered_message(
                sid,
                delivery_id="stable",
                content="after",
                source_session_id="inner",
                source_run_id="wake",
            )
        saved = manager.open(sid)
        repair = next(
            i
            for i, e in enumerate(saved.events)
            if e.type == "rollout_segment" and e.payload.get("starts_after_corruption")
        )
        deliveries = [i for i, e in enumerate(saved.events) if e.payload.get("content") == "after"]
        assert len(deliveries) == 1 and deliveries[0] > repair
        assert not saved.load_diagnostics.unhandled_tail_corruption
        assert not model.received
    finally:
        manager.close()


def test_prepared_message_persists_source_and_recovers_without_model_call(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    store.create(Session.new("Target", "default", "test/model", session_id="target"))
    manager = SessionManager(store)
    for _ in range(2):
        manager.append_delivered_message(
            "target",
            delivery_id="one",
            content="I found this",
            source_session_id="inner",
            source_run_id="wake",
        )
    session = store.load("target")
    assert len([e for e in session.events if e.type == "assistant_message"]) == 1
    assert not any(e.type == "user_message" for e in session.events)
    restored = restore_rollout(session)
    assert not restored.runtime_blocked
    assert [m.content for m in restored.history.items if m.role == "assistant"] == ["I found this"]
    assert any(m.meta.get("synthetic") == "agent_initiated_message" for m in restored.history.items)


def test_outbox_deduplicates_rephrased_tool_call_and_never_retries_unknown(tmp_path: Path) -> None:
    store = SessionDeliveryStore(tmp_path / "delivery.db")
    request = {
        "source_session_id": "inner",
        "source_run_id": "wake",
        "target_session_id": "target",
        "content": "message",
        "destination_id": "dest",
    }
    first = store.submit("call1", request)
    assert store.submit("call2", request)["delivery_id"] == first["delivery_id"]
    did = first["delivery_id"]
    assert not store.claim_im(did)
    store.update(did, conversation_state="committed")
    assert not store.claim_im(did)
    store.update(did, message_id=f"delivery-{did}")
    assert store.claim_im(did)
    assert not store.claim_im(did)
    recovered = SessionDeliveryStore(tmp_path / "delivery.db")
    assert recovered.get(did)["im_state"] == "unknown"
    assert recovered.pending() == []


def test_conversation_only_delivery_has_no_pending_im(tmp_path: Path) -> None:
    store = SessionDeliveryStore(tmp_path / "delivery.db")
    row = store.submit("call", {"content": "hello", "destination_id": None})
    store.update(row["delivery_id"], conversation_state="committed")
    assert store.get(row["delivery_id"])["im_state"] == "not_requested"
    assert store.pending() == []


def test_source_association_preserves_delivery_status_without_guessing_old_messages(
    tmp_path: Path,
) -> None:
    store = SessionDeliveryStore(tmp_path / "delivery.db")
    base = {
        "source_session_id": "inner",
        "source_run_id": "wake",
        "target_session_id": "target",
        "content": "消息",
        "destination_id": "qq",
    }
    old = store.submit("old", base)
    assert store.for_message("daily", "original") == []
    linked = store.submit(
        "linked", {**base, "source_messages": [{"session_id": "daily", "message_id": "original"}]}
    )
    store.update(
        linked["delivery_id"],
        conversation_state="committed",
        im_state="delivered",
        message_id="forwarded",
    )
    entries = store.for_message("daily", "original")
    assert [entry["delivery_id"] for entry in entries] == [linked["delivery_id"]]
    assert entries[0]["im_read_status"] == "unknown"
    assert entries[0]["im_state"] == "delivered"
    assert store.for_message("target", "forwarded") == entries
    assert old["delivery_id"] != linked["delivery_id"]


def test_legacy_outbox_migration_preserves_terminal_rows_without_replaying_feedback(
    tmp_path: Path,
) -> None:
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE deliveries (
            delivery_id TEXT PRIMARY KEY, operation_key TEXT UNIQUE NOT NULL,
            fingerprint TEXT UNIQUE NOT NULL, request_json TEXT NOT NULL,
            conversation_state TEXT NOT NULL DEFAULT 'queued',
            im_state TEXT NOT NULL, message_id TEXT, provider_receipt TEXT,
            error TEXT, created_at TEXT NOT NULL, expires_at TEXT NOT NULL)""")
        db.execute(
            "INSERT INTO deliveries (delivery_id,operation_key,fingerprint,request_json,conversation_state,im_state,error,created_at,expires_at) VALUES ('old','old','old','{}','failed','cancelled','old failure','2026-11-16','2026-11-16')"
        )
    for _ in range(2):
        store = SessionDeliveryStore(path)
        row = store.get("old")
        assert row["conversation_state"] == "failed"
        assert row["error"] == "old failure"
        assert store.pending() == []
        assert store.pending_feedback() == []


def test_busy_target_claim_is_atomic_across_connections(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    store = SessionDeliveryStore(tmp_path / "delivery.db")
    row = store.submit("claim", {"content": "hello", "destination_id": "qq"})
    did = row["delivery_id"]
    store.update(did, conversation_state="committed", message_id=f"delivery-{did}")
    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = list(pool.map(lambda _: store.claim_im(row["delivery_id"]), range(2)))
    assert sorted(claimed) == [False, True]


def test_claim_order_follows_receipts_and_other_bindings_progress(tmp_path: Path) -> None:
    store = SessionDeliveryStore(tmp_path / "delivery.db")

    def accepted(key: str, dest: str) -> str:
        return str(store.submit(key, {"content": key, "destination_id": dest})["delivery_id"])

    first_queued = accepted("a", "qq-one")
    first_received = accepted("b", "qq-one")
    other = accepted("c", "qq-two")
    for did in (first_received, first_queued, other):
        store.update(did, conversation_state="committed", message_id=f"delivery-{did}")
    assert not store.claim_im(first_queued)
    assert [row["delivery_id"] for row in store.ready_heads(send=True, after=0, limit=4)] == [
        first_received,
        other,
    ]
    assert store.claim_im(first_received)
    assert store.claim_im(other)
    assert not store.claim_im(first_queued)
    store.update(first_received, im_state="unknown")
    assert store.claim_im(first_queued)


def test_outbox_polling_and_claim_cost_ignore_settled_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def steps(history: int) -> int:
        store = SessionDeliveryStore(tmp_path / f"outbox-{history}.db")
        with store.connection() as db:
            db.executemany(
                """INSERT INTO deliveries (delivery_id,operation_key,fingerprint,request_json,
                   conversation_state,im_state,created_at,expires_at,receipt_order)
                   VALUES (?, ?, ?, '{}', 'committed','delivered','','',?)""",
                ((i, i, i, i) for i in range(1, history + 1)),
            )
        did = store.submit("sending", {"destination_id": "qq"})["delivery_id"]
        store.update(did, conversation_state="committed", message_id=f"delivery-{did}")
        queued = store.submit("queued", {"target_session_id": "room"})["delivery_id"]
        original = store.connection
        count = 0

        def count_step() -> int:
            nonlocal count
            count += 1
            return 0

        @contextmanager
        def measured() -> Iterator[sqlite3.Connection]:
            with original() as db:
                db.set_progress_handler(count_step, 1)
                yield db

        monkeypatch.setattr(store, "connection", measured)
        for send, expected in ((False, queued), (True, did)):
            heads = store.ready_heads(send=send, after=0, limit=4)
            assert [row["delivery_id"] for row in heads] == [expected]
            assert [row["delivery_id"] for row in store.pending_stage(send=send)] == [expected]
        assert store.pending_feedback() == []
        assert store.claim_im(did)
        return count

    assert steps(5000) <= steps(10) + 200
