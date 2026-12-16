"""Ownership of the Windows Job used to verify one outstanding dispatch."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass

from .exec_server import ExecServerClient, ExecServerError

logger = logging.getLogger(__name__)

# Bound the number of retained native services, including live descendants and
# unresolved starts. Control requests use their original connection, never a slot.
MAX_EXECUTORS_PER_DOMAIN = 8


class DuplicateOperationError(RuntimeError):
    pass


class ExecutorCapacityError(RuntimeError):
    pass


@dataclass
class _Slot:
    domain: str
    client: ExecServerClient
    operation: str | None
    retiring: bool = False
    submitted: bool = False


class ExecutorPool:
    """Connections are reusable only after an explicit release by the original owner."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._slots: dict[str, _Slot] = {}
        self._opening: dict[str, int] = {}
        self._opening_operations: set[str] = set()
        self._closed = False

    def acquire(
        self, domain: str, operation: str | None, create: Callable[[], ExecServerClient]
    ) -> ExecServerClient:
        try:
            cached = self._reserve(domain, operation)
        except ExecutorCapacityError:
            # The last retirement may have failed with no further RPCs to
            # trigger observation. Recheck only this domain, only once.
            self.reap(domain=domain)
            cached = self._reserve(domain, operation)
        if cached is not None:
            return cached
        try:
            # Handshakes and shutdown must not hold the runtime or registry lock.
            client = create()
            with self._condition:
                if not self._closed:
                    self._slots[client.instance_id] = _Slot(domain, client, operation)
                    return client
            client.close()
            raise ExecutorCapacityError("command runtime is closing")
        finally:
            with self._condition:
                self._opening[domain] -= 1
                if operation is not None:
                    self._opening_operations.discard(operation)
                self._condition.notify_all()

    def _reserve(self, domain: str, operation: str | None) -> ExecServerClient | None:
        with self._condition:
            if operation is None:
                self._condition.wait_for(lambda: self._closed or not self._opening.get(domain))
            elif operation in self._opening_operations or any(
                slot.operation == operation for slot in self._slots.values()
            ):
                raise DuplicateOperationError(operation)
            if self._closed:
                raise ExecutorCapacityError("command runtime is closing")
            occupied = self._opening.get(domain, 0)
            for slot in self._slots.values():
                if slot.domain != domain:
                    continue
                if (
                    slot.operation is None
                    and not slot.retiring
                    and not slot.client.disconnected
                    and (operation is None or not slot.client.has_pending_requests)
                ):
                    slot.operation = operation
                    slot.submitted = False
                    return slot.client
                occupied += 1
            if occupied >= MAX_EXECUTORS_PER_DOMAIN:
                raise ExecutorCapacityError("no idle command executor")
            self._opening[domain] = self._opening.get(domain, 0) + 1
            if operation is not None:
                self._opening_operations.add(operation)
            return None

    def submitted(self, client: ExecServerClient, operation: str) -> None:
        # A retry can reuse both identities. Until the new dispatch is journaled,
        # the previous not_started record must not release this reservation.
        with self._condition:
            slot = self._slots.get(client.instance_id)
            if slot is not None and slot.operation == operation:
                slot.submitted = True

    def assigned(self) -> list[tuple[ExecServerClient, str]]:
        with self._condition:
            return [
                (slot.client, slot.operation)
                for slot in self._slots.values()
                if slot.operation is not None and slot.submitted and not slot.retiring
            ]

    def release(self, client: ExecServerClient, operation: str) -> None:
        with self._condition:
            slot = self._slots.get(client.instance_id)
            if slot is None or slot.operation != operation or self._closed:
                return
            slot.operation = None
            if client.resources_closed:
                del self._slots[client.instance_id]
                return
            slot.retiring = client.disconnected or any(
                other is not slot
                and other.domain == slot.domain
                and other.operation is None
                and not other.retiring
                and not other.client.disconnected
                for other in self._slots.values()
            )

    def reap(self, *, domain: str | None = None) -> None:
        """Called outside RPC callbacks. Never close a Job to *test* for live children."""
        with self._condition:
            if self._closed:
                return
            idle = [
                slot.client
                for slot in self._slots.values()
                if slot.operation is None
                and (slot.retiring or slot.client.disconnected)
                and (domain is None or slot.domain == domain)
                and not slot.client.has_pending_requests
            ]
        for client in idle:
            try:
                client.close()
            except (OSError, ExecServerError, subprocess.SubprocessError):
                logger.warning("Idle executor cleanup unconfirmed", exc_info=True)
                continue
            if os.name != "nt" or client.resources_closed:
                with self._condition:
                    self._slots.pop(client.instance_id, None)
                if domain is not None:
                    return

    def close_admission(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def closing_clients(self) -> list[ExecServerClient]:
        with self._condition:
            self._condition.wait_for(lambda: not any(self._opening.values()), timeout=12)
            return [slot.client for slot in self._slots.values()]
