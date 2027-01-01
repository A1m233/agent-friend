"""The physical journal checks gaps in order without retaining per-line state."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from weakref import WeakSet

import pytest
from agent.sessions import Event, JsonlSessionStore, Session, SessionCorruptError
from agent.sessions.execution_loading import close_iterator
from agent.sessions.store_types import SessionLoadDiagnostics, SessionReadState


def _journal(root: Path, rows: str) -> JsonlSessionStore:
    session = Session.new("journal", "default", "test", session_id="fixture")
    ts = session.created_at
    data = {
        "c": Event("rollout_commit", "c", ts, {}),
        "a": Event("assistant_message", "a", ts, {"content": "reply"}),
        "r": Event("rollout_segment", "r", ts, {"starts_after_corruption": True}),
        "s": Event("rollout_segment", "s", ts, {"starts_after_corruption": 1}),
        "m": Event("assistant_message", "m", ts, {"starts_after_corruption": True}),
    }
    lines = {k: e.to_jsonl().encode() + b"\n" for k, e in data.items()}
    lines.update({"x": b"{x\n", "y": b"\xff\r\n", " ": b"  \n", "z": b"{"})
    path = root / "fixture.jsonl"
    with path.open("wb") as stream:
        stream.write(session.events[0].to_jsonl().encode() + b"\n")
        for key in rows:
            stream.write(lines[key])
    return JsonlSessionStore(root)


@pytest.mark.parametrize(
    ("rows", "diagnostics"),
    [
        ("ca", SessionLoadDiagnostics()),
        ("cx yr", SessionLoadDiagnostics(2, 6, 5, False)),
        ("cx yr x r ", SessionLoadDiagnostics(3, 9, 8, False)),
        ("cxracx ", SessionLoadDiagnostics(2, 6, 7, True)),
        ("cxyr z", SessionLoadDiagnostics(3, 7, 7, True)),
        ("c" + "x" * 20000, SessionLoadDiagnostics(20000, 60000, 20002, True)),
    ],
)
def test_recovery_segments_fence_only_their_own_gap(
    tmp_path: Path, rows: str, diagnostics: SessionLoadDiagnostics
) -> None:
    store = _journal(tmp_path, rows)
    state = SessionReadState()
    assert list(store.iter_events("fixture", state))
    assert state.diagnostics == diagnostics
    assert store.load("fixture").load_diagnostics == diagnostics


@pytest.mark.parametrize(
    ("rows", "error"),
    [
        ("z", "任何 rollout commit"),
        ("xr c x", "任何 rollout commit"),
        ("cxs", "committed chain"),
        ("cxm", "committed chain"),
        ("cxarx", "committed chain"),
        ("cxrxaxr", "committed chain"),
    ],
)
def test_later_tail_or_recovery_cannot_hide_an_unfenced_gap(
    tmp_path: Path, rows: str, error: str
) -> None:
    store = _journal(tmp_path, rows)
    with pytest.raises(SessionCorruptError, match=error):
        store.load("fixture")


def test_abandoned_reader_does_not_publish_partial_diagnostics(tmp_path: Path) -> None:
    store = _journal(tmp_path, "cxrax")
    state = SessionReadState()
    with close_iterator(store.iter_events("fixture", state)) as source:
        assert [next(source).type for _ in range(3)] == [
            "session_meta",
            "rollout_commit",
            "rollout_segment",
        ]
    assert not state.event_count and state.diagnostics == SessionLoadDiagnostics()
    assert store.load("fixture").load_diagnostics == SessionLoadDiagnostics(2, 6, 6, True)


def test_physical_digest_tracks_only_rows_with_cold_field_support(tmp_path: Path) -> None:
    store = _journal(tmp_path, "c")
    path = tmp_path / "fixture.jsonl"
    prefix = path.read_bytes()
    ts = store.session_head("fixture").created_at
    large = {"content": "旧消息" * 512}
    rows = [
        Event("assistant_message", "big", ts, large),
        Event("rollout_segment", "segment", ts, large),
        Event("assistant_message", "small", ts, {}),
        Event("tool_call_result", "next", ts, large),
        # User text stays available for evidence checks on every turn.
        Event("user_message", "user", ts, large),
    ]
    raw = [e.to_jsonl().encode() + b"\r\n" for e in rows]
    path.write_bytes(prefix + b"".join(raw))
    state = SessionReadState()
    offset = len(prefix)
    seen = 0
    for event in store.iter_events("fixture", state):
        if state.record_offset < len(prefix):
            continue
        line = raw[seen]
        assert event == rows[seen]
        assert state.record_offset == offset and state.record_size == len(line)
        assert state.record_sha256 == (sha256(line).hexdigest() if seen in (0, 3) else None)
        offset += len(line)
        seen += 1
    assert seen == len(rows)


def test_cancelled_reader_does_not_finish_validation_or_publish(tmp_path: Path) -> None:
    store = _journal(tmp_path, "cxax")
    state = SessionReadState()
    cancelled = False

    def cancel() -> None:
        if cancelled:
            raise InterruptedError("reader cancelled")

    source = store.iter_events("fixture", state, cancel_check=cancel)
    assert [next(source).type for _ in range(3)][-1] == "assistant_message"
    cancelled = True
    with pytest.raises(InterruptedError, match="reader cancelled"):
        next(source)
    assert not state.event_count and state.diagnostics == SessionLoadDiagnostics()
    with pytest.raises(SessionCorruptError, match="committed chain"):
        store.load("fixture")


def test_stream_does_not_pin_parsed_record_identities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Identity(str):
        pass

    store = _journal(tmp_path, "a" * 2048)
    from_jsonl = Event.from_jsonl
    live: WeakSet[Identity] = WeakSet()
    state = SessionReadState()

    def decode(line: str) -> Event:
        event = from_jsonl(line)
        if event.type == "session_meta":
            return event
        identity = Identity(str(state.record_offset))
        live.add(identity)
        return replace(event, uuid=identity)

    monkeypatch.setattr(Event, "from_jsonl", decode)
    for event in store.iter_events("fixture", state):
        if event.type == "assistant_message":
            assert event.uuid in live
            assert len(live) <= 2
    assert state.event_count == 2049
