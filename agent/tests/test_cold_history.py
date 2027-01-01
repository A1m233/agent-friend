"""Contracts for resident views of verified historical JSONL ranges."""

from __future__ import annotations

import copy
import errno
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from agent.sessions import (
    Event,
    JsonlSessionStore,
    Session,
    SessionCacheEpoch,
    SessionModelContext,
    SessionModelHistory,
    SessionRolloutRecorder,
)
from agent.sessions.active_history import ActiveHistory
from agent.sessions.cold_history import (
    AppendProjection,
    ColdHistory,
    encode_event,
    is_projected,
    usage_positions,
)
from agent.sessions.errors import HistoryRecoveryError
from agent.sessions.events import EventType
from agent.sessions.mutations import append_to_session
from agent.sessions.residency import retained_bytes


def _large_event() -> Event:
    return Event(
        "assistant_message",
        "answer",
        datetime.now(UTC),
        {"content": "世界" * 8_000, "partial": False},
        {
            "run_id": "run",
            "context_usage": {
                "model": "model",
                "prompt_tokens": 987,
                "input_anchor": {"large": "token" * 6_000},
                "cache_diagnostics": {
                    "cache_namespace": "namespace",
                    "cross_turn_lineage": {"version": 1},
                },
            },
        },
    )


def _make(
    tmp_path: Path, event: Event, *, raw: bool = True, ending: bytes = b"\n"
) -> tuple[ColdHistory, Event]:
    path = tmp_path / "source.jsonl"
    prefix = b'{"old":"line"}\n'
    row = event.to_jsonl().encode() + ending
    path.write_bytes(prefix + row)
    source = ColdHistory(path, JsonlSessionStore._version(path.stat()))
    digest = sha256(row).hexdigest() if raw else None
    return source, source.project(event, len(prefix), len(row), digest)


@pytest.mark.parametrize("raw", [True, False])
@pytest.mark.parametrize("ending", [b"", b"\n", b"\r\n", b"\r"])
def test_mapping_reads_and_reopened_cache_preserve_event_values(
    tmp_path: Path, raw: bool, ending: bytes
) -> None:
    original = _large_event()
    source, projected = _make(tmp_path, original, raw=raw, ending=ending)
    assert is_projected(projected)
    encoded = json.dumps(encode_event(projected))
    assert "token" * 8 not in encoded and str(tmp_path) not in encoded
    assert len(encoded) < 1200
    reopened = source.decode_event(json.loads(encoded))
    assert encode_event(reopened) == encode_event(projected)
    for event in (projected, reopened):
        assert event == original and original == event
        assert event.payload["content"] == original.payload["content"]
        assert event.meta.get("context_usage") == original.meta["context_usage"]
        assert event.payload.get("absent", 42) == 42
        with pytest.raises(KeyError):
            _ = event.payload["absent"]
        assert event.to_jsonl() == original.to_jsonl()
        assert dict(event.meta) == original.meta
        assert {**event.meta} == original.meta
        assert list(event.meta.items()) == list(original.meta.items())
        assert list(event.meta.values()) == list(original.meta.values())
        assert event.meta | {"extra": True} == original.meta | {"extra": True}
        assert {"extra": True} | event.meta == {"extra": True} | original.meta
        assert event.meta.copy() == original.meta
        assert copy.copy(event.meta) == original.meta
        assert copy.deepcopy(event) == original
        assert asdict(event) == asdict(original)
        assert Session._committed_event(event) == original
        with pytest.raises(TypeError):
            event.meta["context_usage"]["model"] = "bad"


def test_indexing_committing_and_memory_accounting_do_not_load_old_bodies(tmp_path: Path) -> None:
    original = _large_event()
    source, event = _make(tmp_path, original)
    reference = ActiveHistory.from_prefix(object(), [original])
    projected = ActiveHistory.from_prefix(object(), [event])
    with patch.object(Path, "open", side_effect=AssertionError("unexpected journal read")):
        assert is_projected(event)
        assert event.meta["run_id"] == "run"
        assert "context_usage" in event.meta
        assert not event.payload["partial"]
        committed = Session._committed_event(event)
        assert is_projected(committed)
        projected.active([event])
        reference.active([original])
        assert projected.usage_positions == reference.usage_positions
        assert retained_bytes(event) < retained_bytes(original) / 4
        assert source.decode_event(encode_event(event)).meta.get("run_id") == "run"
        assert source.project(event, 0, source.version[2]) is event


@pytest.mark.parametrize("damage", ["modified", "truncated", "replaced", "missing"])
def test_late_source_changes_are_rejected_even_after_successful_access(
    tmp_path: Path, damage: str
) -> None:
    original = _large_event()
    source, event = _make(tmp_path, original)
    assert event.meta["context_usage"] == original.meta["context_usage"]
    data = source.path.read_bytes()
    if damage == "modified":
        old = source.path.stat()
        source.path.write_bytes(data.replace(b"token", b"other", 1))
        os.utime(source.path, ns=(old.st_atime_ns, old.st_mtime_ns))
    elif damage == "truncated":
        source.path.write_bytes(data[:-1])
    elif damage == "replaced":
        other = source.path.with_suffix(".other")
        other.write_bytes(data)
        os.replace(other, source.path)
    else:
        source.path.unlink()
    with pytest.raises(HistoryRecoveryError):
        event.meta.get("context_usage")


