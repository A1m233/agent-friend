"""Tie retained queues and IM identity to one exclusively owned replacement.

The desktop journal decides between rollback and commit. The local receipt only
records evidence needed by the Bridge after the original sessions have moved.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from agent.sessions.management.validation import archived_for_transfer
from pydantic import BaseModel, ConfigDict

from agent import SessionNotFoundError

from ..protocols.im.credentials import ImCredential
from ..protocols.im.state import IMStateStore, imported_binding_id, imported_routes
from ..session_requests.service import SessionRequestService
from . import ledgers

if TYPE_CHECKING:
    from ..assembly import BridgeRuntime
    from ..protocols.im.runtime import IMRuntime


class OperationConflict(ValueError):
    """No change is allowed without the same original evidence."""


class _IMIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    credentials: str
    routes: str


class _Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    operation: str
    phase: Literal["prepared", "applying", "applied", "retiring", "completed", "rolledBack"]
    prepared: datetime
    original: _IMIdentity
    incoming: str
    applied: _IMIdentity | None = None
    files: dict[str, str]
    sessions: dict[str, str]
    routes: dict[str, list[str]]
    outcomes: dict[str, tuple[str, str]]
    cutoff: datetime | None = None
    paused: int = 0


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _identity(credentials: list[ImCredential], state: dict[str, Any]) -> _IMIdentity:
    return _IMIdentity(
        credentials=_digest(sorted(_digest(asdict(item)) for item in credentials)),
        routes=_digest(state),
    )


def _current(im: IMRuntime) -> _IMIdentity:
    return _identity(im.migration_snapshot_credentials(), im.migration_snapshot_state())


def _read(path: Path) -> _Receipt | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    return _Receipt.model_validate_json(raw)


def _write(path: Path, receipt: _Receipt) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".part")
    with temporary.open("wb") as handle:
        handle.write(receipt.model_dump_json().encode())
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def _routes(
    runtime: BridgeRuntime, im: IMRuntime, *, before_import: str | None = None
) -> dict[str, list[str]]:
    accounts = {
        (cred.im_type, cred.user_openid or cred.bind_id): cred.app_id
        for cred in im.migration_snapshot_credentials()
    }
    store = IMStateStore(
        runtime.settings.im_state_path,
        session_created_at=runtime.persistent_session_manager.reader.created_at,
    )
    targets: dict[str, list[str]] = {}
    for binding in store.list_bindings():
        key = binding.key
        app = accounts.get((key.im_type, key.provider_bind_id))
        if not app or not store.session_matches(binding):
            continue
        # Compare the original route through the same one-way transformation
        # as the imported one. Rebinding to identical addresses grants nothing.
        identity = (
            imported_binding_id(before_import, binding.binding_id)
            if before_import
            else binding.binding_id
        )
        fingerprint = _digest((app, identity, asdict(key), str(binding.session_created_at)))
        targets.setdefault(binding.session_id, []).append(fingerprint)
    return {sid: sorted(values) for sid, values in targets.items()}


def _created(runtime: BridgeRuntime, sid: str) -> str | None:
    try:
        return runtime.persistent_session_manager.reader.created_at(sid).isoformat()
    except SessionNotFoundError:
        return None


class LocalWork:
    def __init__(self, runtime: BridgeRuntime, im: IMRuntime, operation: str):
        self.runtime = runtime
        self.im = im
        self.settings = runtime.settings
        self.path = self.settings.sessions_dir.parent / "migration-local" / "operation.json"
        self.operation = operation

    def _receipt(self) -> _Receipt:
        record = _read(self.path)
        if record is None or record.operation != self.operation:
            raise OperationConflict("migration operation missing or changed")
        return record

    def prepare(self, incoming: dict[str, Any] | None) -> dict[str, Any]:
        previous = _read(self.path)
        if previous and previous.operation == self.operation:
            if previous.incoming != _digest(incoming) or previous.phase != "prepared":
                raise OperationConflict("migration preparation changed")
            if previous.original != _current(self.im):
                raise OperationConflict("original credentials changed")
            return imported_routes(incoming, operation=self.operation, activated=previous.prepared)
        if previous and previous.phase in ("applying", "applied", "retiring"):
            raise OperationConflict("prior migration is not settled")
        prepared = datetime.now(UTC)
        planned = imported_routes(incoming, operation=self.operation, activated=prepared)
        files = ledgers.inventory(self.settings)
        targets = ledgers.active_targets(self.settings, files)
        archived = archived_for_transfer(self.settings.sessions_dir, targets)
        sessions = {
            target: created
            for target in targets
            if target not in archived and (created := _created(self.runtime, target)) is not None
        }
        record = _Receipt(
            version=1,
            operation=self.operation,
            phase="prepared",
            prepared=prepared,
            original=_current(self.im),
            incoming=_digest(incoming),
            files=files,
            sessions=sessions,
            routes=_routes(self.runtime, self.im, before_import=self.operation),
            outcomes=ledgers.original_results(
                self.settings,
                files,
                partial(SessionRequestService.persisted_terminal, self.runtime),
            ),
        )
        _write(self.path, record)
        return planned

    async def replace(
        self,
        mode: Literal["import", "rollback"],
        credentials: list[ImCredential],
        state: dict[str, Any] | None,
    ) -> dict[str, Any]:
        record = self._receipt()
        current = _current(self.im)
        if mode == "rollback":
            if (
                record.phase in ("retiring", "completed")
                or state is None
                or _identity(credentials, state) != record.original
            ):
                raise OperationConflict("unverified rollback")
            target = state
            digest = record.original
        else:
            if record.phase not in (
                "prepared",
                "applying",
                "applied",
            ) or record.incoming != _digest(state):
                raise OperationConflict("unverified import")
            target = imported_routes(state, operation=self.operation, activated=record.prepared)
            digest = _identity(credentials, target)
            if record.applied is not None and record.applied != digest:
                raise OperationConflict("different credentials for an existing import")
        # A crash may separate the two atomic replacements. Check both
        # components against this operation before completing or undoing it.
        allowed = (record.original, record.applied or record.original)
        if not any(item.credentials == current.credentials for item in allowed) or not any(
            item.routes == current.routes for item in allowed
        ):
            raise OperationConflict("IM snapshot no longer matches this migration")
        if mode == "import":
            record.phase = "applying"
            record.applied = digest
            _write(self.path, record)
        if current != digest:
            await self.im.migration_replace_credentials(credentials, target)
        if _current(self.im) != digest:
            raise OperationConflict("credentials not confirmed")
        record.phase = "applied" if mode == "import" else "rolledBack"
        _write(self.path, record)
        return target

    def retire(self) -> int:
        """Called after the owner's durable decision to finish the replacement."""
        record = self._receipt()
        if record.phase == "completed":
            return record.paused
        if record.phase not in ("applied", "retiring") or record.applied != _current(self.im):
            raise OperationConflict("replacement not confirmed")
        routes = _routes(self.runtime, self.im)
        archived = archived_for_transfer(self.settings.sessions_dir, record.sessions)
        retained = {
            sid
            for sid, created in record.sessions.items()
            if sid not in archived and _created(self.runtime, sid) == created
        }

        def valid(sid: str | None, uses_im: bool, reminder: bool) -> bool:
            if reminder:
                # Reminder routing considers *all* bound sessions before falling
                # back to the origin. A new account may otherwise get local text.
                return routes == record.routes and (
                    sid in retained or (sid is None and bool(routes))
                )
            return bool(
                sid
                and sid in retained
                and (not uses_im or routes.get(sid) == record.routes.get(sid))
            )

        record.phase = "retiring"
        record.cutoff = record.cutoff or datetime.now(UTC)
        _write(self.path, record)
        record.paused = ledgers.retire(
            self.settings, record.files, record.cutoff, valid, record.outcomes, record.sessions
        )
        self._expire_cached_routes()
        record.phase = "completed"
        _write(self.path, record)
        return record.paused

    def _expire_cached_routes(self) -> None:
        # Next connect starts a new gateway session. Old aliases and resume
        # cursors are neither proof of consent nor portable input receipts.
        self.settings.im_reference_alias_path.unlink(missing_ok=True)
        try:
            records = list(self.settings.im_resume_dir.iterdir())
        except FileNotFoundError:
            return
        for path in records:
            if re.fullmatch(r"qq_[0-9a-f]{16}\.json", path.name):
                path.unlink(missing_ok=True)
