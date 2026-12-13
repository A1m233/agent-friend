from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agent.attachments.reference_index import ReferenceSource
from agent.session_requests.store import SessionRequestStore
from agent.sessions import Event, JsonlSessionStore, Session
from agent.sessions.business_index import asset_refs
from agent.sessions.errors import SessionCorruptError


def noop() -> None:
    pass


def test_asset_owner_backfill_resumes_and_legacy_writer_updates_index(tmp_path: Path) -> None:
    src = ReferenceSource("occurrences", "id", "snapshot", "$.request_options")
    path = tmp_path / "old.db"

    def doc(asset: str) -> str:
        return json.dumps({"request_options": {"attachments": [{"asset_id": asset}]}})

    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE occurrences (id TEXT PRIMARY KEY,snapshot TEXT NOT NULL)")
        conn.executemany(
            "INSERT INTO occurrences VALUES(?,?)", ((f"{i:03}", doc(f"a-{i}")) for i in range(165))
        )
        conn.commit()
        src.install(conn)

        def stop() -> None:
            if conn.execute(f"SELECT cursor FROM {src.index}_backfill").fetchone()[0]:
                raise InterruptedError

        with pytest.raises(InterruptedError):
            src.backfill(conn, stop)
        assert conn.execute(f"SELECT cursor FROM {src.index}_backfill").fetchone()[0] == "063"
    with sqlite3.connect(path) as old:
        old.execute("UPDATE occurrences SET snapshot=? WHERE id='002'", (doc("edited"),))
        old.execute("DELETE FROM occurrences WHERE id='003'")
        old.execute("INSERT INTO occurrences VALUES('001a',?)", (doc("new"),))
        old.execute("UPDATE occurrences SET snapshot='{' WHERE id='160'")
    with sqlite3.connect(path) as conn:
        with pytest.raises(ValueError, match="invalid attachment"):
            src.references(conn, {"a-2"}, noop)
        conn.execute("UPDATE occurrences SET snapshot=? WHERE id='160'", (doc("fixed"),))
        conn.commit()
        assert src.references(conn, {"a-2", "a-3", "new", "edited", "fixed"}, noop) == {
            "new",
            "edited",
            "fixed",
        }
        for bad in (
            "{",
            "[]",
            '{"request_options":null}',
            '{"request_options":{"attachments":[{"x":1}]}}',
        ):
            with conn:
                conn.execute("UPDATE occurrences SET snapshot=? WHERE id='002'", (bad,))
            with pytest.raises(ValueError, match="invalid attachment"):
                src.references(conn, None, noop)


def test_terminal_requests_and_rolled_back_changes_cannot_release_live_assets(
    tmp_path: Path,
) -> None:
    store = SessionRequestStore(tmp_path / "requests.db")
    payload = {"options": {"attachments": [{"asset_id": "held"}]}}
    assert store.admit("run", "s", "input", payload)
    assert store.referenced_assets({"held"}) == {"held"}
    with pytest.raises(RuntimeError), sqlite3.connect(store.path) as old:
        old.execute("UPDATE session_requests SET status='terminal' WHERE run_id='run'")
        raise RuntimeError
    assert store.referenced_assets({"held"}) == {"held"}
    store.settle("run", "complete")
    assert store.referenced_assets({"held"}) == set()


def test_fixed_candidate_avoids_unrelated_payloads(tmp_path: Path) -> None:
    src = ReferenceSource("jobs", "id", "snapshot", "$.request_options")
    with sqlite3.connect(tmp_path / "jobs.db") as conn:
        conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY,snapshot TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO jobs VALUES('0',?)",
            (json.dumps({"request_options": {"attachments": [{"asset_id": "target"}]}}),),
        )
        conn.commit()
        assert src.references(conn, {"target"}, noop) == {"target"}

        def append(low: int, high: int) -> None:
            conn.executemany(
                "INSERT INTO jobs VALUES(?,?)",
                (
                    (
                        str(i),
                        json.dumps(
                            {
                                "instruction": "x" * 1024,
                                "request_options": {
                                    "attachments": [
                                        {"asset_id": "target" if i % 2 else f"other-{i}"}
                                    ]
                                },
                            }
                        ),
                    )
                    for i in range(low, high)
                ),
            )
            conn.commit()

        def work() -> int:
            n = 0

            def step() -> int:
                nonlocal n
                n += 1
                return 0

            conn.set_progress_handler(step, 1)
            try:
                assert src.references(conn, {"target", "missing"}, noop) == {"target"}
            finally:
                conn.set_progress_handler(None, 0)
            return n

        append(1, 11)
        small = work()
        append(11, 1001)
        assert work() <= small + 10


