import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from agent_bridge.protocols.im.state import IMBindingKey, IMStateReadError, IMStateStore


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
