"""Bounded execution checkpoints, restart and failure behavior on isolated journals."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest
from agent.messages import Message
from agent.sessions import (
    Event,
    JsonlSessionStore,
    SessionCacheEpoch,
    SessionModelContext,
    SessionRolloutRecorder,
    restore_rollout,
)
from agent.sessions.execution_cache import _encode, digests
from agent.sessions.execution_cache.codec import decode_state, encode_state

from .legacy_execution import create_legacy_snapshot, try_legacy_snapshot
from .test_execution_snapshot_suffix import _extend, _legacy_base
from .test_session_rollout import _create, _manager, _RecordingLLM, _run
from .test_session_write_compatibility import _seed

_MIB = 1024 * 1024


def _marker(
    store: JsonlSessionStore, recorder: SessionRolloutRecorder, uid: str, size: int
) -> None:
    session = recorder.session
    event = Event("run_started", uid, session.created_at, {"data": "x" * size})
    store.append_event(session.session_id, event)
    session.append(event)


def test_growth_crosses_two_real_8_mib_boundaries_without_recapturing_the_base(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Reproduce a long single 217 segment. The 218 writer would otherwise
    # create a new independent segment after the first 32 MiB of growth.
    monkeypatch.setattr("agent.sessions.rollout.CHECKPOINT_BYTES", digests.MAX_SUFFIX_BYTES)
    store, recorder, history = _legacy_base(tmp_path, 0)
    session = recorder.session
    sid = session.session_id
    _marker(store, recorder, "old-business", 26 * _MIB)
    assert create_legacy_snapshot(store, session, recorder.latest_commit)
    path = store._execution_cache.path(sid)
    base = path.stat()
    tail = path.with_suffix(".tail")
    # The legacy policy would have replaced the full base twice. Account for
    # every actual publication (each temporary is renamed, not copied).
    written = 0
    largest = 0
    for index in range(17):
        _marker(store, recorder, f"delta-{index}", _MIB)
        _extend(store, recorder, history)
        assert create_legacy_snapshot(store, session, recorder.latest_commit)
        observed = store.execution_cache_observation(sid)
        assert observed.snapshot_bytes == tail.stat().st_size
        written += observed.snapshot_bytes
        largest = max(largest, observed.snapshot_bytes)
    assert written < 2 * base.st_size // 10 and largest < 1024
    assert path.stat() == base
    assert observed.suffix_bytes > 16 * _MIB
    cold = JsonlSessionStore(tmp_path)
    loaded = try_legacy_snapshot(cold, sid)
    assert loaded is not None
    verified = cold.execution_cache_observation(sid)
    assert verified.status == "hit" and verified.suffix_rows == observed.suffix_rows
    assert verified.suffix_bytes == observed.suffix_bytes
    assert loaded.restored_rollout is not None
    assert loaded.restored_rollout.commit == recorder.latest_commit
    assert loaded.active_events == session.active_events
    assert cold.revalidate_execution_snapshot(loaded)


@pytest.mark.parametrize("limit", ["bytes", "rows"])
def test_100_turns_charge_replayed_growth_across_restarts_and_multiple_rollovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    store, recorder, history = _legacy_base(tmp_path, 1_000)
    sid = recorder.session.session_id
    path = store._execution_cache.path(sid)
    source = tmp_path / f"{sid}.jsonl"
    byte_limit = 24_000 if limit == "bytes" else 1_000_000
    row_limit = 20 if limit == "rows" else 1_000
    monkeypatch.setattr(digests, "MAX_SUFFIX_BYTES", byte_limit)
    monkeypatch.setattr(digests, "MAX_SUFFIX_ROWS", row_limit)
    cycles = rows = size = 0
    offset = source.stat().st_size
    for index in range(100):
        _extend(store, recorder, history)
        with source.open("rb") as stream:
            stream.seek(offset)
            additions = stream.read()
            offset = stream.tell()
        rows += additions.count(b"\n")
        size += len(additions)
        assert create_legacy_snapshot(store, recorder.session, recorder.latest_commit)
        observed = store.execution_cache_observation(sid)
        if rows > row_limit or size > byte_limit:
            cycles += 1
            assert not path.with_suffix(".tail").exists()
            assert observed.snapshot_bytes == path.stat().st_size
            rows = size = 0
        else:
            assert observed.snapshot_bytes < 1024
        assert observed.suffix_rows == rows and observed.suffix_bytes == size
        if index % 3 == 0:
            store = JsonlSessionStore(tmp_path)
            loaded = try_legacy_snapshot(store, sid)
            assert loaded is not None
            assert store.revalidate_execution_snapshot(loaded)
            assert store.execution_cache_observation(sid).status == "hit"
            state = loaded.restored_rollout
            assert state is not None and state.commit == recorder.latest_commit
            recorder = SessionRolloutRecorder(store, loaded, restored=state.commit)
            history = state.history
    assert cycles >= 2
    assert restore_rollout(store.load(sid)).commit == recorder.latest_commit


@pytest.mark.parametrize("version", [1, 2])
def test_old_snapshot_without_sources_then_upgrade_and_reopen(tmp_path: Path, version: int) -> None:
    journal = _seed(tmp_path, version)
    sid = journal.stem
    original = journal.read_bytes()
    store = JsonlSessionStore(journal.parent)
    first = store.load_execution(sid)
    expected = first.restored_rollout
    assert expected is not None and expected.commit is not None
    assert create_legacy_snapshot(store, first, expected.commit)
    path = store._execution_cache.path(sid)
    # Recreate a correctly checksummed pre-upgrade cache, not a damaged file.
    body = json.loads(path.read_bytes())["body"]
    assert body["semantics"] == 4
    del body["source_anchor"]
    body["semantics"] = 2
    del body["state"]["commit"]["item_sources"]
    path.write_bytes(_encode({"body": body, "sha256": sha256(_encode(body)).hexdigest()}))

    cold = JsonlSessionStore(journal.parent)
    previous = path.read_bytes()
    # v1 has no bindings. v2 must replay the source to recover them.
    candidate = try_legacy_snapshot(cold, sid)
    assert (candidate is not None) == (version == 1)
    loaded = cold.load_execution(sid)
    assert loaded.restored_rollout is not None and loaded.restored_rollout.commit == expected.commit
    assert path.read_bytes() == previous
    recorder = SessionRolloutRecorder(cold, loaded, restored=expected.commit)
    history = loaded.restored_rollout.history
    _marker(cold, recorder, "upgrade", 32_768)
    _extend(cold, recorder, history)
    _extend(cold, recorder, history)
    assert path.read_bytes() == previous and not path.with_suffix(".tail").exists()
    assert journal.read_bytes().startswith(original)
    mixed = JsonlSessionStore(journal.parent).load_execution(sid)
    assert path.read_bytes() == previous
    assert mixed.restored_rollout == restore_rollout(store.load(sid))
    assert mixed.restored_rollout is not None
    assert mixed.restored_rollout.commit == recorder.latest_commit


@pytest.mark.parametrize(
    "bad", [None, [], [None], [[1]], [[""]], [["unknown"]], [["base", "base"]]]
)
def test_v3_snapshot_cannot_guess_invalid_per_item_sources(tmp_path: Path, bad: object) -> None:
    _, recorder, _ = _legacy_base(tmp_path, 0)
    assert recorder.latest_commit is not None
    state = encode_state(recorder.session, recorder.latest_commit)
    if bad is None:
        del state["commit"]["item_sources"]
    else:
        state["commit"]["item_sources"] = bad
    with pytest.raises(ValueError, match="item sources"):
        decode_state(state, recorder.session.session_id)


@pytest.mark.parametrize("failure", ["publish", "missing", "corrupt", "oversize"])
def test_failed_or_lost_checkpoint_is_rebuilt_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    store, recorder, history = _legacy_base(tmp_path)
    session = recorder.session
    sid = session.session_id
    base = store._execution_cache.path(sid)
    _extend(store, recorder, history)
    assert create_legacy_snapshot(store, session, recorder.latest_commit)
    _extend(store, recorder, history)
    original = (tmp_path / f"{sid}.jsonl").read_bytes()
    if failure == "publish":

        def disk_full(*args: object) -> None:
            raise OSError("simulated full disk")

        with monkeypatch.context() as context:
            context.setattr("os.replace", disk_full)
            assert not create_legacy_snapshot(store, session, recorder.latest_commit)
        assert store.execution_cache_observation(sid).status == "write_failed"
    else:
        assert create_legacy_snapshot(store, session, recorder.latest_commit)
        if failure == "missing":
            base.unlink()
        elif failure == "corrupt":
            base.write_bytes(base.read_bytes()[:-1])
        else:
            monkeypatch.setattr(digests, "MAX_SUFFIX_ROWS", 1)
    assert not base.with_suffix(".tmp").exists()
    assert try_legacy_snapshot(JsonlSessionStore(tmp_path), sid) is None
    store._checkpoints.delete(sid)
    previous_base = base.read_bytes() if base.is_file() else None
    previous_tail = base.with_suffix(".tail").read_bytes()
    for attempt in range(3):
        new = JsonlSessionStore(tmp_path)
        loaded = new.load_execution(sid)
        observed = new.execution_cache_observation(sid)
        assert (observed.status == "hit") == (attempt > 0)
        if attempt:
            assert observed.snapshot_bytes == 0
        assert loaded.restored_rollout is not None
        assert loaded.restored_rollout.commit == recorder.latest_commit
        assert loaded.active_events == session.active_events
        assert (base.read_bytes() if base.is_file() else None) == previous_base
        assert base.with_suffix(".tail").read_bytes() == previous_tail
        assert (tmp_path / f"{sid}.jsonl").read_bytes() == original


def test_pending_tool_after_verified_terminal_never_reuses_the_proof(tmp_path: Path) -> None:
    store, recorder, history = _legacy_base(tmp_path)
    session = recorder.session
    sid = session.session_id
    _extend(store, recorder, history)
    assert create_legacy_snapshot(store, session, recorder.latest_commit)
    pending = Event(
        "tool_call_request",
        "pending",
        session.created_at,
        {"tool_call_id": "maybe-ran", "tool_name": "execute", "args": {}},
    )
    store.append_event(sid, pending)
    # Even a writer still holding the previous in-memory view cannot make
    # this proof usable: the suffix reader sees the extra pending tool row.
    assert create_legacy_snapshot(store, session, recorder.latest_commit)
    session.append(pending)
    assert not create_legacy_snapshot(store, session, recorder.latest_commit)
    for _ in range(2):
        reader = JsonlSessionStore(tmp_path)
        assert try_legacy_snapshot(reader, sid) is None
        reopened = reader.load_execution(sid)
        assert reopened.has_unresolved_tool_transactions()
        assert [e.uuid for e in reopened.events if e.type == "tool_call_request"] == ["pending"]


def test_lease_rechecks_content_even_when_metadata_matches_after_suffix_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, recorder, history = _legacy_base(tmp_path)
    sid = recorder.session.session_id
    _extend(store, recorder, history)
    _marker(store, recorder, "after-checkpoint", 8)
    assert create_legacy_snapshot(store, recorder.session, recorder.latest_commit)
    cold = JsonlSessionStore(tmp_path)
    session = try_legacy_snapshot(cold, sid)
    assert session is not None and session.execution_snapshot_digest
    version = session.loaded_source_version
    path = tmp_path / f"{sid}.jsonl"
    source = path.read_bytes()
    modified = source.replace(b"after-checkpoint", b"after-checkpoinX")
    assert modified != source and len(modified) == len(source)
    path.write_bytes(modified)
    monkeypatch.setattr(cold, "_source_version", lambda _: version)
    monkeypatch.setattr(cold, "_handle_version", lambda *_: version)
    lease = cold.acquire_writer_lease(sid)
    try:
        assert not cold.revalidate_execution_snapshot(session)
        assert cold.execution_cache_observation(sid).lease_verified is False
    finally:
        lease.release()


def test_chunked_rows_preserve_exact_newlines_utf8_and_unterminated_data() -> None:
    source = "x\r\ny\r\r\n\n😄\r中文\n尾".encode()
    for first in range(len(source) + 1):
        for second in range(first, len(source) + 1):
            chunks = [source[:first], source[first:second], source[second:]]
            assert list(JsonlSessionStore._snapshot_lines(chunks)) == source.splitlines(
                keepends=True
            )
    pieces = [b"x" * 65_536] * 64
    assert list(JsonlSessionStore._snapshot_lines(pieces)) == [b"".join(pieces)]


def test_edit_resend_replays_the_published_branch_on_the_same_base(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    manager = _manager(tmp_path, _RecordingLLM(), store=store)
    try:
        sid = _create(manager)
        _run(manager, sid, "keep " * 14_000)
        _run(manager, sid, "before")
        path = store._execution_cache.path(sid)
        assert not path.exists()
        source = store._path(sid)
        original = source.read_bytes()
        conversation = manager.start_conversation(manager.open_for_execution(sid))
        list(conversation.edit_resend_latest("after", expected_user_content="before"))
        assert source.read_bytes().startswith(original)
        assert not path.exists() and not path.with_suffix(".tail").exists()
    finally:
        manager.close()
    cold = JsonlSessionStore(store.base_dir).load_execution(sid)
    assert cold.execution_snapshot_digest is not None
    expected = store.load(sid)
    assert cold.restored_rollout == restore_rollout(expected)
    assert cold.active_events == expected.active_events
    assert [m.content for m in cold.messages if m.role == "user"] == ["keep " * 14_000, "after"]


def test_rejected_full_candidate_does_not_invalidate_a_later_append(tmp_path: Path) -> None:
    store, recorder, history = _legacy_base(tmp_path)
    sid = recorder.session.session_id
    recorder.stage_request(
        history=(Message(role="assistant", content="never accepted"),),
        model_context=SessionModelContext().snapshot,
        cache_epoch=SessionCacheEpoch().prepare(
            persona_id=None, system_prompt="", tools=None, settings={}, model_route="{}"
        ),
        history_generation=history.generation,
        run_id="abandoned",
    )
    recorder.discard_request()
    _extend(store, recorder, history)
    assert create_legacy_snapshot(store, recorder.session, recorder.latest_commit)
    assert store.execution_cache_observation(sid).suffix_bytes > 0
    loaded = try_legacy_snapshot(JsonlSessionStore(tmp_path), sid)
    assert loaded is not None and loaded.execution_snapshot_digest is not None
    assert loaded.restored_rollout == restore_rollout(store.load(sid))
    assert loaded.restored_rollout is not None
    assert all(m.content != "never accepted" for m in loaded.restored_rollout.history.items)


def test_manual_checkpoint_needing_an_earlier_commit_requires_full_replay(tmp_path: Path) -> None:
    store, recorder, history = _legacy_base(tmp_path, 0)
    sid = recorder.session.session_id
    earlier = recorder.commit_id
    _extend(store, recorder, history)
    _marker(store, recorder, "larger-base", 32_768)
    assert create_legacy_snapshot(store, recorder.session, recorder.latest_commit)
    assert store.execution_cache_observation(sid).suffix_bytes == 0
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="manual_checkpoint",
        turn_terminal=True,
        recovery_source_commit_id=earlier,
    )
    assert create_legacy_snapshot(store, recorder.session, recorder.latest_commit)
    assert store.execution_cache_observation(sid).suffix_bytes > 0
    reader = JsonlSessionStore(tmp_path)
    assert try_legacy_snapshot(reader, sid) is None
    loaded = reader.load_execution(sid)
    assert (
        loaded.restored_rollout is not None
        and loaded.restored_rollout.commit == recorder.latest_commit
    )
    assert (
        JsonlSessionStore(tmp_path).load_execution(sid).restored_rollout == loaded.restored_rollout
    )


@pytest.mark.parametrize("action", ["append", "cancel"])
def test_interruption_during_replay_never_adopts_a_partial_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    store, recorder, history = _legacy_base(tmp_path)
    sid = recorder.session.session_id
    _marker(store, recorder, "interrupt", 8)
    _extend(store, recorder, history)
    assert create_legacy_snapshot(store, recorder.session, recorder.latest_commit)
    cold = JsonlSessionStore(tmp_path)
    original = Event.from_jsonl
    triggered = False

    def read(line: str) -> Event:
        nonlocal triggered
        event = original(line)
        if not triggered and event.uuid == "interrupt":
            triggered = True
            if action == "append":
                _marker(store, recorder, "concurrent", 8)
        return event

    def check() -> None:
        if triggered:
            raise ValueError("superseded preload")

    monkeypatch.setattr(Event, "from_jsonl", read)
    if action == "cancel":
        with pytest.raises(ValueError, match="superseded preload"):
            try_legacy_snapshot(cold, sid, cancel_check=check)
        loaded = try_legacy_snapshot(cold, sid)
        assert loaded is not None and loaded.execution_snapshot_digest is not None
    else:
        assert try_legacy_snapshot(cold, sid) is None
        loaded = cold.load_execution(sid)
        assert loaded.events[-1].uuid == "concurrent"
    assert triggered
    assert loaded.restored_rollout == restore_rollout(store.load(sid))
    assert loaded.active_events == recorder.session.active_events