def test_gc_reads_raw_inactive_internal_and_hidden_session_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new(
        "hidden", "default", "m", session_id="im:opaque", origin_kind="inner_world"
    )
    ts = datetime.now(UTC)
    session.events.extend(
        [
            Event(
                "user_message",
                "u",
                ts,
                {"content": "hello", "attachments": [{"asset_id": "inactive"}]},
            ),
            Event("turn_rewrite", "rw", ts, {"inactive_event_uuids": ["u"]}),
            Event("system_trigger", "system", ts, {"images": [{"asset_id": "raw-image"}]}),
            Event("rollout_segment", "rs", ts, {"attachments": [{"asset_id": "raw-internal"}]}),
        ]
    )
    store.create(session)
    want = {"inactive", "raw-image", "raw-internal"}
    assert store.reader.raw_asset_marks(None, noop) == want
    with store._path("im:opaque").open("rb") as f:
        if asset_refs.file_proof(f) is None:
            pytest.skip("volume has no reliable file change fingerprint")
    with monkeypatch.context() as mp:
        mp.setattr(
            store, "iter_events", lambda *a, **k: pytest.fail("unexpected repeat journal read")
        )
        assert store.reader.raw_asset_marks(want | {"miss"}, noop) == want
    path = store._path("im:opaque")
    before = path.stat()
    with path.open("r+b") as f:
        data = f.read()
        f.seek(0)
        f.write(data.replace(b"raw-internal", b"new-internal"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert store.reader.raw_asset_marks({"raw-internal", "new-internal"}, noop) == {"new-internal"}
    (store.base_dir / "bad.jsonl").write_text("broken\n", encoding="utf8")
    with pytest.raises(SessionCorruptError):
        store.reader.raw_asset_marks(None, noop)


@pytest.mark.parametrize("damage", ["delete", "update", "old_proof"])
def test_raw_attachment_proof_requires_intact_fallback_marks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new("raw", "default", "m", session_id="s")
    session.events.append(
        Event("rollout_segment", "rs", session.created_at, {"attachments": [{"asset_id": "keep"}]})
    )
    store.create(session)
    with store._path("s").open("rb") as handle:
        if asset_refs.file_proof(handle) is None:
            pytest.skip("volume has no reliable file change fingerprint")
    assert store.reader.raw_asset_marks({"keep"}, noop) == {"keep"}
    path = store._business_index.path("s")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT raw_only FROM gc_assets_state").fetchone() == (1,)
        if damage == "old_proof":
            for action in ("delete", "update"):
                db.execute(f"DROP TRIGGER IF EXISTS gc_raw_assets_{action}")
        if damage == "update":
            db.execute("UPDATE gc_raw_assets SET asset_id='other' WHERE asset_id='keep'")
        else:
            db.execute("DELETE FROM gc_raw_assets WHERE asset_id='keep'")
    assert store.reader.raw_asset_marks({"keep", "other"}, noop) == {"keep"}
    # Clearing obsolete rows during the rebuild must leave the new proof valid.
    monkeypatch.setattr(
        store, "iter_events", lambda *a, **k: pytest.fail("unexpected second rebuild")
    )
    assert store.reader.raw_asset_marks({"keep", "other"}, noop) == {"keep"}


def test_backfill_losing_read_write_race_rechecks_current_owner(tmp_path: Path) -> None:
    path = tmp_path / "handoff.db"
    src = ReferenceSource("jobs", "id", "snapshot", "$")
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, snapshot TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO jobs VALUES('x',?)", (json.dumps({"attachments": [{"asset_id": "old"}]}),)
        )
        conn.commit()
        src.install(conn)
        checks = 0

        def change() -> None:
            nonlocal checks
            checks += 1
            if checks == 2:
                with sqlite3.connect(path) as other:
                    other.execute(
                        "UPDATE jobs SET snapshot=?",
                        (json.dumps({"attachments": [{"asset_id": "final"}]}),),
                    )

        assert src.references(conn, {"old", "final"}, change) == {"final"}
        conn.execute(f"DROP TRIGGER {src.index}_change")
        with pytest.raises(sqlite3.DatabaseError, match="incomplete"):
            src.references(conn, {"final"}, noop)


def test_sweep_uses_eligibility_from_before_mark(tmp_path: Path) -> None:
    from agent.attachments import AttachmentStore

    store = AttachmentStore(tmp_path / "assets", draft_ttl_seconds=-1)
    _, ref = store.import_image_bytes(b"\x89PNG\r\n\x1a\nkept", display_name="a.png")
    meta = store.metadata_dir / (ref.asset_id + ".json")
    candidates = store.gc_candidates(now=meta.stat().st_mtime)
    os.utime(meta, (1, 1))
    assert store.reconcile(set(), eligible_asset_ids=candidates)["removed_assets"] == 0
    assert store.verify(ref.asset_id).is_file()


def test_cancelled_or_corrupt_mark_never_enters_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Event as Stop
    from types import SimpleNamespace

    from agent.attachments import AttachmentStore
    from agent_bridge.attachment_reconciliation import reconcile_attachments

    blobs = AttachmentStore(tmp_path / "assets", draft_ttl_seconds=-1)
    _, ref = blobs.import_image_bytes(b"\x89PNG\r\n\x1a\nkept", display_name="a.png")
    os.utime(blobs.metadata_dir / (ref.asset_id + ".json"), (1, 1))
    store = JsonlSessionStore(tmp_path / "sessions")
    runtime = SimpleNamespace(
        attachment_store=blobs,
        persistent_store=store,
        session_delivery=None,
        scheduled_task_store=None,
        session_request_service=None,
    )
    (store.base_dir / "bad.jsonl").write_text("broken\n", encoding="utf8")
    monkeypatch.setattr(
        blobs, "reconcile", lambda *a, **kw: pytest.fail("incomplete mark reached sweep")
    )
    stop = Stop()
    assert reconcile_attachments(runtime, stop) is None  # type: ignore[arg-type]
    stop.set()
    assert reconcile_attachments(runtime, stop) is None  # type: ignore[arg-type]
    assert blobs.verify(ref.asset_id).is_file()


def test_damaged_derived_database_aborts_attachment_read(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    s = Session.new("test", "default", "m", session_id="s")
    store.create(s)
    ix = store._business_index.path("s")
    ix.write_bytes(b"broken database")
    with pytest.raises(sqlite3.DatabaseError):
        store.reader.raw_asset_marks({"asset"}, noop)


def test_sweep_observes_request_handoff_to_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Event as Stop
    from types import SimpleNamespace

    from agent.attachments import AttachmentStore
    from agent_bridge.attachment_reconciliation import reconcile_attachments

    blobs = AttachmentStore(tmp_path / "assets", draft_ttl_seconds=-1)
    _, ref = blobs.import_image_bytes(b"\x89PNG\r\n\x1a\nheld", display_name="a.png")
    os.utime(blobs.metadata_dir / (ref.asset_id + ".json"), (1, 1))
    requests = SessionRequestStore(tmp_path / "requests.db")
    requests.admit("r", "s", "u", {"options": {"attachments": [ref.to_dict()]}})
    store = JsonlSessionStore(tmp_path / "sessions")
    s = Session.new("test", "default", "m", session_id="s")
    store.create(s)
    read = requests.referenced_assets

    def complete(
        candidates: set[str] | None = None, *, check: Callable[[], None] = noop
    ) -> set[str]:
        # Hand off the last durable owner immediately before the collector
        # inspects requests. A session-first collector would already have missed it.
        store.append_event(
            "s",
            Event(
                "user_message",
                "u",
                datetime.now(UTC),
                {"content": "file", "attachments": [ref.to_dict()]},
            ),
        )
        requests.settle("r", "completed")
        return read(candidates, check=check)

    monkeypatch.setattr(requests, "referenced_assets", complete)
    runtime = SimpleNamespace(
        attachment_store=blobs,
        persistent_store=store,
        persistent_session_manager=SimpleNamespace(list=lambda **k: [s]),
        session_delivery=None,
        scheduled_task_store=None,
        session_request_service=SimpleNamespace(store=requests),
    )
    assert reconcile_attachments(runtime, Stop())["removed_assets"] == 0  # type: ignore[arg-type,index]
    assert blobs.verify(ref.asset_id).is_file()


def test_cancelled_ticket_releases_queued_pin_and_retains_active_writer(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    from threading import Event as Signal

    from agent.attachments import AttachmentStore
    from agent.runtime.steering import InputNotConfirmed, RunInputBuffer
    from agent.session_requests.user_input import InputReceipt, UserInput

    blobs = AttachmentStore(tmp_path / "assets")
    waiting_assets = []
    buffer = RunInputBuffer("s", "r")
    tickets = []
    for i in range(2):
        draft, ref = blobs.import_image_bytes(
            b"\x89PNG\r\n\x1a\n" + bytes([i]), display_name="f.png"
        )
        scope = ExitStack()
        scope.enter_context(blobs.publishing([ref.asset_id]))
        ticket = buffer.offer(UserInput(str(i), "queued", (ref,)))
        assert ticket
        ticket.release_after_publication(scope.close)
        blobs.release_draft(draft)
        os.utime(blobs.metadata_dir / (ref.asset_id + ".json"), (1, 1))
        waiting_assets.append(ref.asset_id)
        tickets.append(ticket)
    started = Signal()
    finish = Signal()

    def write(message: UserInput) -> InputReceipt:
        started.set()
        assert finish.wait(5)
        return InputReceipt("s", "r", message.message_id, None)

    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(buffer.receive, write)
        try:
            assert started.wait(5)
            buffer.close("cancelled")
            with pytest.raises(InputNotConfirmed):
                tickets[0].wait()
            assert blobs.reconcile(set())["removed_assets"] == 1
            assert blobs.verify(waiting_assets[0]).is_file()
        finally:
            finish.set()
        writer.result(5)
    # No source journal exists in this fixture. Only now can the other hold end.
    assert blobs.reconcile(set())["removed_assets"] == 1


def test_transfer_from_session_to_scheduled_task_holds_collection_guard(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Stop
    from types import SimpleNamespace

    from agent.attachments import AttachmentStore
    from agent.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore
    from agent.scheduling import OnceSchedule
    from agent_bridge.attachment_reconciliation import reconcile_attachments
    from agent_bridge.routes.scheduled_tasks import TaskCreateRequest, _task_inputs

    blobs = AttachmentStore(tmp_path / "assets")
    draft, ref = blobs.import_image_bytes(b"\x89PNG\r\n\x1a\nused", display_name="f.png")
    blobs.release_draft(draft)
    os.utime(blobs.metadata_dir / (ref.asset_id + ".json"), (1, 1))
    store = JsonlSessionStore(tmp_path / "sessions")
    session = Session.new("original", "default", "m", session_id="s")
    session.events.append(
        Event(
            "user_message",
            "u",
            session.created_at,
            {"content": "file", "attachments": [ref.to_dict()]},
        )
    )
    store.create(session)
    tasks = ScheduledTaskStore(tmp_path / "scheduled.db")
    runtime = SimpleNamespace(
        attachment_store=blobs,
        scheduled_task_store=tasks,
        session_delivery=None,
        session_request_service=None,
        persistent_store=store,
        default_model="test/model",
        session_files_available=True,
        attachment_capabilities=lambda _: SimpleNamespace(tool_calling=True),
    )
    payload = TaskCreateRequest(
        name="future",
        instruction="use file",
        schedule={},
        request_options={"attachments": [ref.to_dict()]},
    )
    trying = Stop()

    def collect() -> dict[str, int] | None:
        if blobs.reference_guard.acquire(blocking=False):
            blobs.reference_guard.release()
            raise AssertionError("task options released guard before durable publication")
        trying.set()
        return reconcile_attachments(runtime, Stop())  # type: ignore[arg-type]

    with ThreadPoolExecutor(max_workers=1) as pool:
        with _task_inputs(runtime, payload) as options:  # type: ignore[arg-type]
            gc = pool.submit(collect)
            assert trying.wait(5)
            # The source can now go away: no session owns the file after this.
            store.delete("s")
            ScheduledTaskService(tasks).create(
                name="future",
                instruction="use file",
                persona_name="default",
                target_session_id="dest",
                schedule=OnceSchedule(datetime(2029, 1, 1), "UTC"),
                model_id="test/model",
                request_options=options,
            )
        result = gc.result(5)
    assert result is not None and result["removed_assets"] == 0
    assert blobs.verify(ref.asset_id).is_file()
