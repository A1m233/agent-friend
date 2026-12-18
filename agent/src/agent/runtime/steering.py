"""Coordinate human input with a single run's journal writer and model loop."""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from itertools import islice
from typing import TYPE_CHECKING, TypeVar

from llm_providers.errors import ModelSamplingInterrupted

from .cancellation import CancellationToken

if TYPE_CHECKING:
    from ..session_requests.user_input import InputReceipt, UserInput

_T = TypeVar("_T")


class _YieldPreparation(Exception):
    """Unwind a cancellable session load before the owner mutates its journal."""


class RunControl(CancellationToken):
    """Service durable receipts on the one journal owner, even during a cooperative wait."""

    def __init__(self) -> None:
        super().__init__()
        self._receipt_lock = threading.Lock()
        self._receipt_owner: int | None = None
        self._receipts: dict[str, Callable[[], None]] = {}

    def __call__(self) -> None:
        self.raise_if_cancelled()

    def bind_receipt_owner(self) -> None:
        with self._receipt_lock:
            self._receipt_owner = threading.get_ident()

    def release_receipt_owner(self) -> None:
        with self._receipt_lock:
            self._receipt_owner = None
            self._receipts.clear()  # Uncommitted offers remain in the durable outbox.

    def offer_receipt(self, key: str, write: Callable[[], None]) -> bool:
        with self._receipt_lock:
            if self._receipt_owner is None or self.is_cancelled:
                return False
            self._receipts.setdefault(key, write)
            return True

    def raise_if_cancelled(self) -> None:
        super().raise_if_cancelled()
        if not self._receipts or self._receipt_owner != threading.get_ident():
            return
        with self._receipt_lock:
            receipts = tuple(self._receipts.values())
            self._receipts.clear()
        for write in receipts:
            write()
            super().raise_if_cancelled()

    def prepare_with_receipts(
        self,
        load: Callable[[Callable[[], None]], _T],
        receive_inputs: Callable[[], object],
        has_inputs: Callable[[], bool],
    ) -> _T:
        def check_read() -> None:
            super(RunControl, self).raise_if_cancelled()
            if self._receipt_owner == threading.get_ident() and (self._receipts or has_inputs()):
                raise _YieldPreparation()

        self.bind_receipt_owner()
        try:
            while True:
                receive_inputs()
                self.raise_if_cancelled()
                try:
                    return load(check_read)
                except _YieldPreparation:
                    continue
        finally:
            self.release_receipt_owner()


class SamplingPreempted(ModelSamplingInterrupted):
    """New input superseded this sampling attempt; the run remains active."""

    reason_code = "sampling_preempted"


class InputNotConfirmed(RuntimeError):
    """The run closed before it could confirm this input. Look up its stable ID."""


class InputTicket:
    """Multiple retries can wait on one durable receipt without owning the run."""

    def __init__(self, run_id: str, message: UserInput) -> None:
        self.run_id = run_id
        self.message_id = message.message_id
        self._result: Future[InputReceipt] = Future()
        self._publication: Future[None] = Future()

    def release_after_publication(self, release: Callable[[], None]) -> None:
        """Retire the in-flight write and any blob holds even if the caller stopped waiting."""
        self._publication.add_done_callback(lambda _: release())

    def _finished_writing(self) -> None:
        self._publication.set_result(None)

    @property
    def publication_finished(self) -> bool:
        return self._publication.done()

    def wait(self, timeout: float | None = None) -> InputReceipt:
        return self._result.result(timeout=timeout)