def test_new_rows_do_not_invalidate_readable_old_ranges(tmp_path: Path) -> None:
    original = _large_event()
    source, event = _make(tmp_path, original, ending=b"")
    with source.path.open("ab") as stream:
        stream.write(b"\n")
        stream.write(replace(original, uuid="later").to_jsonl().encode())
    assert event == original


def test_later_truncation_of_the_pinned_prefix_invalidates_even_earlier_rows(
    tmp_path: Path,
) -> None:
    source, event = _make(tmp_path, _large_event())
    data = source.path.read_bytes()
    source.path.write_bytes(data + b'{"later":true}\n')
    pinned = ColdHistory(source.path, JsonlSessionStore._version(source.path.stat()))
    reopened = pinned.decode_event(encode_event(event))
    source.path.write_bytes(data)
    with pytest.raises(HistoryRecoveryError, match="替换"):
        reopened.payload.get("content")


@pytest.mark.skipif(os.name != "nt", reason="Windows append locks")
def test_windows_read_retries_on_one_descriptor_and_closes_it(tmp_path: Path) -> None:
    source, event = _make(tmp_path, _large_event())
    with source.path.open("rb") as file:
        locked = MagicMock(wraps=file)
        locked.__enter__.return_value = locked
        locked.__exit__.side_effect = file.__exit__
        locked.readline.side_effect = (PermissionError(errno.EACCES, "locked"), file.readlines()[1])
        with patch.object(Path, "open", return_value=locked) as opened:
            assert event.payload["content"] == _large_event().payload["content"]
            assert opened.call_count == 1 and locked.seek.call_count == 2
            assert file.closed


@pytest.mark.parametrize(
    ("kind", "key", "value"),
    [
        ("provider_reasoning_state", "data", "state" * 500),
        ("provider_reasoning_state", "data", [{"nested": ["trace" * 400]}]),
        ("system_trigger", "system_prompt_addendum", "prompt" * 200),
        ("assistant_message", "content_parts", [{"type": "text", "text": "copy" * 300}]),
        ("tool_call_request", "args", {"path": "目录" * 400}),
        ("tool_call_request", "arguments_json", json.dumps({"long": "data" * 1000})),
    ],
)
def test_unselected_fields_remain_available_without_reading_bodies(
    tmp_path: Path, kind: EventType, key: str, value: object
) -> None:
    original = Event(kind, "id", datetime.now(UTC), {"name": "ordinary", key: value})
    source, event = _make(tmp_path, original)
    with patch.object(Path, "open", side_effect=AssertionError("unexpected journal read")):
        committed = Session._committed_event(event)
        assert is_projected(committed)
        restored = source.decode_event(json.loads(json.dumps(encode_event(committed))))
        assert restored.payload["name"] == "ordinary"
        assert list(restored.payload) == list(original.payload)
    assert restored.payload.get(key) == value
    assert restored.to_jsonl() == original.to_jsonl()


def test_tool_evidence_and_identity_are_available_without_rehydrating_extra(
    tmp_path: Path,
) -> None:
    event = Event(
        "tool_call_result",
        "tool",
        datetime.now(UTC),
        {"tool_call_id": "call", "content": "message" * 60_000},
        {
            "run_id": "run",
            "extra": {"public_evidence": [{"fact": True}], "details": ["private" * 1200]},
        },
    )
    source, row = _make(tmp_path, event)
    encoded = json.dumps(encode_event(row))
    assert "private" * 8 not in encoded
    with patch.object(Path, "open", side_effect=AssertionError("unexpected journal read")):
        reopened = source.decode_event(json.loads(encoded))
        assert reopened.meta["extra"]["public_evidence"] == [{"fact": True}]
        assert reopened.payload["tool_call_id"] == "call"
    assert reopened == event
    assert reopened.meta["extra"] == event.meta["extra"]


@pytest.mark.parametrize("kind", ["user_message", "user_input_received"])
def test_user_text_needed_for_each_turn_does_not_reopen_the_journal(
    tmp_path: Path, kind: EventType
) -> None:
    text = "https://example.org/doc " + "x" * 8_192
    source, event = _make(tmp_path, Event(kind, "user", datetime.now(UTC), {"content": text}))
    with patch.object(Path, "open", side_effect=AssertionError("unexpected journal read")):
        reopened = source.decode_event(json.loads(json.dumps(encode_event(event))))
        assert not is_projected(reopened)
        assert reopened.payload.get("content") == text


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("offset", -1),
        ("offset", True),
        ("size", 1_000_000_000),
        ("digest", "bad"),
        ("digest", "z" * 64),
        ("meta", ["run_id"]),
        ("payload", ["partial"]),
    ],
)
def test_bad_cached_locations_rejected(tmp_path: Path, key: str, value: Any) -> None:
    source, event = _make(tmp_path, _large_event())
    encoded = encode_event(event)
    encoded["cold"][key] = value
    with pytest.raises(ValueError):
        source.decode_event(encoded)


