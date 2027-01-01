"""Large execution snapshots keep the working set bounded and publish atomically."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from agent.sessions import execution_cache
from agent.sessions.execution_cache import blocks
from agent.sessions.execution_cache.codec import RECOVERY_SEMANTICS_VERSION, SNAPSHOT_SCHEMA_VERSION
from agent.sessions.query import CancelCheck

from .test_execution_snapshot_cache import _snapshot


def _body() -> dict[str, Any]:
    return {
        "schema": SNAPSHOT_SCHEMA_VERSION,
        "semantics": RECOVERY_SEMANTICS_VERSION,
        "session_id": "synthetic",
        "source_version": [1, 2, 10, 4, 5],
        "source_sha256": sha256(b"0123456789").hexdigest(),
        "state": {
            "events": [{"seq": i, "content": "a" * 120} for i in range(4000)],
            "commit": {
                "messages": [{"role": "tool", "content": '🌍中文\r\n\t"\0' * 65000}],
                "item_sources": [[str(i)] for i in range(5000)],
                "metadata": {"active": True, "ratio": 1.5, "blank": None},
            },
        },
    }


def _write(path: Path, body: dict[str, Any]) -> None:
    def bounded(value: object) -> bytes:
        encoded = execution_cache._encode(value)
        assert len(encoded) <= blocks._RECORD
        return encoded

    stream = blocks.encode(body, bounded)
    assert not isinstance(stream.data, bytes)
    stats = {"serialization_ms": 0.0, "serialization_cpu_ms": 0.0}
    with path.open("wb") as target:
        stream.write(target, stats)
    assert stats["serialization_ms"] > 0
    assert stream.size == path.stat().st_size > blocks._INLINE


def _load(path: Path, cancel: CancelCheck = None) -> object:
    header, size, read = execution_cache._snapshot_header(path, "synthetic", cancel)
    assert header["source_version"] == [1, 2, 10, 4, 5]
    assert size == path.stat().st_size
    return read()


def test_records_and_oversized_string_are_never_encoded_or_decoded_in_one_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "base.json"
    expected = _body()
    expected["source_sha256"] = None
    expected["source_anchor"] = sha256(b"anchor").hexdigest()
    _write(path, expected)
    with path.open("rb") as source:
        assert max(map(len, source)) <= blocks._RECORD + 32
    loads = json.loads

    def bounded(data: bytes | str, **kwargs: Any) -> object:
        assert len(data) <= blocks._RECORD + 32
        return loads(data, **kwargs)

    def no_large_read(_path: Path) -> bytes:
        raise AssertionError("a large snapshot must be read a record at a time")

    monkeypatch.setattr(json, "loads", bounded)
    monkeypatch.setattr(Path, "read_bytes", no_large_read)
    header, _, read = execution_cache._snapshot_header(path, "synthetic", None)
    assert header["source_anchor"] == expected["source_anchor"]
    assert header["source_sha256"] is None
    assert read() == expected["state"]


def test_oversized_legacy_envelope_is_a_cache_miss_before_reading_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "base.json"
    legacy = execution_cache._encode(_body())
    path.write_bytes(b'{"body":' + legacy + execution_cache._trailer(legacy))
    assert path.stat().st_size > blocks._INLINE

    def no_large_read(_path: Path) -> bytes:
        raise AssertionError("rebuild from the journal instead")

    monkeypatch.setattr(Path, "read_bytes", no_large_read)
    with pytest.raises(ValueError, match="framing"):
        _load(path)


@pytest.mark.parametrize(
    "fault", ["truncated", "changed", "appended", "huge_length", "oversize", "version"]
)
def test_block_reader_rejects_damaged_snapshot(tmp_path: Path, fault: str) -> None:
    path = tmp_path / "base.json"
    _write(path, _body())
    data = path.read_bytes()
    if fault == "truncated":
        changed = data[:-1]
    elif fault == "changed":
        changed = data.replace(b'"seq":1,', b'"seq":2,', 1)
        if changed == data:
            changed = data.replace(b'"seq":1}', b'"seq":2}', 1)
    elif fault == "appended":
        changed = data + b"\n"
    elif fault == "huge_length":
        changed = data.replace(b'["object",2]', b'["object",999999999999]', 1)
    elif fault == "oversize":
        changed = data.replace(
            b'["object",2]', b'["value","' + b"a" * (blocks._RECORD + 1) + b'"]', 1
        )
    else:
        changed = data.replace(b"blocks-1", b"blocks-2", 1)
    assert changed != data
    path.write_bytes(changed)
    with pytest.raises(ValueError):
        _load(path)


def test_large_read_rejects_race_and_checks_for_preemption_between_records(tmp_path: Path) -> None:
    path = tmp_path / "base.json"
    body = _body()
    _write(path, body)
    calls = 0

    def cancel() -> None:
        nonlocal calls
        calls += 1
        if calls == 17:
            raise InterruptedError("foreground input arrived")

    with pytest.raises(InterruptedError):
        _load(path, cancel)
    assert calls == 17
    assert _load(path) == body["state"]
    _, _, read = execution_cache._snapshot_header(path, "synthetic", None)
    body["source_version"] = [1, 2, 10, 4, 6]
    _write(path, body)
    with pytest.raises(ValueError):
        read()


@pytest.mark.parametrize("outcome", ["publish", "changed", "write_error", "replace_error"])
def test_streaming_publish_releases_guard_and_discards_stale_or_failed_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    cache, session, _, _ = _snapshot(tmp_path)
    sid = session.session_id
    target = cache.path(sid)
    previous = target.read_bytes()
    temporary = target.with_suffix(".tmp")
    temporary.write_bytes(b"previous writer crashed")
    in_guard = False

    @contextmanager
    def guard(session_id: str) -> Iterator[None]:
        nonlocal in_guard
        assert session_id == sid and not in_guard
        in_guard = True
        try:
            yield
        finally:
            in_guard = False

    def encode(value: object) -> bytes:
        assert not in_guard
        if outcome == "write_error":
            raise OSError("failed during encoding")
        return execution_cache._encode(value)

    def current() -> bool:
        assert in_guard
        return outcome != "changed"

    replace = os.replace

    def atomic(stage: Path, destination: Path) -> None:
        assert in_guard
        if outcome == "replace_error":
            raise OSError("interrupted before replace")
        replace(stage, destination)

    monkeypatch.setattr(cache, "_maintenance_guard", guard)
    monkeypatch.setattr(os, "replace", atomic)
    body = _body()
    body["session_id"] = sid
    encoded = blocks.encode(body, encode)

    def run() -> bool:
        return cache._publish_encoded(sid, encoded, current, {}, suffix=False)

    if outcome.endswith("error"):
        with pytest.raises(OSError):
            run()
    else:
        assert run() == (outcome == "publish")
    assert not in_guard and not temporary.exists()
    if outcome == "publish":
        _, size, read = execution_cache._snapshot_header(target, sid, None)
        assert size == encoded.size
        assert read() == body["state"]
    else:
        assert target.read_bytes() == previous
