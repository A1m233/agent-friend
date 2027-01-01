"""Read only control identities when restoring ordinary execution history.

An old run still has its original position, identity and runtime owner for
deduplication, rewrites and reconciliation. Its timing and presentation
details are only needed when someone actually inspects the run.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from ..cold_history import ColdHistory, _Fields, _Row
from ..events import Event, EventType
from ..query import _ReadOnlyDict

DDL = (
    "CREATE TABLE IF NOT EXISTS run_records (position INTEGER PRIMARY KEY, "
    "uuid TEXT NOT NULL, offset INTEGER NOT NULL, size INTEGER NOT NULL, digest BLOB NOT NULL, "
    "ts TEXT NOT NULL, run_id TEXT NOT NULL, status TEXT, owner TEXT, shape TEXT NOT NULL)"
)
INSERT = "INSERT INTO run_records VALUES (?,?,?,?,?,?,?,?,?,?)"


def record(
    db: sqlite3.Connection, position: int, event: Event, offset: int, size: int, digest: str
) -> None:
    run_id = event.payload.get("run_id")
    owner = event.meta.get("owner_runtime_instance_id")
    status = event.payload.get("status")
    if (
        not isinstance(run_id, str)
        or not run_id
        or (event.type == "run_terminal" and status != "completed")
        or (event.type == "run_started" and "status" in event.payload)
        or (
            event.meta
            and (
                not isinstance(owner, str)
                or event.meta != {"run_id": run_id, "owner_runtime_instance_id": owner}
            )
        )
    ):
        return
    db.execute(
        INSERT,
        (
            position,
            event.uuid,
            offset,
            size,
            bytes.fromhex(digest),
            event.ts.isoformat(),
            run_id,
            status,
            owner,
            json.dumps(list(event.payload), separators=(",", ":")),
        ),
    )


class Reader:
    """Pool repeated immutable field names only inside the current session."""

    def __init__(self, history: ColdHistory) -> None:
        self.history = history
        self.shapes: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
        self.owners: dict[str, str] = {}
        self.empty = _ReadOnlyDict()
        self._last_meta = self.empty

    def event(
        self,
        uid: str,
        kind: EventType,
        offset: int,
        size: int,
        digest: bytes,
        ts: str,
        run_id: str,
        status: str | None,
        owner: str | None,
        shape: str,
    ) -> Event:
        if (
            not isinstance(digest, bytes)
            or not run_id
            or kind not in ("run_started", "run_terminal")
        ):
            raise ValueError("invalid control row")
        if shape not in self.shapes:
            keys = tuple(json.loads(shape))
            if not all(isinstance(k, str) for k in keys) or "run_id" not in keys:
                raise ValueError("invalid control fields")
            self.shapes[shape] = keys, tuple(k for k in keys if k not in {"run_id", "status"})
        keys, cold = self.shapes[shape]
        if kind == "run_terminal":
            if status != "completed" or "status" not in keys:
                raise ValueError("invalid terminal control")
            kind = "run_terminal"
            status = "completed"
        elif status is not None or "status" in keys:
            raise ValueError("invalid start control")
        else:
            kind = "run_started"
        meta = self.empty
        if owner is not None:
            if (
                self._last_meta.get("run_id") == run_id
                and self._last_meta.get("owner_runtime_instance_id") == owner
            ):
                meta = self._last_meta
                run_id = meta["run_id"]
            else:
                meta = self._last_meta = _ReadOnlyDict(
                    run_id=run_id, owner_runtime_instance_id=self.owners.setdefault(owner, owner)
                )
        row = _Row(self.history, uid, kind, offset, size, digest.hex())
        visible = dict.fromkeys(keys)
        visible["run_id"] = run_id
        if status is not None:
            visible["status"] = status
        payload = _Fields(visible, row, "payload", cold) if cold else _ReadOnlyDict(visible)
        return Event(kind, uid, datetime.fromisoformat(ts), payload, meta)