def test_malformed_usage_index_is_rejected_before_looking_up_the_last_anchor(
    tmp_path: Path,
) -> None:
    source, event = _make(tmp_path, _large_event())
    encoded = encode_event(event)
    for broken in (None, [["anchor"]], [["unknown", "id"]], [["tokens", []]]):
        encoded["meta"]["context_usage"] = broken
        with pytest.raises(ValueError):
            source.decode_event(encoded)


def test_execution_load_and_warm_checkpoint_defer_old_usage_but_not_model_input(
    tmp_path: Path,
) -> None:
    store = JsonlSessionStore(tmp_path)
    session = Session.new(title="长历史", persona="default", model="model")
    sid = session.session_id
    store.create(session)
    records = [
        replace(_large_event(), uuid=f"answer-{index}", payload={"content": str(index)})
        for index in range(16)
    ]
    store.append_events(sid, records)
    for event in records:
        session.append(event)
    history = SessionModelHistory.from_session(session)
    SessionRolloutRecorder(store=store, session=session).commit(
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(),
        boundary="assistant_completed",
        turn_terminal=True,
    )
    for warm in (False, True):
        reopened = JsonlSessionStore(tmp_path)
        loaded = reopened.load_execution(sid)
        if warm:
            observed = reopened.execution_cache_observation(sid)
            assert observed.status == "hit" and observed.snapshot_bytes == 0
        assert not (tmp_path / ".execution").exists()
        assert loaded.restored_rollout is not None
        assert loaded.restored_rollout.disposition == "exact"
        assert loaded.restored_rollout.history.items == history.items
        assert all(is_projected(event) for event in loaded.events[1:])
        with patch.object(Path, "open", side_effect=AssertionError("unexpected journal read")):
            loaded.use_committed_history()
            latest = loaded.latest_usage_events(reset_through=None)
            assert [event.uuid for event in latest] == [records[-1].uuid]
            assert usage_positions(loaded.events[1].meta) is usage_positions(loaded.events[-1].meta)
            assert retained_bytes(loaded.events) < retained_bytes(records) // 4
        assert latest[0].meta["context_usage"] == records[-1].meta["context_usage"]
        assert loaded.events[1:] == records
    assert not any(is_projected(event) for event in store.load(sid).events)


def _writable(tmp_path: Path) -> tuple[JsonlSessionStore, Session]:
    store = JsonlSessionStore(tmp_path)
    session = Session.new(title="写入", persona="default", model="model")
    store.create(session)
    store.bind_execution_projection(session)
    session.use_committed_history()
    return store, session


@pytest.mark.parametrize("newline", [True, False])
def test_new_durable_rows_have_independent_ranges_and_do_not_retain_original(
    tmp_path: Path, newline: bool
) -> None:
    store, session = _writable(tmp_path)
    sid = session.session_id
    path = store._path(sid)
    if not newline:
        path.write_bytes(path.read_bytes().rstrip(b"\n"))
    event = _large_event()
    expected = copy.deepcopy(event)
    second = replace(_large_event(), uuid="second", payload={"content": "short"})
    store.append_events(sid, [event, second])
    event.payload["content"] = "changed after the durable write"
    event.meta["run_id"] = "also changed"
    event.meta["context_usage"].clear()
    with patch.object(Path, "open", side_effect=AssertionError("unexpected journal read")):
        session.append(event)
        session.append(second)
        assert all(is_projected(row) for row in session.events[1:])
        assert session.events[1].meta["run_id"] == "run"
        assert retained_bytes(session.events) < retained_bytes([expected, second]) // 4
    assert session.events[1:] == [expected, second]
    assert store.load(sid).events[1:] == [expected, second]
    append_to_session(store, session, replace(_large_event(), uuid="next"))
    assert is_projected(session.events[-1])
    assert session.events[1:] == store.load(sid).events[1:]


def test_unmatched_or_other_thread_appends_never_consume_a_different_location(
    tmp_path: Path,
) -> None:
    store, session = _writable(tmp_path)
    event = _large_event()
    store.append_event(session.session_id, event)
    other = replace(event, payload={"content": "not committed"})
    session.append(other)
    assert not is_projected(session.events[-1]) and session.events[-1] == other
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(session.append, event).result()
        assert not is_projected(session.events[-1])
        next_event = replace(_large_event(), uuid="in worker")
        pool.submit(append_to_session, store, session, next_event).result()
        assert is_projected(session.events[-1]) and session.events[-1] == next_event


def test_failed_append_projection_keeps_exactly_one_full_durable_event(tmp_path: Path) -> None:
    store, session = _writable(tmp_path)
    event = _large_event()
    with patch.object(AppendProjection, "record", side_effect=ValueError("projection failed")):
        append_to_session(store, session, event)
    assert not is_projected(session.events[-1])
    assert store.load(session.session_id).events[1:] == [event]
    assert session.events[1:] == [event]
