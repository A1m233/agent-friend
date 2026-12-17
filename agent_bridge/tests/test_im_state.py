import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from agent.sessions.errors import SessionHistoryChanged
from agent_bridge.protocols.im.state import IMBindingKey, IMStateReadError, IMStateStore

from agent import SessionNotFoundError


def test_transient_read_error_preserves_all_bindings(tmp_path: Path) -> None:
    path = tmp_path / "im_state.json"
    state = IMStateStore(path)
    key = IMBindingKey("qq", "owner", "c2c", "owner")
    binding = state.set_binding(key, "room")
    previous = path.read_bytes()
    changed = Mock()
    state.add_binding_listener(changed)

    # Only the first read fails. A later successful write would erase the binding.
    with (
        patch.object(Path, "read_text", side_effect=[PermissionError(), previous.decode()]),
        pytest.raises(IMStateReadError),
    ):
        state.set_capability("qq", "owner", "supported")

    assert path.read_bytes() == previous
    changed.assert_not_called()
    assert state.set_capability("qq", "owner", "supported").status == "supported"
    assert state.get_binding(key) == binding
    changed.assert_not_called()


@pytest.mark.parametrize(
    "invalid",
    [
        b"\xff",
        b"{",
        b'{"schema_version":2,"bindings":[],"capabilities":[]}',
        b'{"schema_version":1,"unrecognized":[]}',
        b'{"schema_version":1,"bindings":{},"capabilities":[]}',
        b'{"schema_version":1,"bindings":[{}],"capabilities":[]}',
        b'{"schema_version":1,"bindings":[],"capabilities":[{}]}',
    ],
)
def test_invalid_state_cannot_be_exported_or_replaced_by_a_binding(
    tmp_path: Path, invalid: bytes
) -> None:
    path = tmp_path / "im_state.json"
    path.write_bytes(invalid)
    state = IMStateStore(path)
    with pytest.raises(IMStateReadError):
        state.snapshot()
    with pytest.raises(IMStateReadError):
        state.set_binding(IMBindingKey("qq", "owner", "c2c", "owner"), "room")
    assert path.read_bytes() == invalid


def test_v1_binding_without_capability_cache_or_interaction_time(tmp_path: Path) -> None:
    path = tmp_path / "im_state.json"
    state = IMStateStore(path)
    key = IMBindingKey("qq", "owner", "c2c", "owner")
    original = state.set_binding(key, "session")
    payload = state.snapshot()
    del payload["capabilities"]
    del payload["bindings"][0]["last_interaction_at"]
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert state.get_binding(key) == original
    assert state.capability("qq", "owner").status == "unknown"
    state.set_capability("qq", "owner", "supported")
    assert state.get_binding(key) == original


def test_binding_lifetime_is_independent_of_connection_and_session_id(tmp_path: Path) -> None:
    path = tmp_path / "im_state.json"
    created = datetime.now(UTC)
    read_creation = Mock(return_value=created)
    state = IMStateStore(path, session_created_at=read_creation)
    key = IMBindingKey("qq", "owner", "c2c", "owner")
    first = state.set_binding(key, "A")
    assert first.binding_id and first.session_created_at == created
    state.record_interaction(key, datetime.now(UTC))
    state.set_capability("qq", "owner", "supported")
    state = IMStateStore(path, session_created_at=read_creation)
    assert state.matches_binding(first)
    assert state.set_binding(key, "A").binding_id == first.binding_id
    state.set_binding(key, "B")
    second = state.set_binding(key, "A")
    assert second.binding_id != first.binding_id
    assert not state.matches_binding(first)
    state.delete_provider("qq", "owner")
    third = state.set_binding(key, "A")
    assert third.binding_id != second.binding_id
    assert not state.matches_binding(second)
    read_creation.side_effect = SessionNotFoundError("deleted")
    assert not state.matches_binding(third)
    read_creation.side_effect = None
    read_creation.return_value = created + timedelta(seconds=1)
    assert not state.matches_binding(third)
    with pytest.raises(SessionNotFoundError):
        state.set_binding(key, "A", expected_created_at=created)
    assert state.get_binding(key) == third
    assert state.set_binding(key, "A").binding_id != third.binding_id


def test_legacy_binding_only_matches_session_predating_selection(tmp_path: Path) -> None:
    key = IMBindingKey("qq", "owner", "c2c", "owner")
    path = tmp_path / "im_state.json"
    before = IMStateStore(path)
    original = before.set_binding(key, "room")
    raw = before.snapshot()
    del raw["bindings"][0]["binding_id"]
    del raw["bindings"][0]["session_created_at"]
    path.write_text(json.dumps(raw), encoding="utf-8")
    saved = path.read_bytes()
    created = original.updated_at - timedelta(minutes=1)
    read_creation = Mock(return_value=created)
    state = IMStateStore(path, session_created_at=read_creation)
    legacy = state.get_binding(key)
    assert legacy and legacy.binding_id and legacy.session_created_at == created
    assert state.list_bindings() == (legacy,)
    assert state.matches_binding(legacy)
    assert path.read_bytes() == saved
    read_creation.return_value = original.updated_at + timedelta(minutes=1)
    reopened = IMStateStore(path, session_created_at=read_creation)
    stale = reopened.get_binding(key)
    assert stale and not reopened.matches_binding(stale)
    assert not reopened.matches_binding(legacy)
    read_creation.return_value = created
    assert reopened.set_binding(key, "room") == legacy
    assert reopened.snapshot()["bindings"][0]["session_created_at"] == created.isoformat()


@pytest.mark.parametrize("field", ["binding_id", "session_created_at"])
def test_bad_identity_cannot_be_repaired_by_unrelated_write(tmp_path: Path, field: str) -> None:
    path = tmp_path / "im_state.json"
    state = IMStateStore(path)
    state.set_binding(IMBindingKey("qq", "owner", "c2c", "owner"), "room")
    data = state.snapshot()
    data["bindings"][0][field] = "invalid"
    path.write_text(json.dumps(data), encoding="utf-8")
    original = path.read_bytes()
    with pytest.raises(IMStateReadError):
        state.set_capability("qq", "owner", "unsupported")
    assert path.read_bytes() == original


def test_binding_check_retries_pure_reads_but_does_not_bypass_an_acl(tmp_path: Path) -> None:
    path = tmp_path / "im_state.json"
    created = datetime.now(UTC)
    read_creation = Mock(return_value=created)
    state = IMStateStore(path, session_created_at=read_creation)
    binding = state.set_binding(IMBindingKey("qq", "owner", "c2c", "owner"), "room")
    original = path.read_bytes()
    read_creation.side_effect = [PermissionError(), SessionHistoryChanged(), created]
    assert state.matches_binding(binding)
    read_creation.reset_mock()
    read_creation.side_effect = PermissionError
    with pytest.raises(PermissionError):
        state.matches_binding(binding)
    assert read_creation.call_count == 4
    assert path.read_bytes() == original
