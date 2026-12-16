from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from agent.attachments.models import AttachmentRef
from agent.message_references import QuotedTextLocator, QuotedTextReference, QuotedTextSource
from agent.runtime.cancellation import CancelReason, RunCancelled
from agent.runtime.inbox import UserEvent
from agent.runtime.models import RunHandle, RunOutcome, RunRequest
from agent.runtime.scheduler import RunScheduler
from agent.runtime.steering import InputNotConfirmed, RunControl, RunInputBuffer, SamplingPreempted
from agent.session_requests.user_input import InputReceipt, UserInput
from agent.skills.models import SkillSelection


def _receipt(message: UserInput) -> InputReceipt:
    return InputReceipt("session", "run", message.message_id, None)


def test_receipt_fingerprint_covers_attachments_quotes_skills_and_trusted_source() -> None:
    source = {"kind": "qq", "binding": {"account": "a"}}
    reference = QuotedTextReference(
        "quote",
        "quoted words",
        "assistant",
        "available",
        QuotedTextSource("session_message", message_event_uuid="previous"),
        QuotedTextLocator("whole_message"),
    )
    attachment = AttachmentRef("asset", "reference.png", "image", "image/png", 12, "a" * 64)
    message = UserInput(
        "msg",
        "hello",
        attachments=(attachment,),
        references=(reference,),
        skills=(SkillSelection("selected"),),
        source=source,
    )
    before = message.fingerprint
    source["binding"] = {"account": "changed"}
    assert message.fingerprint == before
    assert QuotedTextReference.from_dict(message.event_payload()["references"][0]) == reference
    assert AttachmentRef.from_dict(message.event_payload()["attachments"][0]) == attachment
    assert message.event_payload()["skills"] == [{"id": "selected", "expected_version": None}]
    assert "request_source" not in message.event_payload()
    assert replace(message, references=()).fingerprint != before
    assert replace(message, source=source).fingerprint != before


def test_receipt_waits_for_persistence_and_inputs_wait_for_adoption() -> None:
    inputs = RunInputBuffer("session", "run")
    messages = [UserInput(str(i), f"message {i}") for i in range(3)]
    tickets = [inputs.offer(message) for message in messages]
    assert inputs.offer(messages[0]) is tickets[0]
    assert inputs.revision == 3
    with pytest.raises(ValueError, match="id_conflict"):
        inputs.offer(UserInput("0", "different"))

    started, release = threading.Event(), threading.Event()

    def persist(message: UserInput) -> InputReceipt:
        started.set()
        assert release.wait(2)
        return _receipt(message)

    with ThreadPoolExecutor(1) as pool:
        writer = pool.submit(inputs.receive, persist)
        try:
            assert started.wait(2)
            assert not inputs.try_seal()
            assert tickets[0] is not None
            with pytest.raises(TimeoutError):
                tickets[0].wait(0)
        finally:
            release.set()
        assert writer.result(2) == tuple(messages)
    for ticket, message in zip(tickets, messages, strict=True):
        assert ticket is not None and ticket.wait(0) == _receipt(message)
    assert not inputs.try_seal()
    with pytest.raises(SamplingPreempted):
        inputs.sampling_revision()
    with pytest.raises(ValueError, match="receipt order"):
        inputs.mark_applied(["1"])
    assert inputs.pending_inputs() == tuple(messages)
    inputs.mark_applied(["0", "1", "2"])
    assert inputs.sampling_revision() == inputs.revision
    assert inputs.try_seal()
    assert inputs.offer(UserInput("3", "successor input")) is None


def test_sampling_and_dispatch_change_without_cancelling_run_or_dispatched_action() -> None:
    inputs = RunInputBuffer("session", "run")
    handle = RunHandle(
        RunRequest(event=UserEvent("session", ""), run_id="run", input_buffer=inputs)
    )
    revision = inputs.revision
    waiting, approved = threading.Event(), threading.Event()
    executed: list[str] = []

    def pending_approval() -> None:
        waiting.set()
        assert approved.wait(2)
        executed.append("approved original call")

    with ThreadPoolExecutor(1) as pool:
        future = inputs.dispatch_if_current(revision, lambda: pool.submit(pending_approval))
        try:
            assert waiting.wait(2)
            ticket = inputs.offer(UserInput("followup", "change direction"))
            assert inputs.wait_for_change(revision, 0)
            with pytest.raises(SamplingPreempted):
                inputs.check_sampling(revision)
            with pytest.raises(SamplingPreempted):
                inputs.dispatch_if_current(revision, lambda: executed.append("stale second call"))
            assert not handle.token.is_cancelled
            inputs.receive(_receipt)
            assert ticket is not None and ticket.wait(0).message_id == "followup"
        finally:
            approved.set()
        future.result(2)
    assert executed == ["approved original call"]


