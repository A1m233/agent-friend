"""The v1 identity digest is over the complete JSON array, even on a prefix hit."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

import pytest
from agent.sessions import rollout_encoding
from agent.sessions.errors import SessionCorruptError
from agent.sessions.events import Event
from agent.sessions.rollout_encoding import RolloutDecoder, RolloutEncoder


def commit(i: int, active: list[str]) -> Event:
    return Event(
        "rollout_commit",
        f"record-{i}",
        datetime(2026, 1, 1, tzinfo=UTC),
        {
            "commit_id": f"c{i}",
            "base_commit_id": f"c{i - 1}" if i else None,
            "model_context": {},
            "epoch_manifest": {"envelope": {}},
            "active_event_uuids": active,
        },
    )


@pytest.mark.parametrize("materialize", [False, True])
def test_append_only_import_serializes_each_identity_once(
    monkeypatch: pytest.MonkeyPatch, materialize: bool
) -> None:
    encoder, decoder = RolloutEncoder(), RolloutDecoder()
    ids = [f"id-{i}" for i in range(1000)]
    records = [
        record for i in range(len(ids)) for record in encoder.encode(commit(i, ids[: i + 1]))
    ]
    serialized = 0

    def count(value: object, **kwargs: Any) -> str:
        nonlocal serialized
        if isinstance(value, list):
            serialized += len(value)
        return json.dumps(value, **kwargs)

    monkeypatch.setattr(rollout_encoding, "json", SimpleNamespace(dumps=count))
    for record in records:
        decoded = decoder.decode(record, materialize=materialize)
        if record.type == "rollout_commit":
            active = decoded.payload["active_event_uuids"]
            assert active == ids[: len(active)]
    assert decoded.payload["active_event_uuids"] == ids
    assert serialized == len(ids)


def test_rewrite_reset_legacy_and_escaped_ids_keep_v1_digest() -> None:
    encoder, decoder = RolloutEncoder(), RolloutDecoder()
    a, b, c = '雪"\n', "comma,]\\", "\x00🙂"
    histories = [[a], [a, b, c], [a, b, c], [a, c], [a, c, b], [a], [], [c], [c, b]]
    restored = []
    for i, ids in enumerate(histories):
        original = commit(i, ids)
        *values, delta = encoder.encode(original)
        for value in values:
            decoder.decode(value)
        raw = json.dumps(ids, ensure_ascii=False, separators=(",", ":")).encode()
        assert delta.payload["active_event_delta"]["sha256"] == sha256(raw).hexdigest()
        # An unencoded legacy commit interrupts an otherwise continuous chain.
        restored.append(decoder.decode(original if i == 3 else delta))
    assert [event.payload["active_event_uuids"] for event in restored] == histories


def test_failed_or_mutated_delta_does_not_poison_the_verified_prefix() -> None:
    encoder, decoder = RolloutEncoder(), RolloutDecoder()
    for record in encoder.encode(commit(0, ["one"])):
        first = decoder.decode(record)
    first.payload["active_event_uuids"][0] = "mutated"
    expected = commit(1, ["one", "two"])
    (record,) = encoder.encode(expected)
    delta = record.payload["active_event_delta"]
    for change, reason in (
        ({"base_commit_id": "wrong"}, "different base"),
        ({"active_event_delta": {**delta, "prefix": True}}, "invalid rollout identity"),
        ({"active_event_delta": {**delta, "suffix": ["tampered"]}}, "digest mismatch"),
        ({"active_event_delta": {**delta, "sha256": "0" * 64}}, "digest mismatch"),
    ):
        with pytest.raises(SessionCorruptError, match=reason):
            decoder.decode(replace(record, payload={**record.payload, **change}))
    assert decoder.decode(record) == expected
