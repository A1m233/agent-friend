"""An independently decoded v3 window must agree with complete model replay."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO

import pytest
from agent.messages import Message
from agent.sessions import (
    Event,
    JsonlSessionStore,
    Session,
    SessionCacheEpoch,
    SessionModelContext,
    SessionModelHistory,
    SessionRolloutRecorder,
    restore_rollout,
)
from agent.sessions.business_index import SegmentLocation
from agent.sessions.checkpoint_reader import CheckpointRead, load_checkpoint
from agent.sessions.query import CancelCheck

from .test_rollout_changes import _commit, _initial, _stage
from .test_session_write_compatibility import _seed


def _read(
    path: Path,
    session: Session,
    *,
    offset: int | None = None,
    max_offset: int | None = None,
    cancel_check: CancelCheck = None,
    location: SegmentLocation | None = None,
    proven_parent: tuple[int, str] | None = None,
) -> CheckpointRead | None:
    assert session.loaded_source_version is not None
    return load_checkpoint(
        path=path,
        session=session,
        version=session.loaded_source_version,
        offset=offset,
        max_offset=max_offset,
        cancel_check=cancel_check,
        location=location,
        proven_parent=proven_parent,
    )


def _physical_commit(data: bytes) -> tuple[int, str]:
    offset = len(data)
    for line in reversed(data.splitlines(keepends=True)):
        offset -= len(line)
        row = Event.from_jsonl(line.decode())
        if row.type == "rollout_commit":
            return offset, row.uuid
    raise AssertionError("fixture has no commit")


def test_initial_anchor_and_abandoned_candidate(tmp_path: Path) -> None:
    recorder, history = _initial(tmp_path)
    path = tmp_path / f"{recorder.session.session_id}.jsonl"
    committed = recorder.latest_commit
    assert committed is not None
    end = path.stat().st_size
    history.items = [Message(role="assistant", content="abandoned replacement")]
    _stage(recorder, history)
    # A newer segment without a commit must not own the reverse scan.
    store = JsonlSessionStore(tmp_path)
    current = store.load_business(path.stem)
    result = _read(path, current)
    assert result is not None and result.restored.commit == committed
    assert result.last_commit == _physical_commit(path.read_bytes()[:end])
    assert result.commit_end == end and result.tail_bytes == path.stat().st_size - end
    assert result.tail_rows == len(path.read_bytes()[end:].splitlines())
    assert _read(path, current, offset=result.offset + 1) is None
    assert _read(path, current, max_offset=end - 1) is None
    assert _read(path, current, offset=end) is None


@pytest.mark.parametrize("terminal", [True, False])
def test_checkpoint_replays_verified_parent_and_suffix(tmp_path: Path, terminal: bool) -> None:
    recorder, history = _initial(tmp_path)
    path = tmp_path / f"{recorder.session.session_id}.jsonl"
    history.append([Message(role="assistant", content="A" * 1024 * 1024)])
    _commit(recorder, history)
    before = path.stat().st_size
    history.items = [Message(role="assistant", content="summary"), *history.items[:2]]
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed" if terminal else "provider_input_accepted",
        turn_terminal=terminal,
        force_checkpoint=True,
    )
    committed = path.stat().st_size
    cold = JsonlSessionStore(tmp_path)
    current = cold.load_business(path.stem)
    result = _read(path, current)
    assert result is not None
    assert result.restored.commit == restore_rollout(cold.load(path.stem)).commit
    assert result.restored.exact_continuation_candidate is terminal
    assert result.offset == before
    assert result.read_bytes < before // 4
    assert result.tail_bytes == result.tail_rows == 0
    # A trusted prefix can end before the new rows. Never drop those rows.
    history.append([Message(role="assistant", content="confirmed suffix")])
    _commit(recorder, history)
    assert _read(path, current) is None
    current = cold.load_business(path.stem)
    followup = _read(path, current, max_offset=committed)
    assert followup is not None and followup.commit_end == committed
    assert followup.tail_bytes == path.stat().st_size - committed
    assert followup.tail_rows == len(path.read_bytes()[committed:].splitlines())
    assert followup.restored.commit == restore_rollout(cold.load(path.stem)).commit
    assert followup.restored.commit != result.restored.commit
    assert followup.last_commit == _physical_commit(path.read_bytes())


@pytest.mark.parametrize("version", [1, 2])
def test_verified_old_parent_then_recovery_checkpoint(tmp_path: Path, version: int) -> None:
    path = _seed(tmp_path, version)
    original = path.read_bytes()
    store = JsonlSessionStore(path.parent)
    session = store.load_business(path.stem)
    assert _read(path, session) is None
    parent = restore_rollout(store.load(path.stem)).commit
    assert parent is not None
    recorder = SessionRolloutRecorder(store, session, restored=parent)
    checkpoint = recorder.commit_recovery_checkpoint(parent)
    assert path.read_bytes().startswith(original)
    current = store.load_business(path.stem)
    result = _read(path, current)
    assert result is not None
    assert result.restored.commit == restore_rollout(store.load(path.stem)).commit == checkpoint
    assert result.offset == len(original)
    proof = _physical_commit(original)
    direct = _read(
        path,
        current,
        offset=len(original),
        max_offset=result.commit_end,
        proven_parent=proof,
        location=SegmentLocation(len(original), *proof, checkpoint.commit_id, checkpoint.commit_id),
    )
    assert direct is not None and direct.restored.commit == checkpoint


def test_only_matching_range_and_parent_proofs_can_skip_business_rows(tmp_path: Path) -> None:
    writer, history = _initial(tmp_path)
    session = writer.session
    path = tmp_path / f"{session.session_id}.jsonl"
    proof = _physical_commit(path.read_bytes())
    writer.store.append_event(
        path.stem,
        Event("run_started", "wide", session.created_at, {"data": "x" * 1_024_000}),
    )
    start = path.stat().st_size
    history.items = [Message(role="assistant", content="new window")]
    first = _commit(writer, history)
    end = path.stat().st_size
    history.append([Message(role="assistant", content="next")])
    latest = _commit(writer, history)
    current = JsonlSessionStore(tmp_path).load_business(path.stem)
    location = SegmentLocation(start, *proof, first.uuid, latest.uuid)
    direct = _read(
        path, current, offset=start, max_offset=end, location=location, proven_parent=proof
    )
    assert direct is not None and direct.restored.commit == writer.latest_commit
    assert direct.read_bytes < 32_768
    assert direct.last_commit == _physical_commit(path.read_bytes())
    for fallback in (
        _read(path, current, offset=start, max_offset=end, location=location),
        _read(path, current, offset=start, max_offset=end, proven_parent=proof),
        _read(path, current, max_offset=end, location=location, proven_parent=proof),
        _read(path, current, offset=start, location=location, proven_parent=proof),
    ):
        assert fallback is not None and fallback.read_bytes > 1_024_000
        assert fallback.last_commit == direct.last_commit
    # Even a matching hint does not authorize a different checkpoint boundary.
    assert (
        _read(
            path, current, offset=start, max_offset=end + 1, location=location, proven_parent=proof
        )
        is None
    )


def test_proof_must_match_index_and_physical_parent(tmp_path: Path) -> None:
    writer, history = _initial(tmp_path)
    path = tmp_path / f"{writer.session.session_id}.jsonl"
    proof = _physical_commit(path.read_bytes())
    start = path.stat().st_size
    history.items = [Message(role="assistant", content="replacement")]
    last = _commit(writer, history)
    end = path.stat().st_size
    current = JsonlSessionStore(tmp_path).load_business(path.stem)
    location = SegmentLocation(start, *proof, last.uuid, last.uuid)

    def read(hint: SegmentLocation, parent: tuple[int, str]) -> CheckpointRead | None:
        return _read(
            path, current, offset=start, max_offset=end, location=hint, proven_parent=parent
        )

    assert read(location, proof) is not None
    assert read(replace(location, parent_offset=None, parent_id=None), proof) is None
    for wrong in ((proof[0], "wrong-id"), (proof[0] + 1, proof[1]), (start, proof[1])):
        stale = replace(location, parent_offset=wrong[0], parent_id=wrong[1])
        assert read(location, wrong) is None
        assert read(stale, proof) is None
        assert read(stale, wrong) is None
    # Still at a valid line boundary, but the physical parent identity changed.
    data = path.read_bytes()
    begin, parent_id = proof
    altered = data[begin:start].replace(parent_id.encode(), b"x" * len(parent_id))
    path.write_bytes(data[:begin] + altered + data[start:])
    current.loaded_source_version = JsonlSessionStore._version(path.stat())
    assert read(location, proof) is None


def test_index_hints_are_checked_against_both_physical_neighbors(tmp_path: Path) -> None:
    writer, history = _initial(tmp_path)
    path = tmp_path / f"{writer.session.session_id}.jsonl"
    parent = writer.latest_commit
    assert parent is not None
    offset = path.stat().st_size
    parent_offset = path.read_bytes().rstrip(b"\n").rindex(b"\n") + 1
    history.items = [Message(role="assistant", content="all new")]
    replacement = _commit(writer, history)
    history.append([Message(role="assistant", content="further changes")])
    last = _commit(writer, history)
    current = JsonlSessionStore(tmp_path).load_business(path.stem)
    location = SegmentLocation(offset, parent_offset, parent.commit_id, replacement.uuid, last.uuid)
    result = _read(path, current, location=location)
    assert result is not None and result.restored.commit == writer.latest_commit
    for stale in (
        replace(location, offset=offset - 1),
        replace(location, parent_offset=parent_offset + 1),
        replace(location, parent_id=None),
        replace(location, parent_offset=None, parent_id=None),
        replace(location, commit_id=last.uuid),
        replace(location, latest_commit_id=replacement.uuid),
    ):
        assert _read(path, current, location=stale) is None
    fake = replace(location, parent_offset=None, parent_id=None)
    assert _read(path, current, offset=offset, max_offset=result.commit_end, location=fake) is None


def test_verified_legacy_first_segment_does_not_seek_for_a_nonexistent_parent(
    tmp_path: Path,
) -> None:
    store = JsonlSessionStore(tmp_path)
    session = Session.new(title="old", persona="default", model="fake")
    session.append(Event("run_started", "old", session.created_at, {"data": "x" * 1_000_000}))
    store.create(session)
    path = tmp_path / f"{session.session_id}.jsonl"
    offset = path.stat().st_size
    history = SessionModelHistory.from_session(session)
    history.append([Message(role="assistant", content="hello")])
    writer = SessionRolloutRecorder(store, session)
    first = _commit(writer, history)
    end = path.stat().st_size
    current = store.load_business(session.session_id)
    location = SegmentLocation(offset, None, None, first.uuid, first.uuid)
    result = _read(path, current, offset=offset, max_offset=end, location=location)
    assert result is not None and result.restored.commit == writer.latest_commit
    assert result.read_bytes < 16_384


def test_chunk_reader_starts_at_segment_not_at_old_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer, history = _initial(tmp_path)
    path = tmp_path / f"{writer.session.session_id}.jsonl"
    start = path.stat().st_size
    history.items = [Message(role="assistant", content="界" * 400_000)]
    _commit(writer, history)
    current = JsonlSessionStore(tmp_path).load_business(path.stem)
    reads: list[tuple[int, int]] = []
    original = JsonlSessionStore._read_snapshot_bytes

    def capture(source: BinaryIO, size: int, check: CancelCheck) -> Iterator[bytes]:
        reads.append((source.tell(), size))
        yield from original(source, size, check)

    monkeypatch.setattr(JsonlSessionStore, "_read_snapshot_bytes", staticmethod(capture))
    result = _read(path, current, offset=start)
    assert result is not None and result.restored.commit == writer.latest_commit
    assert reads == [(start, path.stat().st_size - start)]


def test_context_binds_to_parent_and_later_configuration_applies_once(tmp_path: Path) -> None:
    writer, history = _initial(tmp_path)
    session = writer.session
    path = tmp_path / f"{session.session_id}.jsonl"
    start = path.stat().st_size
    summary = Event("compaction", "cut", session.created_at, {"summary": "cut here"})
    history.items = [
        Message(
            role="system",
            content="cut here",
            meta={"synthetic": "context_summary", "compaction_id": "cut"},
        ),
        *history.items[-2:],
    ]
    history.generation += 1
    epoch = SessionCacheEpoch()
    writer.stage_request(
        history=tuple(history.items),
        model_context=SessionModelContext().snapshot,
        cache_epoch=epoch.prepare(
            persona_id=None, system_prompt="", tools=None, settings={}, model_route="{}"
        ),
        history_generation=history.generation,
        compaction_id=summary.uuid,
        run_id="run",
    )
    writer.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=epoch,
        boundary="provider_input_accepted",
        turn_terminal=False,
        context_events=[summary],
    )
    # Configuration changes are already present in the business projection.
    writer.store.append_event(
        session.session_id,
        Event("channel_change", "voice", session.created_at, {"from": "text", "to": "voice"}),
    )
    cold = JsonlSessionStore(tmp_path)
    current = cold.load_business(path.stem)
    count = len(current.events)
    full = restore_rollout(cold.load(path.stem))
    result = _read(path, current)
    assert result is not None and result.offset == start
    assert result.restored.reason == full.reason == "interrupted_turn"
    assert result.restored.commit == full.commit
    assert result.restored.history.items == full.history.items
    assert current.current_channel == "voice" and len(current.events) == count


@pytest.mark.parametrize("damage", ["parent", "header", "commit", "truncated", "suffix"])
def test_bad_root_or_later_damage_never_returns_earlier_state(tmp_path: Path, damage: str) -> None:
    recorder, history = _initial(tmp_path)
    path = tmp_path / f"{recorder.session.session_id}.jsonl"
    old = path.stat().st_size
    history.items = [Message(role="assistant", content="new history")]
    _commit(recorder, history)
    history.append([Message(role="assistant", content="tail")])
    _commit(recorder, history)
    store = JsonlSessionStore(tmp_path)
    session = store.load_business(path.stem)
    assert _read(path, session) is not None
    rows = [Event.from_jsonl(line.decode()) for line in path.read_bytes()[old:].splitlines()]
    commits = [e for e in rows if e.type == "rollout_commit"]
    if damage == "parent":
        rows[0].payload["parent_commit_id"] = "wrong-parent"
    elif damage == "header":
        rows[0].meta.clear()
    elif damage == "commit":
        commits[0].payload["commit_sha256"] = "damaged"
    elif damage == "suffix":
        commits[1].payload["commit_sha256"] = "damaged"
    altered = b"".join((row.to_jsonl() + "\n").encode() for row in rows)
    path.write_bytes(path.read_bytes()[:old] + (altered[:-8] if damage == "truncated" else altered))
    # Isolate the actual decoding check from the known file version change.
    session.loaded_source_version = store._version(path.stat())
    assert _read(path, session) is None


def test_cancel_and_replacement_do_not_escape_into_a_stale_read(tmp_path: Path) -> None:
    recorder, _ = _initial(tmp_path)
    path = tmp_path / f"{recorder.session.session_id}.jsonl"
    current = JsonlSessionStore(tmp_path).load_business(path.stem)
    calls = 0

    def cancel() -> None:
        nonlocal calls
        calls += 1
        if calls == 4:
            raise ValueError("cancelled")

    with pytest.raises(ValueError, match="cancelled"):
        _read(path, current, cancel_check=cancel)
    calls = 0

    def append() -> None:
        nonlocal calls
        calls += 1
        if calls == 4:
            with path.open("ab") as stream:
                stream.write(b"\n")

    assert _read(path, current, cancel_check=append) is None