def test_failed_persistence_and_explicit_stop_release_waiters() -> None:
    inputs = RunInputBuffer("session", "run")
    message = UserInput("msg", "hello")
    first = inputs.offer(message)

    def fail(_: UserInput) -> InputReceipt:
        raise OSError("journal unavailable")

    with pytest.raises(OSError, match="journal unavailable"):
        inputs.receive(fail)
    assert first is not None
    with pytest.raises(OSError, match="journal unavailable"):
        first.wait(0)
    retry = inputs.offer(message)
    assert retry is not None and retry is not first
    handle = RunHandle(
        RunRequest(event=UserEvent("session", "hello"), run_id="run", input_buffer=inputs)
    )
    assert handle.cancel()
    with pytest.raises(InputNotConfirmed, match="explicit_request"):
        retry.wait(0)
    assert inputs.offer(UserInput("later", "")) is None


def test_stop_preserves_only_the_owners_checkpoint_and_releases_unwritten_tickets() -> None:
    inputs = RunInputBuffer("session", "run")
    for key in ("first", "later"):
        inputs.offer(UserInput(key, key))
    inputs.receive(_receipt)
    queued = UserInput("queued", "not written")
    pending = inputs.offer(queued)
    assert pending is not None
    released = threading.Event()
    pending.release_after_publication(released.set)
    with inputs.applying(first_only=True) as batch:
        assert [m.message_id for m in batch] == ["first"]
        release = inputs.stop_admission("explicit_request")
        with pytest.raises(InputNotConfirmed):
            pending.wait(0)
        assert not released.is_set()
        assert inputs.offer(queued) is None
        assert not inputs.try_seal()
        inputs.close("redundant_stop")
        release()
        assert released.is_set()
        with pytest.raises(ValueError, match="receipt order"):
            inputs.mark_applied(["first", "later"])
        inputs.mark_applied(["first"])
    assert not inputs.pending_inputs()
    assert inputs.try_seal()


def test_cancellation_during_receipt_stops_before_next_dispatch() -> None:
    control = RunControl()
    control.bind_receipt_owner()
    calls: list[str] = []

    def interrupt() -> None:
        calls.append("first")
        control.cancel(CancelReason.EXPLICIT_REQUEST)

    assert control.offer_receipt("one", interrupt)
    assert control.offer_receipt("two", lambda: calls.append("second"))
    with pytest.raises(RunCancelled):
        control.raise_if_cancelled()
    assert calls == ["first"]


def test_only_steerable_run_accepts_and_sealed_owner_cannot_consume_successor_input() -> None:
    opened, release, sealed, finish = (threading.Event() for _ in range(4))
    inputs = RunInputBuffer("session", "run")
    next_inputs = RunInputBuffer("session", "next")

    def execute(request: RunRequest, _handle: RunHandle) -> None:
        if request.run_id == "run":
            opened.set()
            assert release.wait(2)
            messages = inputs.receive(_receipt)
            inputs.mark_applied([m.message_id for m in messages])
            assert inputs.try_seal()
            sealed.set()
            assert finish.wait(2)
        if request.run_id == "next":
            received = next_inputs.receive(
                lambda m: InputReceipt("session", "next", m.message_id, None)
            )
            next_inputs.mark_applied([m.message_id for m in received])
            assert next_inputs.try_seal()

    scheduler = RunScheduler(execute, max_workers=1)
    scheduler.start()
    try:
        current = scheduler.submit(
            RunRequest(event=UserEvent("session", ""), run_id="run", input_buffer=inputs)
        )
        assert opened.wait(2)
        msg = UserInput("1", "first followup")
        assert scheduler.offer_user_input("another session", msg) is None
        ticket = scheduler.offer_user_input("session", msg)
        release.set()
        assert ticket is not None and ticket.wait(2) == _receipt(msg)
        assert sealed.wait(2)
        msg2 = UserInput("2", "just after terminal decision")
        assert scheduler.offer_user_input("session", msg2) is None
        successor = scheduler.submit(
            RunRequest(event=UserEvent("session", ""), run_id="next", input_buffer=next_inputs)
        )
        ticket2 = scheduler.offer_user_input("session", msg2)
        assert ticket2 is not None and ticket2.run_id == successor.run_id
        finish.set()
        assert ticket2.wait(2).run_id == successor.run_id
        assert current.wait(2) is not None and successor.wait(2) is not None
        assert current.terminal and current.terminal.outcome == RunOutcome.COMPLETED
        assert successor.terminal and successor.terminal.outcome == RunOutcome.COMPLETED
    finally:
        release.set()
        finish.set()
        assert scheduler.stop()
