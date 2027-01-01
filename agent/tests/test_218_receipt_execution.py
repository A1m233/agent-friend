"""Direct ownership, timing, and failure boundaries of the receipt handoff."""

from __future__ import annotations

import gc
import weakref
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Event as Signal
from threading import current_thread
from unittest.mock import patch

import pytest
from agent.sessions import Event, JsonlSessionStore
from agent.sessions.business_index import receipt_execution as shared
from agent.sessions.execution_cache.receipts import ReceiptSuffixes
from agent.sessions.execution_cache.revision import revision
from agent.sessions.query import CancelCheck
from agent.sessions.steering import received_input_event
from agent.sessions.store_types import SessionReadState, version_of

from .test_session_write_compatibility import _seed

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _identity(
    events: Iterator[Event], state: SessionReadState, check: CancelCheck
) -> Iterator[Event]:
    return events


def _offer(
    path: Path, owner: shared.ReceiptExecution, prime: shared._Prime = _identity
) -> shared.SharedRead:
    version = version_of(path.stat())
    slot = owner.begin(path.stem, path, version, prime)
    state = SessionReadState()
    store = JsonlSessionStore(path.parent)
    for event in store._iter_journal(path.stem, state, materialize_rollout=False):
        slot.offer(event, state)
    with path.open("rb") as source:
        slot.seal(state, revision(source, version, version[2]).anchor)
    return slot


def _append(path: Path, receipts: ReceiptSuffixes, uid: str) -> Event:
    item = received_input_event(
        uid, "run", {"content": uid}, request_fingerprint=uid, source={}, ts=NOW
    )
    data = (item.to_jsonl() + "\n").encode()
    before = version_of(path.stat())
    with path.open("ab") as f:
        f.write(data)
    receipts.record(path.stem, before, version_of(path.stat()), data)
    return item


@pytest.mark.parametrize("legacy", [1, 2])
@pytest.mark.parametrize("extra", [0, 2])
def test_authorized_end_of_stream_includes_exact_receipts(
    tmp_path: Path, legacy: int, extra: int
) -> None:
    path = _seed(tmp_path, legacy)
    owner, receipts = shared.ReceiptExecution(), ReceiptSuffixes()
    published: list[SessionReadState] = []
    drained = Signal()
    count = len(path.read_bytes().splitlines())

    def prime(
        events: Iterator[Event], state: SessionReadState, check: CancelCheck
    ) -> Iterator[Event]:
        for index, item in enumerate(events, 1):
            yield item
            if index == count:
                drained.set()
        published.append(state)

    _offer(path, owner, prime)
    assert drained.wait(5)
    assert not published
    items = [_append(path, receipts, str(i)) for i in range(extra)]
    version = version_of(path.stat())
    candidate = owner.take(path.stem, path, version, receipts, None)
    assert candidate is not None
    session, state = candidate
    assert published == [state]
    assert state.source_version == session.loaded_source_version == version
    assert state.event_count == state.physical_event_count == count + extra
    assert session.restored_rollout and session.restored_rollout.commit
    assert session.execution_snapshot_digest
    if items:
        assert session.events[-extra:] == items
    assert owner.stats["status"] == "taken"
    assert owner.take(path.stem, path, version, receipts, None) is None


@pytest.mark.parametrize("damage", ["unsigned", "tail", "replacement", "cancel", "bad_anchor"])
def test_no_eof_on_unverifiable_or_cancelled_source(tmp_path: Path, damage: str) -> None:
    path = _seed(tmp_path)
    owner, receipts = shared.ReceiptExecution(), ReceiptSuffixes()
    published = Signal()

    def prime(
        events: Iterator[Event], state: SessionReadState, check: CancelCheck
    ) -> Iterator[Event]:
        yield from events
        published.set()

    slot = _offer(path, owner, prime)
    if damage == "unsigned":
        _append(path, ReceiptSuffixes(), "ignored")
    elif damage == "tail":
        base = version_of(path.stat())
        _append(path, receipts, "one")
        data = path.read_bytes()
        path.write_bytes(data[:-3] + b"xx\n")
        receipts = ReceiptSuffixes()
        receipts.record(path.stem, base, version_of(path.stat()), data[base[2] :])
    elif damage == "replacement":
        other = path.with_suffix(".new")
        other.write_bytes(path.read_bytes())
        other.replace(path)
    elif damage == "bad_anchor":
        slot._anchor = "not the verified anchor"
    else:
        owner.cancel(path.stem)
    assert owner.take(path.stem, path, version_of(path.stat()), receipts, None) is None
    assert slot._done.wait(5)
    assert not published.is_set()


