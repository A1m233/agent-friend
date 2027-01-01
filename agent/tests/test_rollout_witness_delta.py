"""Physical witness compression must be invisible to logical replay and cache recovery."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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
    rollout,
    rollout_encoding,
)
from agent.sessions.errors import SessionCorruptError
from agent.sessions.rollout_encoding import RolloutDecoder, RolloutEncoder
from llm_providers.request_witness import ProviderRequestWitness, witness_from_body

FIELDS = ("transcript_item_digests", "transcript_item_roles", "transcript_item_domains")
DELTA = "final_wire_witness_delta"
WIRE = "final_wire_witness"


def _witness(count: int) -> ProviderRequestWitness:
    messages = [{"role": "user", "content": f"雪🙂-{i}"} for i in range(count)]
    return witness_from_body(
        json.dumps({"messages": messages}).encode(),
        provider_id="local",
        transport="test",
        transform_identity="test:v1",
    )


def _commit(i: int, count: int | None, **overrides: Any) -> Event:
    return Event(
        "rollout_commit",
        f"c{i}",
        datetime(2027, 1, 1, tzinfo=UTC),
        {
            "schema_version": 3,
            "session_identity": "session",
            "rollout_id": "rollout",
            "segment_id": "segment",
            "commit_id": f"c{i}",
            "base_commit_id": f"c{i - 1}" if i else None,
            "turn_terminal": True,
            "model_context": rollout.serialize_model_context(SessionModelContext()),
            "epoch_manifest": {"envelope": None},
            "active_event_uuids": [],
            WIRE: rollout.serialize_witness(_witness(count)) if count is not None else None,
            **overrides,
        },
    )


def _read(decoder: RolloutDecoder, records: list[Event], materialize: bool = True) -> Event:
    return [
        decoder.decode(Event.from_jsonl(record.to_jsonl()), materialize=materialize)
        for record in records
    ][-1]


@pytest.mark.parametrize("materialize", [True, False])
def test_prefix_is_shared_across_input_commit_but_not_used_as_its_witness(
    materialize: bool,
) -> None:
    encoder, decoder = RolloutEncoder(), RolloutDecoder()
    first = _commit(0, 100)
    original = copy.deepcopy(first)
    decoded = _read(decoder, encoder.encode(first), materialize)
    assert first == decoded == original
    first.payload[WIRE][FIELDS[0]].clear()
    decoded.payload[WIRE][FIELDS[2]][0] = "changed"
    user = _commit(1, None, boundary="user_input_accepted", turn_terminal=False)
    assert _read(decoder, encoder.encode(user), materialize) == user
    prepared = replace(user, type="rollout_request_prepared", uuid="pending")
    assert _read(decoder, encoder.encode(prepared), materialize) == prepared
    # An aborted attempt on an unpublished encoder must not poison either dictionary.
    encoder.fork().encode(_commit(2, 0))
    for i in (2, 3):
        current = _commit(i, 101)
        current.payload[WIRE]["request_digest"] = f"attempt-{i}"
        records = encoder.encode(current)
        delta = records[-1].payload[DELTA]
        assert delta["prefix"] == (100 if i == 2 else 101)
        assert all(len(delta["value"][field]) == (1 if i == 2 else 0) for field in FIELDS)
        assert _read(decoder, records, materialize) == current


@pytest.mark.parametrize("field", FIELDS)
def test_local_edits_share_rows_only_when_all_three_columns_match(field: str) -> None:
    encoder, decoder = RolloutEncoder(), RolloutDecoder()
    _read(decoder, encoder.encode(_commit(0, 7)))
    edited = _commit(1, 7)
    edited.payload[WIRE][field][2] = '雪"\\,]\n'
    for i, event, bounds in (
        (1, edited, (2, 4)),
        (2, _commit(2, 7), (2, 4)),
        (3, _commit(3, 4), (4, 0)),
        (4, _commit(4, 0), (0, 0)),
        (5, _commit(5, 5), (0, 0)),
    ):
        records = encoder.encode(event)
        delta = records[-1].payload[DELTA]
        assert (delta["prefix"], delta["suffix"]) == bounds, i
        assert _read(decoder, records) == event


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_format_and_discontinuous_bases(version: int) -> None:
    encoder, decoder = RolloutEncoder(), RolloutDecoder()
    legacy = _commit(0, 2, schema_version=version)
    records = encoder.encode(legacy)
    assert DELTA not in records[-1].payload
    assert records[-1].payload[WIRE] == legacy.payload[WIRE]
    assert _read(decoder, records) == legacy
    for event in (
        _commit(1, 3),
        _commit(2, 4, base_commit_id="another"),
        _commit(3, 5, rollout_id="different"),
        _commit(4, 5, rollout_id="different", segment_id="new"),
        _commit(5, None),
        _commit(6, 6),
    ):
        records = encoder.encode(event)
        if event.payload[WIRE] is not None:
            assert records[-1].payload[DELTA]["prefix"] == 0
        assert _read(decoder, records) == event


@pytest.mark.parametrize("materialize", [False, True])
def test_reject_corruption_without_advancing_either_dictionary(materialize: bool) -> None:
    encoder, decoder = RolloutEncoder(), RolloutDecoder()
    _read(decoder, encoder.encode(_commit(0, 2)), materialize)
    current = _commit(1, 3, active_event_uuids=["active"])
    (record,) = encoder.encode(current)
    delta = record.payload[DELTA]
    value = delta["value"]
    changes: tuple[dict[str, Any], ...] = (
        {"base_commit_id": "unrelated"},
        {"commit_id": "other"},
        {"session_identity": "other"},
        {"schema_version": 2},
        {WIRE: None},
        {DELTA: None},
        {DELTA: {**delta, "prefix": True}},
        {DELTA: {**delta, "prefix": 3}},
        {DELTA: {**delta, "suffix": -1}},
        {DELTA: {**delta, "suffix": 1}},
        {DELTA: {**delta, "sha256": "0" * 64}},
        {DELTA: {**delta, "value": {**value, "request_digest": "other"}}},
        {DELTA: {**delta, "value": {**value, FIELDS[0]: []}}},
        {DELTA: {**delta, "value": {**value, FIELDS[1]: [0]}}},
        *({DELTA: {**delta, "value": {**value, key: ["other"]}}} for key in FIELDS),
        {"active_event_delta": {**record.payload["active_event_delta"], "sha256": "bad"}},
    )
    for change in changes:
        with pytest.raises(SessionCorruptError):
            decoder.decode(
                replace(record, payload={**record.payload, **change}), materialize=materialize
            )
    assert decoder.decode(record, materialize=materialize) == current


def test_no_serialization_of_verified_witness_columns_on_an_append(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    encoder, decoder = RolloutEncoder(), RolloutDecoder()
    canonical = rollout_encoding._canonical_bytes
    first = _commit(0, 1000)
    _read(decoder, encoder.encode(first))
    historical_digest = first.payload[WIRE][FIELDS[0]][0].encode()
    encoded_sizes: list[int] = []

    def count(value: object) -> bytes:
        data = canonical(value)
        assert historical_digest not in data
        encoded_sizes.append(len(data))
        return data

    monkeypatch.setattr(rollout_encoding, "_canonical_bytes", count)
    current = _commit(1, 1001)
    records = encoder.encode(current)
    assert _read(decoder, records) == current
    assert max(encoded_sizes) < 1500
    assert len(records[-1].to_jsonl()) < 2000


def test_hundred_turns_write_every_historical_row_once() -> None:
    encoder, decoder = RolloutEncoder(), RolloutDecoder()
    source = rollout.serialize_witness(_witness(1100))
    assert source is not None
    stored = logical = rows = 0
    for turn in range(100):
        incoming = _commit(turn * 2, None, turn_terminal=False)
        assert _read(decoder, encoder.encode(incoming)) == incoming
        witness = {**source, "request_digest": f"request-{turn}"}
        for key in FIELDS:
            witness[key] = source[key][: 1001 + turn]
        event = _commit(turn * 2 + 1, None, final_wire_witness=witness)
        records = encoder.encode(event)
        assert _read(decoder, records) == event
        rows += len(records[-1].payload[DELTA]["value"][FIELDS[0]])
        stored += sum(len(record.to_jsonl().encode()) for record in records)
        logical += len(event.to_jsonl().encode())
    assert rows == 1100
    assert stored < logical // 10


def test_v3_tail_identity_edit_reuses_physical_prefix_without_reusing_hash() -> None:
    encoder, decoder = RolloutEncoder(), RolloutDecoder()
    ids = [str(i) for i in range(1000)]
    _read(decoder, encoder.encode(_commit(0, 1, active_event_uuids=ids)))
    edited = [*ids[:-1], "changed"]
    candidate = encoder.next_identities("c0", edited)
    assert candidate.keep == 0
    current = _commit(1, 1, active_event_uuids=edited)
    records = encoder.encode(current, identities=candidate)
    delta = records[-1].payload["active_event_delta"]
    assert delta["prefix"] == 999 and delta["suffix"] == ["changed"]
    assert _read(decoder, records) == current


def test_failed_witness_encoding_does_not_publish_references() -> None:
    encoder = RolloutEncoder()
    malformed = _commit(0, 1)
    malformed.payload[WIRE][FIELDS[0]].clear()
    with pytest.raises(SessionCorruptError, match="columns"):
        encoder.encode(malformed)
    current = _commit(0, 1)
    assert _read(RolloutDecoder(), encoder.encode(current)) == current


def test_identical_columns_from_another_owner_cannot_cross_an_empty_commit() -> None:
    encoder = RolloutEncoder()
    encoder.encode(_commit(0, 3))
    encoder.encode(_commit(1, None, turn_terminal=False))
    records = encoder.encode(_commit(2, 4))
    # Same three columns and same immediate parent ID, but the last request
    # belonged to a different commit. Matching bytes alone are insufficient.
    other, decoder = RolloutEncoder(), RolloutDecoder()
    _read(decoder, other.encode(_commit(0, 3, commit_id="other")))
    _read(decoder, other.encode(_commit(1, None, turn_terminal=False, base_commit_id="other")))
    with pytest.raises(SessionCorruptError, match="witness digest"):
        _read(decoder, records)


def test_checkpoint_suffix_and_full_replay_agree_after_restart(tmp_path: Path) -> None:
    store = JsonlSessionStore(tmp_path)
    session = Session.new(title="wire", persona="default", model="fake")
    store.create(session)
    history = SessionModelHistory(
        items=[Message(role="assistant", content="answer")],
        active_event_uuids=(session.session_id,),
    )
    recorder = SessionRolloutRecorder(store, session)
    recorder.note_final_wire(_witness(12), {"attempt": 1})
    recorder.commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
    )
    loaded = store.load(session.session_id)
    restored = restore_rollout(loaded)
    base = restored.commit
    assert base is not None and base.schema_version == 3
    assert base.final_wire_witness == _witness(12)
    with pytest.raises(ValueError, match="seed"):
        RolloutEncoder().seed("other", base.active_event_uuids, restored=base)
    path = tmp_path / f"{session.session_id}.jsonl"
    offset = path.stat().st_size
    resumed = SessionRolloutRecorder(store, loaded, restored=base)
    resumed.note_final_wire(_witness(13), {"attempt": 2})
    resumed.commit(
        history=restored.history,
        model_context=restored.model_context,
        cache_epoch=restored.cache_epoch,
        boundary="assistant_completed",
        turn_terminal=True,
    )
    records = [
        Event.from_jsonl(line) for line in path.read_bytes()[offset:].decode("utf-8").splitlines()
    ]
    assert records[-1].payload[DELTA]["prefix"] == 12
    replayed = _read(RolloutDecoder.from_commit(base), records)
    assert replayed == store.load(session.session_id).events[-1]
    assert replayed.payload[WIRE] == rollout.serialize_witness(_witness(13))
    for wrong in (
        None,
        _witness(11),
        replace(_witness(12), transcript_item_domains=("other",) * 12),
        replace(_witness(12), transcript_item_roles=()),
    ):
        with pytest.raises(SessionCorruptError, match="witness"):
            _read(RolloutDecoder.from_commit(replace(base, final_wire_witness=wrong)), records)
