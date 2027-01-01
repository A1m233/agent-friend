"""The journal, a running session and a new checkpoint reader must agree on each request."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest
from agent.approvals.models import SessionApprovalModeState
from agent.sessions import restore_rollout
from agent.sessions.steering import applied_input_event, received_input_event
from agent.system_prompt import DESKTOP_CHAT_SURFACE

from agent import JsonlSessionStore, SessionManager, ToolRegistry

from .test_dynamic_context_cache_continuity import _MutableTimeProvider
from .test_recovery_after_eviction import _Capture
from .test_session_rollout import _CountingEcho, _create, _manager, _RecordingLLM
from .test_session_write_compatibility import _seed


def _journal(root: Path, version: int) -> Path:
    if version < 3:
        return _seed(root, version)
    owner = _manager(root, _RecordingLLM())
    try:
        sid = _create(owner)
        conv = owner.start_conversation(owner.open_for_execution(sid))
        list(conv.stream("prior text", surface=DESKTOP_CHAT_SURFACE))
        return root / "sessions" / f"{sid}.jsonl"
    finally:
        owner.close()


def _continue(root: Path, seed: Path, mode: Literal["resident", "full", "checkpoint"]) -> _Capture:
    # Start from identical bytes, even for native v3. Never inherit the seeder's indexes.
    path = root / "sessions" / seed.name
    path.parent.mkdir(parents=True)
    path.write_bytes(seed.read_bytes())
    sid = path.stem
    tool, model = _CountingEcho(), _Capture()
    clock = _MutableTimeProvider(datetime(2027, 1, 2, 8, tzinfo=UTC))
    approval = SessionApprovalModeState("session_auto", 1)

    def open_owner() -> tuple[JsonlSessionStore, SessionManager]:
        store = JsonlSessionStore(path.parent)
        manager = _manager(
            root, model, registry=ToolRegistry([tool]), store=store, time_provider=clock
        )
        manager.approval_mode_provider = lambda _: approval
        return store, manager

    store, manager = open_owner()
    delayed = "original receipt crosses a model commit"
    receipt = received_input_event(
        "delayed", "earlier", {"content": delayed}, request_fingerprint="later", source={}
    )
    try:
        manager.append_received_input(sid, receipt)
        for index, text in enumerate(("use tool", "after tool", "after adoption", "continue")):
            if index and mode != "resident":
                manager.close()
                store, manager = open_owner()
            if index == 1:
                approval = SessionApprovalModeState("per_request", 2)
            with patch.object(store, "_iter_journal", wraps=store._iter_journal) as reads:
                if index == 2:
                    assert manager.append_received_input(sid, receipt).uuid == receipt.uuid
                    manager.append_applied_inputs(
                        sid, applied_input_event("earlier", 0, ["delayed"])
                    )
                if mode == "full":
                    session = store.load(sid)
                    session.restored_rollout = restore_rollout(session)
                    assert reads.called
                else:
                    session = manager.open_for_execution(sid)
                conv = manager.start_conversation(session)
                list(conv.stream(text, run_id=f"r{index}", surface=DESKTOP_CHAT_SURFACE))
                if mode == "checkpoint" and index:
                    assert reads.call_count == 0, (index, text)
            assert not (path.parent / ".execution").exists()
            assert [item.get("content") for item in model.received[-1]].count(delayed) == int(
                index >= 2
            )
        assert path.read_bytes().startswith(seed.read_bytes())
        assert len(model.received) == 5
        assert tool.invocations == 1
        assert 'approval_mode="session_auto"' in str(model.received[0])
        assert 'approval_mode="per_request"' in str(model.received[-1])
        final = model.received[-1]
        assert [item["tool_call_id"] for item in final if item["role"] == "tool"] == ["call-1"]
        assert sum(e.uuid == "delayed" for e in store.load(sid).events) == 1
        return model
    finally:
        manager.close()


@pytest.mark.parametrize("version", [1, 2, 3])
def test_cold_continuation_matches_resident_and_full_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int
) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    seed = _journal(tmp_path, version)
    original = {1: "accepted prefix", 2: "model only", 3: "prior text"}[version]
    resident = _continue(tmp_path / "resident", seed, "resident")
    full = _continue(tmp_path / "full", seed, "full")
    cold = _continue(tmp_path / "checkpoint", seed, "checkpoint")
    assert [m.get("content") for m in resident.received[-1]].count(original) == 1
    assert cold.received == full.received == resident.received
    assert cold.metadata == full.metadata == resident.metadata
