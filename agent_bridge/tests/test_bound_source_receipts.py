"""A source lookup is scoped to the original creation, even across lost acknowledgements."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, BinaryIO, cast
from unittest.mock import DEFAULT, Mock

import pytest
from agent.runtime import RunOutcome
from agent.runtime.steering import InputNotConfirmed, RunInputBuffer
from agent.session_requests.errors import InputTargetChanged
from agent.session_requests.user_input import InputReceipt, UserInput
from agent.sessions.errors import (
    SessionIndexBusyError,
    SessionPersistError,
    SessionPublicationBusyError,
)
from agent.sessions.events import Event
from agent.sessions.query import CancelCheck
from agent.sessions.steering import received_input_event, restore_user_input
from agent.steering.conversation import ConversationInputs
from agent.system_prompt.surfaces import IM_QQ_SURFACE
from agent_bridge.session_bridge import PersistentBootstrap
from agent_bridge.session_requests import SessionRequestService
from agent_bridge.session_requests import human as human_requests
from test_human_input import make_runtime
from test_startup_input_contention import RecordingModel, seed_committed_conversation

from agent import JsonlSessionStore
from llm_providers import LanguageModel

BOOT = PersistentBootstrap("room", "hello", "default", "deepseek/deepseek-chat")
SOURCE = {"kind": "im", "platform": "qq", "platform_message_keys": ["photo", "caption"]}


def receive(service: SessionRequestService, created: datetime) -> InputReceipt:
    return service.receive_human(
        boot=BOOT,
        run_id="origin",
        user_event_id="input",
        source=SOURCE,
        surface=IM_QQ_SURFACE,
        expected_session_created_at=created,
    )


def test_only_platform_lookup_retries_a_local_publication_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = RecordingModel()
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    store = cast(JsonlSessionStore, runtime.persistent_store)
    service = SessionRequestService(runtime)
    try:
        manager.create("default", runtime.default_model, session_id="room")
        event = received_input_event(
            "input", "origin", {"content": "hello"}, request_fingerprint="test", source=SOURCE
        )
        store.append_event("room", event)
        busy = SessionPublicationBusyError("publishing")
        read = Mock(wraps=store._history_version, side_effect=[busy, DEFAULT])
        monkeypatch.setattr(store, "_history_version", read)
        receipt = service.lookup_human_source("room", "photo")
        assert receipt is not None and receipt.run_id == "origin"
        assert read.call_count == 2

        read.reset_mock()
        read.side_effect = busy
        with pytest.raises(InputNotConfirmed):
            service.lookup_human_source("room", "caption")
        assert read.call_count == 2
        read.reset_mock()
        with pytest.raises(InputNotConfirmed):
            service.lookup_human_input("room", "input")
        assert read.call_count == 1
        read.reset_mock()
        read.side_effect = SessionIndexBusyError("external lock")
        with pytest.raises(InputNotConfirmed):
            service.lookup_human_source("room", "photo")
        assert read.call_count == 1

        read.side_effect = None
        sync = Mock(side_effect=SessionPersistError("uncertain fsync"))
        monkeypatch.setattr(store, "confirm_journal_version", sync)
        with pytest.raises(InputNotConfirmed):
            service.lookup_human_source("room", "photo")
        assert sync.call_count == 1
        assert not model.calls
    finally:
        manager.close()


def test_bound_source_receipt_confirms_after_lost_ack_and_rejects_recreation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    created = manager.create("default", runtime.default_model, session_id="room").created_at
    service = SessionRequestService(runtime)
    finished = threading.Event()
    service.add_terminal_listener(lambda *_: finished.set())
    append = manager.append_received_input

    def lost_ack(sid: str, event: Event, **kwargs: Any) -> Event:
        append(sid, event, **kwargs)
        raise OSError("receipt lost after append")

    monkeypatch.setattr(manager, "append_received_input", lost_ack)
    engine.start()
    try:
        receipt = receive(service, created)
        assert finished.wait(5)
        assert receipt.session_created_at == created.isoformat()
        event = manager.reader.event("room", "input")
        assert event is not None
        original = restore_user_input(event)
        assert original.expected_session_created_at == created and original.source == SOURCE
        assert (
            original.fingerprint
            == UserInput("input", "hello", source=SOURCE, surface=IM_QQ_SURFACE).fingerprint
        )
        for key in ("photo", "caption"):
            assert (
                service.lookup_human_source(
                    "room", key, expected_session_created_at=created, message_id="input"
                )
                == receipt
            )
        with pytest.raises(ValueError, match="user_input_id_conflict"):
            service.lookup_human_source("room", "wrong-source", message_id="input")
        with pytest.raises(ValueError, match="user_input_id_conflict"):
            service.lookup_human_source("room", "caption", message_id="wrong-message")
        assert receive(service, created) == receipt
        assert not model.calls
        manager.delete("room")
        with pytest.raises(InputTargetChanged):
            service.lookup_human_source("room", "photo", expected_session_created_at=created)
        replacement = manager.create("default", runtime.default_model, session_id="room")
        assert replacement.created_at != created
        with pytest.raises(InputTargetChanged):
            service.lookup_human_source("room", "photo", expected_session_created_at=created)
        with pytest.raises(InputTargetChanged):
            receive(service, created)
        with pytest.raises(InputTargetChanged):
            service.submit(
                boot=BOOT, run_id="job", user_event_id="scheduled", expected_created_at=created
            )
        assert service.store.get("job") is None
        assert manager.reader.latest("room", "user_input_received") is None
        assert not model.calls
    finally:
        engine.stop()
        manager.close()


def test_bound_source_waits_for_any_component_even_after_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    created = manager.create("default", runtime.default_model, session_id="room").created_at
    service = SessionRequestService(runtime)
    writing, release, finished = threading.Event(), threading.Event(), threading.Event()
    service.add_terminal_listener(lambda *_: finished.set())
    append = manager.append_received_input

    def pause(sid: str, event: Event, **kwargs: Any) -> Event:
        writing.set()
        assert release.wait(8)
        return append(sid, event, **kwargs)

    monkeypatch.setattr(manager, "append_received_input", pause)
    monkeypatch.setattr(human_requests, "_RECEIPT_WAIT_SECONDS", 0)
    engine.start()
    try:
        with ThreadPoolExecutor(1) as pool:
            submission = pool.submit(receive, service, created)
            try:
                assert writing.wait(5)
                service.cancel("room", "origin")
                with pytest.raises(InputNotConfirmed):
                    submission.result(timeout=3)
                for key in ("photo", "caption"):
                    with pytest.raises(InputNotConfirmed):
                        service.lookup_human_source(
                            "room", key, expected_session_created_at=created
                        )
                with pytest.raises(InputNotConfirmed):
                    service.receive_human(
                        boot=BOOT,
                        run_id="retry",
                        user_event_id="photo-alone",
                        source={"platform_message_keys": ["photo"]},
                        expected_session_created_at=created,
                    )
                assert service.lookup_human_source("room", "unrelated") is None
            finally:
                release.set()
        assert finished.wait(5)
        recovered = service.lookup_human_source(
            "room", "photo", expected_session_created_at=created
        )
        assert recovered is not None and recovered.run_id == "origin"
        assert recovered == service.lookup_human_source("room", "caption")
        assert manager.reader.latest("room", "input_applied") is None
    finally:
        release.set()
        engine.stop()
        manager.close()


def test_bound_input_creation_is_rechecked_by_the_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, None))
    created = manager.create("default", runtime.default_model, session_id="room").created_at
    service = SessionRequestService(runtime)
    append = manager.append_received_input

    def replace_before_write(sid: str, event: Event, **kwargs: Any) -> Event:
        manager.delete(sid)
        manager.create("default", runtime.default_model, session_id=sid)
        return append(sid, event, **kwargs)

    monkeypatch.setattr(manager, "append_received_input", replace_before_write)
    engine.start()
    try:
        with pytest.raises(InputTargetChanged):
            receive(service, created)
        assert manager.reader.identity("room").created_at != created
        assert manager.reader.latest("room", "user_input_received") is None
    finally:
        engine.stop()
        manager.close()


def test_stale_bound_steer_cannot_interrupt_current_owner(tmp_path: Path) -> None:
    runtime, manager, _ = make_runtime(tmp_path, lambda _: cast(LanguageModel, RecordingModel()))
    session = manager.create("default", runtime.default_model, session_id="room")
    try:
        conversation = manager.start_conversation(session)
        buffer = RunInputBuffer("room", "owner")
        inputs = ConversationInputs(conversation.execution().inputs, buffer, None)
        first = buffer.offer(UserInput("first", "ordinary desktop input"))
        assert first is not None
        inputs.pump()
        assert first.wait().run_id == "owner"
        stale = buffer.offer(
            UserInput(
                "stale",
                "not for this session",
                expected_session_created_at=session.created_at - timedelta(seconds=1),
            )
        )
        accepted = buffer.offer(
            UserInput(
                "current", "hello", source=SOURCE, expected_session_created_at=session.created_at
            )
        )
        assert stale and accepted
        inputs.pump()
        with pytest.raises(InputTargetChanged):
            stale.wait()
        assert accepted.wait().session_created_at == session.created_at.isoformat()
        assert [message.message_id for message in buffer.pending_inputs()] == ["first", "current"]
        assert manager.reader.event("room", "stale") is None
    finally:
        manager.close()


def test_scheduled_admission_cannot_start_on_a_later_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    created = manager.create("default", runtime.default_model, session_id="room").created_at
    service = SessionRequestService(runtime)
    admit = service.store.admit

    def replace_after_admission(*args: Any, **kwargs: Any) -> bool:
        result = admit(*args, **kwargs)
        manager.delete("room")
        manager.create("default", runtime.default_model, session_id="room")
        return result

    monkeypatch.setattr(service.store, "admit", replace_after_admission)
    engine.start()
    try:
        handle = service.submit(
            boot=BOOT, run_id="job", user_event_id="scheduled", expected_created_at=created
        )
        terminal = handle.wait(timeout=5)
        assert terminal is not None and terminal.outcome is RunOutcome.FAILED
        assert isinstance(terminal.error, InputTargetChanged)
        assert not model.calls
        assert manager.reader.latest("room", "user_message") is None
        assert manager.reader.latest("room", "run_terminal") is None
    finally:
        engine.stop()
        manager.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows byte-range lock enforcement")
@pytest.mark.parametrize("full_proof", [False, True])
def test_confirming_im_receipt_does_not_abort_the_original_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full_proof: bool
) -> None:
    """Recheck the real receipt while the writer verifies its cold execution snapshot."""
    session = seed_committed_conversation(tmp_path, 2)
    model = RecordingModel()
    runtime, manager, engine = make_runtime(tmp_path, lambda _: cast(LanguageModel, model))
    store = cast(JsonlSessionStore, runtime.persistent_store)
    store.discard_business_index("room")
    service = SessionRequestService(runtime)
    reading, locked, denied, finished = (threading.Event() for _ in range(4))
    requesting = threading.Event()
    service.add_terminal_listener(lambda *_: finished.set())
    local = threading.local()
    verify = store.revalidate_execution_snapshot
    read = store._read_snapshot_bytes
    shared = store._read_lock
    lock = store._append_lock

    def verifying(*args: Any, **kwargs: Any) -> bool:
        if full_proof:
            # Exercise the byte-proof path with a real digest of the same
            # receipt-bearing journal before introducing contention.
            args[0].execution_snapshot_digest = sha256(
                (store.base_dir / "room.jsonl").read_bytes()
            ).hexdigest()
        local.verifying = True
        try:
            return verify(*args, **kwargs)
        finally:
            local.verifying = False

    @contextmanager
    def guard(path: Path, cancel: CancelCheck) -> Iterator[BinaryIO]:
        with shared(path, cancel) as handle:
            if not full_proof and getattr(local, "verifying", False):
                # Bounded revision reads hold the shared lock throughout.
                # Let the receipt confirmation compete for the exclusive lock.
                reading.set()
                assert requesting.wait(5)
                assert not locked.is_set()
            yield handle

    def overlap(binary: BinaryIO, size: int, cancel: CancelCheck) -> Iterator[bytes]:
        if not getattr(local, "verifying", False) or reading.is_set():
            yield from read(binary, size, cancel)
            return

        def observe(length: int) -> bytes:
            try:
                return binary.read(length)
            except PermissionError:
                denied.set()
                raise

        reading.set()
        assert locked.wait(5)
        proxy = Mock(wraps=binary)
        proxy.read.side_effect = observe
        yield from read(proxy, size, cancel)

    @contextmanager
    def confirm(path: Path, sid: str) -> Iterator[BinaryIO]:
        if getattr(local, "confirming", False):
            requesting.set()
        with lock(path, sid) as handle:
            if getattr(local, "confirming", False):
                locked.set()
                if full_proof:
                    assert denied.wait(5)
            yield handle

    monkeypatch.setattr(store, "revalidate_execution_snapshot", verifying)
    monkeypatch.setattr(store, "_read_lock", guard)
    monkeypatch.setattr(store, "_read_snapshot_bytes", overlap)
    monkeypatch.setattr(store, "_append_lock", confirm)
    engine.start()
    try:
        receipt = receive(service, session.created_at)
        assert reading.wait(5)
        local.confirming = True
        recovered = service.lookup_human_source(
            "room", "caption", expected_session_created_at=session.created_at, message_id="input"
        )
        assert recovered == receipt and locked.is_set()
        assert denied.is_set() is full_proof
        assert finished.wait(5)
        assert len(model.calls) == 1
        run = engine.get_run_snapshot(receipt.run_id)
        assert run and run.outcome is RunOutcome.COMPLETED
    finally:
        locked.set()
        engine.stop()
        manager.close()
