"""Resume a rewritten or reconfigured conversation before any later successful turn."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from agent.context.errors import ContextCompactionUnavailableError
from agent.sessions import restore_rollout
from agent.sessions.steering import received_input_event
from agent.system_prompt import DESKTOP_CHAT_SURFACE

from agent import BUILTIN_DEFAULT_PERSONA_ID, JsonlSessionStore, PersonaCatalog

from .test_context_recovery_consistency import _UnavailableContext
from .test_session_rollout import _create, _manager, _RecordingLLM


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # SessionManager and the prompt factory must see the same local persona catalog.
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))


def _answered(root: Path, model: _RecordingLLM) -> str:
    owner = _manager(root, model)
    try:
        sid = _create(owner)
        conversation = owner.start_conversation(owner.open_for_execution(sid))
        for text in ("retained", "superseded"):
            list(conversation.stream(text, run_id=text, surface=DESKTOP_CHAT_SURFACE))
        return sid
    finally:
        owner.close()


@pytest.mark.parametrize("boundary_changed", [False, True])
def test_model_change_can_hand_off_verified_history_without_holding_writer(
    tmp_path: Path, boundary_changed: bool
) -> None:
    model = _RecordingLLM()
    sid = _answered(tmp_path, model)
    store = JsonlSessionStore(tmp_path / "sessions")
    owner = _manager(tmp_path, model, store=store)
    other = JsonlSessionStore(store.base_dir)
    receipt = received_input_event(
        "queued", "r", {"content": "next"}, request_fingerprint="input", source={}
    )
    try:
        with patch.object(store, "load_execution", wraps=store.load_execution) as loads:
            target = owner.update_model_config(
                sid, model="deepseek/deepseek-v4-pro", reasoning_preset="high"
            )
            assert loads.call_count == 1
            # A settings change alone must not monopolize a dormant session.
            other.acquire_writer_lease(sid).release()
            with patch.object(
                store, "revalidate_execution_snapshot", return_value=not boundary_changed
            ) as check:
                owner.append_received_input(sid, receipt)
                assert check.call_count == 1
            other.acquire_writer_lease(sid).release()
            session = owner.open_for_execution(sid)
            assert loads.call_count == (2 if boundary_changed else 1)
            assert session.current_model_config == target
            assert [event.uuid for event in session.events].count("queued") == 1
            owner.start_conversation(session)
    finally:
        owner.close()


def test_another_writer_supersedes_the_unleased_settings_read(tmp_path: Path) -> None:
    model = _RecordingLLM()
    sid = _answered(tmp_path, model)
    store = JsonlSessionStore(tmp_path / "sessions")
    owner = _manager(tmp_path, model, store=store)
    alternative = _manager(tmp_path, model)
    try:
        owner.update_model_config(sid, model="deepseek/deepseek-v4-pro", reasoning_preset="high")
        assert owner.preparation_status(sid) == "ready"
        replacement = alternative.update_model_config(
            sid, model="deepseek/deepseek-chat", reasoning_preset="off"
        )
        assert owner.preparation_status(sid) == "idle"
        assert owner.open_for_execution(sid).current_model_config == replacement
        assert len(model.received) == 2
    finally:
        alternative.close()
        owner.close()


@pytest.mark.parametrize("failed", [False, True])
def test_reopen_twice_after_published_edit_without_another_success(
    tmp_path: Path, failed: bool
) -> None:
    model = _RecordingLLM(["first answer", "old answer", "replacement answer"])
    sid = _answered(tmp_path, model)
    owner = _manager(tmp_path, model)
    try:
        conv = owner.start_conversation(owner.open_for_execution(sid), post_turn_external=True)
        edit = conv.edit_resend_latest(
            "replacement",
            expected_user_content="superseded",
            run_id="edit",
            surface=DESKTOP_CHAT_SURFACE,
        )
        if failed:
            # The new input is durable, but the model never accepts the replacement request.
            with (
                patch.object(conv, "_context_manager", _UnavailableContext()),
                pytest.raises(ContextCompactionUnavailableError),
            ):
                list(edit)
        else:
            list(edit)
        assert conv.append_run_terminal_event(
            run_id="edit",
            status="failed" if failed else "completed",
            reason_code="context_unavailable" if failed else "completed",
            owner_runtime_instance_id="test",
        )
    finally:
        owner.close()

    directory = tmp_path / "sessions"
    expected = restore_rollout(JsonlSessionStore(directory).load(sid))
    assert expected.disposition == ("interrupted" if failed else "exact")
    for attempt in range(2):
        store = JsonlSessionStore(directory)
        owner = _manager(tmp_path, model, store=store)
        try:
            # An active edit may verify the prior prefix. Neither reopen is an edit.
            with patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans:
                session = owner.open_for_execution(sid)
                restored = session.restored_rollout
                assert restored is not None
                assert restored.disposition == expected.disposition
                assert restored.commit == expected.commit
                assert restored.history.items == expected.history.items
                conv = owner.start_conversation(session)
                if attempt:
                    list(conv.stream("continue", run_id="next", surface=DESKTOP_CHAT_SURFACE))
                scans.assert_not_called()
        finally:
            owner.close()
    assert len(model.received) == (3 if failed else 4)
    contents = [m.get("content") for m in model.received[-1]]
    for text in ("retained", "first answer", "replacement", "continue"):
        assert contents.count(text) == 1
    assert "superseded" not in contents and "old answer" not in contents
    assert contents.count("replacement answer") == int(not failed)
    assert not (directory / ".execution").exists()


@pytest.mark.parametrize("restore_original", [False, True])
def test_cold_configuration_changes_before_send(tmp_path: Path, restore_original: bool) -> None:
    model = _RecordingLLM()
    sid = _answered(tmp_path, model)
    alternate = PersonaCatalog().create("alternate", "Only this persona has the blue umbrella.")
    settings = [
        (alternate.id, "deepseek/deepseek-v4-pro", "high"),
        (alternate.id, "deepseek/deepseek-v4-pro", "low"),
    ]
    if restore_original:
        settings.append((BUILTIN_DEFAULT_PERSONA_ID, "deepseek/deepseek-chat", "off"))

    for persona, route, effort in settings:
        store = JsonlSessionStore(tmp_path / "sessions")
        owner = _manager(tmp_path, model, store=store)
        try:
            with patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans:
                # Apply the settings to an unloaded session, then bind it to change persona.
                target = owner.update_model_config(sid, model=route, reasoning_preset=effort)
                session = owner.open_for_execution(sid)
                assert session.current_model_config == target
                conv = owner.start_conversation(session)
                conv.switch_persona(persona)
                scans.assert_not_called()
        finally:
            owner.close()

    assert len(model.received) == 2
    store = JsonlSessionStore(tmp_path / "sessions")
    owner = _manager(tmp_path, model, store=store)
    try:
        with patch.object(store, "_iter_journal", wraps=store._iter_journal) as scans:
            session = owner.open_for_execution(sid)
            assert session.current_persona_id == persona
            assert session.current_model_config == target
            conv = owner.start_conversation(session)
            list(conv.stream("follow-up", run_id="next", surface=DESKTOP_CHAT_SURFACE))
            scans.assert_not_called()
    finally:
        owner.close()
    assert len(model.received) == 3
    system = model.received[-1][0]["content"]
    assert ("blue umbrella" in system) == (not restore_original)
    assert [m.get("content") for m in model.received[-1]].count("superseded") == 1
