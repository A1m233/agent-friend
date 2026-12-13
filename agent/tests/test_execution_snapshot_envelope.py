"""Recovery cost and exact-byte checks for the disposable execution cache."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path
from typing import Any, NoReturn

import pytest
from agent.sessions import Event, execution_cache
from agent.sessions.execution_cache.codec import encode_state
from agent.sessions.rollout import restore_rollout

from .test_execution_snapshot_cache import _snapshot


def _forbidden(*args: object, **kwargs: object) -> NoReturn:
    raise AssertionError("unnecessary snapshot work")


def test_snapshot_reads_existing_canonical_envelope_without_reencoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache, session, version, source = _snapshot(tmp_path)
    path = cache.path(session.session_id)
    contents = path.read_bytes()
    # Recreate the old writer's canonical JSON independently of the new framing.
    body = json.loads(contents)["body"]
    legacy = execution_cache._encode(
        {"body": body, "sha256": sha256(execution_cache._encode(body)).hexdigest()}
    )
    assert legacy == contents
    path.write_bytes(legacy)
    monkeypatch.setattr(execution_cache, "_encode", _forbidden)
    loaded = cache.try_load(
        session.session_id,
        source_version=version,
        read_source=lambda: (version, sha256(source)),
        is_current=lambda: True,
    )
    assert loaded is not None
    assert loaded.restored_rollout == restore_rollout(session)


@pytest.mark.parametrize("reason", ["stale", "state", "bad_digest", "trailing"])
def test_rejected_snapshot_skips_large_decode_and_source_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    cache, session, version, _source = _snapshot(tmp_path)
    path = cache.path(session.session_id)
    encoded = path.read_bytes()
    if reason == "stale":
        version = (1, 2, 3, 4, 6)
    elif reason == "state":
        path.write_bytes(encoded.replace(b'"hello"', b'"wrong"', 1))
    elif reason == "bad_digest":
        path.write_bytes(encoded[:-66] + b"0" * 64 + b'"}')
    else:
        path.write_bytes(encoded + b"\n")
    original = json.loads

    def small_only(value: bytes | str, **kwargs: Any) -> Any:
        assert len(value) < 1024
        return original(value, **kwargs)

    monkeypatch.setattr("agent.sessions.execution_cache.json.loads", small_only)
    assert (
        cache.try_load(
            session.session_id,
            source_version=version,
            read_source=_forbidden,
            is_current=lambda: True,
        )
        is None
    )


@pytest.mark.parametrize("token", [b"1e999", b"Infinity", b"NaN"])
def test_hashed_state_rejects_nonfinite_numbers(tmp_path: Path, token: bytes) -> None:
    cache, session, version, _source = _snapshot(tmp_path)
    path = cache.path(session.session_id)
    body = execution_cache._encode(json.loads(path.read_bytes())["body"])
    invalid = body.replace(b'"content":"hello"', b'"content":"hello","extra":' + token, 1)
    assert invalid != body
    digest = sha256(invalid).hexdigest().encode("ascii")
    path.write_bytes(b'{"body":' + invalid + b',"sha256":"' + digest + b'"}')
    assert (
        cache.try_load(
            session.session_id,
            source_version=version,
            read_source=_forbidden,
            is_current=lambda: True,
        )
        is None
    )


def test_capture_detaches_event_fields_without_per_event_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache, session, version, _source = _snapshot(tmp_path)
    commit = restore_rollout(session).commit
    assert commit is not None
    original = cache.path(session.session_id).read_bytes()
    monkeypatch.setattr(Event, "to_jsonl", _forbidden)
    assert cache.publish(session, commit, source_version=version, is_current=lambda: True)
    assert cache.path(session.session_id).read_bytes() == original
    session.events[0].meta["nested"] = {"key": [1]}
    state = encode_state(session, commit)
    session.events[0].meta["nested"]["key"].append(2)
    session.events[1].payload["content"] = "changed"
    assert state["events"][0]["meta"]["nested"] == {"key": [1]}
    assert state["events"][1]["payload"]["content"] == "hello"