class RunInputBuffer:
    """One writer pumps and adopts messages; ingress can always offer or retry.

    The short condition lock orders admission, sampling fences, dispatch, and
    sealing. The worker does journal I/O without holding it. A successful
    ticket proves persistence only; adoption is a separate durable checkpoint.
    """

    def __init__(self, session_id: str, run_id: str) -> None:
        self.session_id = session_id
        self.run_id = run_id
        self._condition = threading.Condition()
        self._tickets: dict[str, tuple[str, InputTicket]] = {}
        self._waiting: deque[UserInput] = deque()
        self._writing: InputTicket | None = None
        self._ready: deque[UserInput] = deque()
        self._applying = 0
        self._revision = 0
        self._first_confirmed = False
        self._sealed = False

    @property
    def revision(self) -> int:
        with self._condition:
            return self._revision

    @property
    def first_confirmed(self) -> bool:
        with self._condition:
            return self._first_confirmed

    @property
    def accepting(self) -> bool:
        """Report the admission boundary without reserving a position in the buffer."""
        with self._condition:
            return not self._sealed

    def offer(self, message: UserInput) -> InputTicket | None:
        fingerprint = message.fingerprint
        with self._condition:
            known = self._tickets.get(message.message_id)
            if known is not None:
                if known[0] != fingerprint:
                    raise ValueError("user_input_id_conflict")
                return known[1]
            if self._sealed:
                return None
            ticket = InputTicket(self.run_id, message)
            self._waiting.append(message)
            self._tickets[message.message_id] = (fingerprint, ticket)
            self._revision += 1
            self._condition.notify_all()
            return ticket

    def has_unreceived(self) -> bool:
        with self._condition:
            return bool(self._waiting)

    def wait_for_change(self, revision: int, timeout: float | None = None) -> bool:
        """Wait without missing an offer that raced subscribing to the wakeup."""
        with self._condition:
            return self._condition.wait_for(
                lambda: self._revision != revision or self._sealed, timeout=timeout
            )

    def receive(self, persist: Callable[[UserInput], InputReceipt]) -> tuple[UserInput, ...]:
        """Persist a bounded snapshot in admission order. Only the owner calls this."""
        with self._condition:
            count = len(self._waiting)
        received: list[UserInput] = []
        for _ in range(count):
            with self._condition:
                if not self._waiting:
                    break
                if self._writing is not None:
                    raise RuntimeError("concurrent user input writers")
                message = self._waiting.popleft()
                _, ticket = self._tickets[message.message_id]
                self._writing = ticket
            try:
                receipt = persist(message)
                if (receipt.session_id, receipt.message_id) == (
                    self.session_id,
                    message.message_id,
                ) and receipt.run_id != self.run_id:
                    raise InputNotConfirmed("input_already_owned_by_another_run")
                if (receipt.session_id, receipt.run_id, receipt.message_id) != (
                    self.session_id,
                    self.run_id,
                    message.message_id,
                ):
                    raise ValueError("user input persistence returned a mismatched receipt")
            except BaseException as exc:
                from ..session_requests.errors import InputTargetChanged

                with self._condition:
                    if not ticket._result.done():
                        ticket._result.set_exception(exc)
                    del self._tickets[message.message_id]
                    self._writing = None
                    if self._first_confirmed and isinstance(exc, InputTargetChanged):
                        # A stale queued steer cannot tear down another input's live execution.
                        continue
                raise
            finally:
                ticket._finished_writing()
            with self._condition:
                self._writing = None
                if not self._sealed:
                    self._ready.append(message)
                self._first_confirmed = True
                if not ticket._result.done():
                    ticket._result.set_result(receipt)
                received.append(message)
        return tuple(received)

    def pending_inputs(self) -> tuple[UserInput, ...]:
        with self._condition:
            return tuple(self._ready)

    @contextmanager
    def applying(self, *, first_only: bool) -> Iterator[tuple[UserInput, ...]]:
        """Pin exactly the prefix whose checkpoint the owner is about to commit."""
        with self._condition:
            if self._applying:
                raise RuntimeError("concurrent input checkpoints")
            batch = tuple(islice(self._ready, 1)) if first_only else tuple(self._ready)
            self._applying = len(batch)
        try:
            yield batch
        finally:
            with self._condition:
                self._applying = 0
                if self._sealed:
                    self._ready.clear()

    def mark_applied(self, message_ids: Sequence[str]) -> None:
        """The caller committed the matching prefix to the run's input checkpoint."""
        with self._condition:
            count = self._applying or len(message_ids)
            if list(message_ids) != [m.message_id for m in islice(self._ready, count)]:
                raise ValueError("user inputs must be applied in receipt order")
            for _ in message_ids:
                self._ready.popleft()

    def sampling_revision(self) -> int:
        """Capture a generation only if every offered input is already accounted for."""
        with self._condition:
            if self._sealed or self._waiting or self._writing is not None or self._ready:
                raise SamplingPreempted
            return self._revision

    def check_sampling(self, revision: int) -> None:
        with self._condition:
            if self._revision != revision:
                raise SamplingPreempted

    def dispatch_if_current(self, revision: int, submit: Callable[[], _T]) -> _T:
        """Atomically hand off a tool to its worker. Never run the tool in submit."""
        with self._condition:
            if self._sealed or self._revision != revision:
                raise SamplingPreempted
            return submit()

    def try_seal(self) -> bool:
        with self._condition:
            if self._waiting or self._writing is not None or self._ready or self._applying:
                return False
            self._sealed = True
            self._condition.notify_all()
            return True

    def stop_admission(self, reason: str) -> Callable[[], None]:
        """Seal and wake waiters now. Release blob holds outside scheduler locks."""
        with self._condition:
            self._sealed = True
            unwritten = [self._tickets.pop(message.message_id)[1] for message in self._waiting]
            self._waiting.clear()
            # A stop cannot roll back a checkpoint already being written. Let
            # the owner verify its prefix, even if the journal append won.
            if not self._applying:
                self._ready.clear()
            for ticket in unwritten:
                ticket._result.set_exception(InputNotConfirmed(reason))
            if self._writing is not None and not self._writing._result.done():
                self._writing._result.set_exception(InputNotConfirmed(reason))
            self._condition.notify_all()

        def release() -> None:
            for ticket in unwritten:
                ticket._finished_writing()

        return release

    def close(self, reason: str) -> None:
        self.stop_admission(reason)()
