"""Conservative concurrent volume admission; stale owners remain protected."""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .files import write_json
from .locks import lock
from .policy import managed_growth, plan
from .store import Storage


@contextmanager
def reserve(storage: Storage, needs: list[tuple[str, Path, int]]) -> Iterator[None]:
    operation = uuid.uuid4().hex
    destination = storage.control / "reservations" / f"{operation}.json"
    guard = storage.lock_path("admission", "volumes")
    with lock(guard):
        # Another worktree can reserve space between planning and taking this lock.
        # Check both the shared budget and the actual volumes before publication.
        current = plan(storage, needs=needs)
        planned = current["space"]
        if not planned["allowed"]:
            raise RuntimeError(
                "insufficient unreserved volume space; inspect active or interrupted operations"
            )
        if not current["budgetSatisfied"]:
            raise RuntimeError(
                "build admission blocked by concurrent cache usage or incomplete inventory: "
                f"shortfall={current['budgetShortfallBytes']} unknown={current['unknownObjects']}"
            )
        write_json(
            destination,
            {
                "schemaVersion": 1,
                "operationId": operation,
                "repoId": storage.repo_id,
                "ownerPid": os.getpid(),
                "startedAt": time.time(),
                "managedGrowthBytes": managed_growth(needs),
                "volumes": planned["volumes"],
            },
        )
    storage.operation_id = operation
    finished = False
    try:
        yield
        finished = True
    except Exception:
        finished = True
        raise
    finally:
        # Abrupt interruption may leave child writers; do not release their reserved capacity.
        storage.operation_id = None
        if finished:
            with lock(guard):
                destination.unlink()