def test_replay_failure_is_optional_and_position_limits_never_wait(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    owner = shared.ReceiptExecution()
    release = Signal()

    def stalled(
        events: Iterator[Event], state: SessionReadState, check: CancelCheck
    ) -> Iterator[Event]:
        assert release.wait(5)
        raise OSError("unavailable staging")

    try:
        with patch.object(shared, "_MAX_ROWS", 1):
            slot = _offer(path, owner, stalled)
        assert owner.stats["status"] == "overflow"
        assert owner.stats["peak_rows"] == 1
        assert owner.stats["overflow_offset"] == owner.stats["offered_bytes"]
        assert not slot._done.is_set()
    finally:
        release.set()
    assert slot._done.wait(5)
    failed = _offer(path, owner, stalled)
    assert failed._done.wait(5)
    assert owner.stats["status"] == "failed"
    assert owner.take(path.stem, path, version_of(path.stat()), ReceiptSuffixes(), None) is None


def test_byte_limit_and_expiry_release_the_single_worker(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    owner = shared.ReceiptExecution()
    with patch.object(shared, "_MAX_BYTES", 1):
        over = _offer(path, owner)
    assert over._done.wait(5)
    assert owner.stats["status"] == "overflow"
    with patch.object(shared, "_IDLE_SECONDS", 0.05):
        expired = _offer(path, owner)
        assert expired._done.wait(5)
    assert owner.stats["status"] == "expired"
    slot = _offer(path, owner)
    owner.cancel("unrelated")
    assert owner.stats["status"] == "sealed"
    owner.cancel()
    assert slot._done.wait(5)
    assert owner.stats["status"] == "discarded"


def test_expanded_arrays_count_against_the_queue_budget(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    version = version_of(path.stat())
    owner = shared.ReceiptExecution()
    slot = owner.begin(path.stem, path, version, _identity)
    first = path.read_bytes().splitlines(keepends=True)[0]
    slot.offer(
        Event.from_jsonl(first.decode()),
        SessionReadState(source_version=version, record_size=len(first)),
    )
    ids = ["shared"] * 1024
    # A small physical delta can expand to many repeated references.
    payload = {"active_event_uuids": ids, "final_wire_witness": {"transcript_item_roles": ids}}
    with patch.object(shared, "_MAX_BYTES", 12_000):
        slot.offer(
            Event("rollout_commit", "candidate", NOW, payload),
            SessionReadState(source_version=version, record_offset=len(first), record_size=32),
        )
    assert slot._done.wait(5)
    assert owner.stats["status"] == "overflow"


@pytest.mark.parametrize("interruption", ["caller", "close", "replace", "rewrite"])
def test_claim_is_cancellable_and_rechecked_after_worker_finishes(
    tmp_path: Path, interruption: str
) -> None:
    path = _seed(tmp_path)
    owner, receipts = shared.ReceiptExecution(), ReceiptSuffixes()
    release, holding, stop = Signal(), Signal(), Signal()
    version = version_of(path.stat())

    def held_after_consume(
        events: Iterator[Event], state: SessionReadState, check: CancelCheck
    ) -> Iterator[Event]:
        yield from events
        holding.set()
        assert release.wait(5)

    def cancel_check() -> None:
        if stop.is_set():
            raise OSError("new input")

    slot = _offer(path, owner, held_after_consume)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(owner.take, path.stem, path, version, receipts, cancel_check)
        try:
            assert holding.wait(5)
            # A second caller must not be allowed to invalidate the first claimant.
            assert owner.take(path.stem, path, version, receipts, None) is None
            assert owner.stats["status"] == "claimed"
            if interruption == "caller":
                stop.set()
                with pytest.raises(OSError, match="new input"):
                    pending.result(2)
            else:
                if interruption == "close":
                    owner.cancel()
                elif interruption == "replace":
                    replacement = owner.begin("another", path, version, _identity)
                    assert replacement.stats["status"] == "busy"
                else:
                    _append(path, receipts, "unexpected")
                    release.set()
                assert pending.result(2) is None
        finally:
            release.set()
    assert slot._done.wait(5)
    assert slot.stats["status"] != "taken"
    assert owner.take(path.stem, path, version, receipts, None) is None


def test_close_releases_unclaimed_worker_and_borrowed_rows(tmp_path: Path) -> None:
    path = _seed(tmp_path)
    owner = shared.ReceiptExecution()
    started, closed = Signal(), Signal()
    borrowed: list[weakref.ReferenceType[Event]] = []

    def observe(
        events: Iterator[Event], state: SessionReadState, check: CancelCheck
    ) -> Iterator[Event]:
        assert current_thread().daemon
        try:
            for event in events:
                borrowed.append(weakref.ref(event))
                started.set()
                yield event
        finally:
            closed.set()

    slot = _offer(path, owner, observe)
    assert started.wait(5)
    owner.cancel()
    assert closed.wait(5)
    assert slot._done.wait(5)
    gc.collect()
    assert borrowed and all(ref() is None for ref in borrowed)
