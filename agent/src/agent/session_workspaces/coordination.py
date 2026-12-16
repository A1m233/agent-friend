"""Per-workspace admission and durable facts, owned by the desktop user.

The state directory is private and must be outside every sandbox-writable root.
The short file lock coordinates admission/publication across processes; a running
command holds a durable use record, never that lock.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import stat
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import portalocker

from .types import RootBinding, relative_location

if TYPE_CHECKING:
    from ..command_runtime.lifecycle.store import LifecycleRecord

ResourceState = Literal["active", "unverified", "closed", "not_created"]
MaintenanceKind = Literal["maintenance", "cleanup"]
MaintenanceResult = Literal["verified", "partial", "failed", "cancelled"]
StateFailure = Literal[
    "busy", "incompatible", "corrupt", "access_denied", "identity_changed", "unavailable"
]
DatabaseIdentity = tuple[int, int, int, int]
MAX_INTENT_BYTES = 64 * 1024


class WorkspaceConflict(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        state_reason: StateFailure | None = None,
        database_identity: DatabaseIdentity | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        # Only the maintenance catalog may expose an allowlisted state reason.
        # Tools and other routes use code. Storage identity stays private.
        self.state_reason = state_reason
        self.database_identity = database_identity


def _sqlite_failure(error: sqlite3.Error) -> StateFailure:
    # SQLite can return an extended code, e.g. SQLITE_BUSY_SNAPSHOT.
    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return "busy"
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return "corrupt"
    if code in (sqlite3.SQLITE_PERM, sqlite3.SQLITE_AUTH, sqlite3.SQLITE_READONLY):
        return "access_denied"
    return "unavailable"


def _database_identity(path: Path) -> DatabaseIdentity:
    try:
        parent = path.parent.lstat()
        database = path.lstat()
    except FileNotFoundError as exc:
        raise WorkspaceConflict(
            "workspace_state_unavailable", state_reason="identity_changed"
        ) from exc
    except OSError as exc:
        raise WorkspaceConflict(
            "workspace_state_unavailable",
            state_reason="access_denied" if isinstance(exc, PermissionError) else "unavailable",
        ) from exc
    if (
        not stat.S_ISDIR(parent.st_mode)
        or not stat.S_ISREG(database.st_mode)
        or any(
            not item.st_ino or getattr(item, "st_file_attributes", 0) & 0x400
            for item in (parent, database)
        )
    ):
        raise WorkspaceConflict("workspace_state_unavailable", state_reason="identity_changed")
    return parent.st_dev, parent.st_ino, database.st_dev, database.st_ino


@dataclass(frozen=True)
class WorkspaceUse:
    operation_id: str
    domain: str
    roots: tuple[str, ...]
    resource_state: str


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    kind: str
    status: str
    attempt: int
    first_error: str | None
    last_error: str | None


@dataclass(frozen=True)
class WorkspaceSnapshot:
    session_id: str
    binding: RootBinding
    uses: tuple[WorkspaceUse, ...]
    receipt: Receipt | None


@dataclass(frozen=True)
class CountAttempt:
    session_key: str
    binding: RootBinding
    operation_id: str
    attempt: int
    runtime_id: str
    worker_id: str | None
    public: bool
    projection: dict[str, str] | None
    worker_restarted: bool = False


@dataclass(frozen=True)
class WorkspaceIntent:
    session_key: str
    operation_id: str
    attempt: int
    kind: str
    data: dict[str, Any]
    workers_restarted: bool = False


@dataclass(frozen=True)
class CleanupObservation:
    outcome: Literal["absent", "complete", "partial", "failed", "logical_delete_failed", "retained"]
    removed_count: int | None
    native_error: int | None = None
    pending: bool = False
    grant_status: Literal["requested", "verified", "rejected", "unverified"] | None = None
    grant_error: str | None = None
    first_native_error: int | None = None

    def encode(self) -> str:
        from dataclasses import asdict

        if self.removed_count is not None and self.removed_count < 0:
            raise ValueError("invalid cleanup count")
        if self.grant_error is not None:
            _identifier(self.grant_error)
        return json.dumps(asdict(self))


@dataclass(frozen=True)
class CleanupRecord:
    session_key: str
    operation_id: str
    attempt: int
    case_id: str
    subject: dict[str, Any] | None
    binding: RootBinding | None
    status: str
    error: str | None
    pending: bool
    removed: int | None
    settled: bool


def _identifier(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,192}", value):
        raise ValueError("expected a bounded operation identifier or code")
    return value


def _session_key(session_id: str) -> str:
    if not session_id or len(session_id) > 512:
        raise ValueError("invalid session identifier")
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def _stored_object(raw: str) -> dict[str, Any]:
    """A damaged private record cannot grant a capability or stand for an empty record."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError, RecursionError) as exc:
        raise WorkspaceConflict("workspace_state_unavailable") from exc
    if not isinstance(data, dict):
        raise WorkspaceConflict("workspace_state_unavailable")
    return data


def _stored_binding(value: object) -> None:
    if not isinstance(value, dict):
        raise WorkspaceConflict("workspace_state_unavailable")
    try:
        RootBinding(**value)
    except (TypeError, ValueError) as exc:
        raise WorkspaceConflict("workspace_state_unavailable") from exc


def _check_subject(data: dict[str, Any]) -> None:
    if (
        not isinstance(data.get("session_id"), str)
        or not data["session_id"]
        or type(data.get("anchor_depth")) is not int
        or data["anchor_depth"] < 1
        or "binding" not in data
    ):
        raise WorkspaceConflict("workspace_state_unavailable")
    _stored_binding(data.get("parent"))
    if data["binding"] is not None:
        _stored_binding(data["binding"])


def _stored_intent(raw: str, kind: str) -> dict[str, Any]:
    data = _stored_object(raw)
    workers = data.get("workers")
    if not isinstance(workers, dict) or any(
        not op
        or not isinstance(pair, list)
        or len(pair) != 2
        or not all(isinstance(value, str) and value for value in pair)
        for op, pair in workers.items()
    ):
        raise WorkspaceConflict("workspace_state_unavailable")
    if kind == "read":
        _stored_binding(data.get("binding"))
        selected = data.get("selected")
        if (
            not isinstance(selected, dict)
            or not selected
            or not isinstance(data.get("runtime_id"), str)
        ):
            raise WorkspaceConflict("workspace_state_unavailable")
        for identity in selected.values():
            _stored_binding(identity)
    else:
        _check_subject(data)
        removed = data.get("removed_count")
        if (
            kind not in ("cleanup", "absent")
            or (kind == "absent") != (data["binding"] is None)
            or (removed is not None and (type(removed) is not int or removed < 0))
            or data.get("phase")
            not in (
                ("logical", "logical_complete")
                if kind == "absent"
                else ("logical", "physical", "grant")
            )
        ):
            raise WorkspaceConflict("workspace_state_unavailable")
        pending = data.get("pending")
        if pending is not None:
            if (
                not isinstance(pending, dict)
                or type(pending.get("directory")) is not bool
                or not isinstance(pending.get("path"), str)
                or not pending["path"]
            ):
                raise WorkspaceConflict("workspace_state_unavailable")
            _stored_binding(pending.get("binding"))
            _stored_binding(pending.get("parent"))
    return data


def _stored_cleanup(raw: str) -> dict[str, Any]:
    facts = _stored_object(raw)
    count = facts.get("removed_count")
    if (
        type(facts.get("pending")) is not bool
        or "removed_count" not in facts
        or (count is not None and (type(count) is not int or count < 0))
        or facts.get("outcome")
        not in ("absent", "complete", "partial", "failed", "logical_delete_failed", "retained")
        or any(
            facts.get(k) is not None and type(facts[k]) is not int
            for k in ("native_error", "first_native_error")
        )
        or (facts.get("grant_error") is not None and not isinstance(facts["grant_error"], str))
        or facts.keys() - CleanupObservation.__dataclass_fields__.keys()
        or facts.get("grant_status")
        not in (None, "requested", "verified", "rejected", "unverified")
    ):
        raise WorkspaceConflict("workspace_state_unavailable")
    return facts


def workspace_owner(directory: Path, scope_key: str) -> portalocker.Lock:
    # Preserve the lock identity first used by the count protocol.
    return portalocker.Lock(
        directory / f".count-owner-{_session_key(scope_key)}.lock",
        mode="a+b",
        timeout=0,
        flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
    )


class WorkspaceStore:
    def __init__(
        self,
        state_dir: Path,
        *,
        timeout_seconds: float = 5.0,
        reopen: DatabaseIdentity | None = None,
    ) -> None:
        from ..command_runtime.lifecycle.windows import protect_directory

        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("invalid workspace lock timeout")
        self.directory = state_dir.absolute()
        self.timeout_seconds = timeout_seconds
        self._path = self.directory / "workspaces.db"
        self._identity = reopen
        if reopen is not None and _database_identity(self._path) != reopen:
            raise WorkspaceConflict("workspace_state_unavailable", state_reason="identity_changed")
        protect_directory(self.directory)
        with self._db(initial=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, 3, 4, 5, 6, 7, 8):
                raise WorkspaceConflict("workspace_store_incompatible", state_reason="incompatible")
            if not version and reopen is not None:
                raise WorkspaceConflict("workspace_state_unavailable", state_reason="corrupt")
            if not version:
                db.execute(
                    "CREATE TABLE bindings (key TEXT PRIMARY KEY, session_id TEXT NOT NULL,"
                    " volume TEXT NOT NULL, file_id TEXT NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE uses (key TEXT NOT NULL REFERENCES bindings(key),"
                    " operation_id TEXT NOT NULL, domain TEXT NOT NULL, roots TEXT NOT NULL,"
                    " state TEXT NOT NULL CHECK(state IN ('active','unverified')),"
                    " PRIMARY KEY(key,operation_id))"
                )
                db.execute(
                    "CREATE TABLE receipts (key TEXT PRIMARY KEY REFERENCES bindings(key),"
                    " operation_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('maintenance','cleanup')),"
                    " status TEXT NOT NULL CHECK(status IN ('running','verified','partial','failed','cancelled')),"
                    " attempt INTEGER NOT NULL CHECK(attempt>0), first_error TEXT, last_error TEXT)"
                )
            if version < 2:
                db.execute("ALTER TABLE receipts ADD COLUMN cleanup_result TEXT")
                # An absent root has no object identity. Its tombstone still prevents
                # an already-planned writer from creating it after logical deletion.
                db.execute(
                    "CREATE TABLE empty_cleanups (key TEXT PRIMARY KEY, operation_id TEXT NOT NULL,"
                    " status TEXT NOT NULL CHECK(status IN ('running','absent','logical_delete_failed','logical_delete_unconfirmed','unverified')))"
                )
                db.execute("PRAGMA user_version=2")
            if version < 3:
                db.execute(
                    "CREATE TABLE unbounded_host_uses (operation_id TEXT PRIMARY KEY,"
                    " state TEXT NOT NULL CHECK(state IN ('active','unverified')))"
                )
                db.execute("PRAGMA user_version=3")
            if version < 4:
                # Earlier reservations have no provable execution owner. Preserve
                # them as NULL instead of attaching them to the current runtime.
                db.execute("ALTER TABLE uses ADD COLUMN runtime_instance_id TEXT")
                db.execute("ALTER TABLE unbounded_host_uses ADD COLUMN runtime_instance_id TEXT")
                db.execute("PRAGMA user_version=4")
            if version < 5:
                # An attempt is created atomically with the running receipt. A
                # terminal public projection survives replacement of the root's
                # receipt until the UI journal acknowledges this exact operation.
                db.execute(
                    "CREATE TABLE count_attempts (operation_id TEXT PRIMARY KEY,"
                    " key TEXT NOT NULL REFERENCES bindings(key), attempt INTEGER NOT NULL,"
                    " runtime_id TEXT NOT NULL, worker_id TEXT, public INTEGER NOT NULL,"
                    " projection TEXT)"
                )
                db.execute("PRAGMA user_version=5")
            if version < 6:
                db.execute(
                    "ALTER TABLE receipts ADD COLUMN resources_settled INTEGER NOT NULL DEFAULT 0"
                )
                # Preserve the two release decisions made by the earlier count protocol.
                db.execute(
                    "UPDATE receipts SET resources_settled=1 WHERE kind='maintenance' AND status='failed' "
                    "AND last_error IN ('workspace_count_reconciled_access_denied','workspace_count_verification_failed')"
                )
                db.execute(
                    "CREATE TABLE operation_intents (session_key TEXT PRIMARY KEY, operation_id TEXT NOT NULL,"
                    " attempt INTEGER NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL)"
                )
                db.execute("PRAGMA user_version=6")
            if version < 7:
                db.execute(
                    "CREATE TABLE admin_counts (operation_id TEXT PRIMARY KEY, key TEXT NOT NULL "
                    "REFERENCES bindings(key), request_id TEXT NOT NULL UNIQUE, request_key TEXT NOT NULL, "
                    "attempt INTEGER NOT NULL, expires_ms INTEGER NOT NULL, projection TEXT NOT NULL, "
                    "settled INTEGER NOT NULL DEFAULT 0, UNIQUE(key,request_key))"
                )
                db.execute("PRAGMA user_version=7")
            if version < 8:
                # A witness belongs to this reservation, never to a reusable
                # process ID. Only explicit reconciliation records one.
                for table in ("uses", "unbounded_host_uses", "count_attempts", "operation_intents"):
                    db.execute(f"ALTER TABLE {table} ADD COLUMN boot_observation TEXT")
                for table in ("count_attempts", "operation_intents"):
                    db.execute(
                        f"ALTER TABLE {table} ADD COLUMN workers_restarted INTEGER NOT NULL DEFAULT 0"
                    )
                db.execute(
                    "ALTER TABLE empty_cleanups ADD COLUMN retained INTEGER NOT NULL DEFAULT 0"
                )
                db.execute(
                    "CREATE TABLE cleanup_subjects (key TEXT PRIMARY KEY, case_id TEXT UNIQUE NOT NULL,"
                    " session_key TEXT NOT NULL, operation_id TEXT NOT NULL, attempt INTEGER NOT NULL,"
                    " subject TEXT NOT NULL)"
                )
                for row in db.execute(
                    "SELECT session_key,operation_id,attempt,data,kind FROM operation_intents "
                    "WHERE kind IN ('cleanup','absent')"
                ):
                    self._remember_cleanup(
                        db, row[0], row[1], row[2], _stored_intent(row[3], row[4])
                    )
                db.execute("PRAGMA user_version=8")

    @property
    def database_identity(self) -> DatabaseIdentity:
        # An initialized store has opened and checked its database at least once.
        assert self._identity is not None
        return self._identity

    def admin_count(self, session_key: str, operation: str) -> dict[str, Any] | None:
        with self._db(read=True) as db:
            row = db.execute(
                "SELECT request_id,request_key,attempt,expires_ms,projection,settled FROM admin_counts "
                "WHERE key=? AND operation_id=?",
                (_session_key(session_key), operation),
            ).fetchone()
            return (
                None
                if row is None
                else {**dict(row), "projection": _stored_object(row["projection"])}
            )

    def pending_admin_counts(self) -> tuple[tuple[str, str], ...]:
        with self._db(read=True) as db:
            return tuple(
                (row[0], row[1])
                for row in db.execute(
                    "SELECT b.session_id,a.operation_id FROM admin_counts a JOIN bindings b USING(key) WHERE a.settled=0"
                )
            )

    def eligible_admin_count(self, session_key: str, binding: RootBinding, operation: str) -> bool:
        key = _session_key(session_key)
        with self._db(read=True) as db:
            self._bind(db, key, session_key, binding, create=False)
            return self._failed_count_settled(db, key, operation)

    @staticmethod
    def _failed_count_settled(db: sqlite3.Connection, key: str, operation: str) -> bool:
        return bool(
            db.execute(
                "SELECT 1 FROM receipts WHERE key=? AND operation_id=? AND kind='maintenance' "
                "AND status IN ('partial','failed') AND resources_settled=1 "
                "AND last_error IN ('workspace_unknown_owner','workspace_access_denied','workspace_owner_mismatch',"
                "'workspace_host_verification_failed','workspace_count_reconciled_access_denied')",
                (key, operation),
            ).fetchone()
        )

    def note_admin_observation(
        self,
        session_key: str,
        binding: RootBinding,
        operation: str,
        attempt: int,
        projection: dict[str, Any],
        *,
        terminal: MaintenanceResult | None = None,
    ) -> dict[str, Any]:
        key = _session_key(session_key)
        with self._lock(key), self._db() as db:
            self._bind(db, key, session_key, binding, create=False)
            row = db.execute(
                "SELECT projection,settled FROM admin_counts WHERE key=? AND operation_id=? AND attempt=?",
                (key, operation, attempt),
            ).fetchone()
            if row is None:
                raise WorkspaceConflict("workspace_maintenance_changed")
            old = _stored_object(row["projection"])
            if row["settled"] or (
                all(old.get(k) == v for k, v in projection.items()) and terminal is None
            ):
                return old
            current = {
                **projection,
                "admin_request_id": old["admin_request_id"],
                "version": old["version"] + 1,
            }
            if terminal is not None:
                error = projection.get("error_code")
                if not db.execute(
                    "UPDATE receipts SET status=?,last_error=?,first_error=coalesce(first_error,?),resources_settled=1 "
                    "WHERE key=? AND operation_id=? AND kind='maintenance' AND attempt=? AND status='running'",
                    (terminal, error, error, key, operation, attempt),
                ).rowcount:
                    raise WorkspaceConflict("workspace_maintenance_changed")
            db.execute(
                "UPDATE admin_counts SET projection=?,settled=? WHERE operation_id=?",
                (json.dumps(current), int(terminal is not None), operation),
            )
            return current

    @contextmanager
    def _db(self, *, read: bool = False, initial: bool = False) -> Iterator[sqlite3.Connection]:
        # Only first creation may create a file. A reopen must never turn a lost
        # database (including a disappearance between checking and opening) into
        # an empty, writable workspace ledger.
        timeout = self.timeout_seconds
        if initial and self._identity is not None:
            timeout = min(timeout, 0.2)
        mode = "rwc" if initial and self._identity is None else "rw"
        try:
            with (
                closing(
                    sqlite3.connect(f"{self._path.as_uri()}?mode={mode}", uri=True, timeout=timeout)
                ) as db,
                db,
            ):
                identity = _database_identity(self._path)
                if self._identity is not None and identity != self._identity:
                    raise WorkspaceConflict(
                        "workspace_state_unavailable", state_reason="identity_changed"
                    )
                self._identity = identity
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN" if read else "BEGIN IMMEDIATE")
                yield db
        except sqlite3.Error as exc:
            raise WorkspaceConflict(
                "workspace_state_unavailable",
                state_reason=_sqlite_failure(exc),
                database_identity=self._identity,
            ) from exc

    @contextmanager
    def _lock(self, key: str) -> Iterator[None]:
        lock = portalocker.Lock(
            self.directory / f"{key}.lock",
            mode="a+b",
            timeout=self.timeout_seconds,
            check_interval=min(0.05, self.timeout_seconds),
        )
        try:
            lock.acquire()
        except portalocker.exceptions.LockException as exc:
            raise WorkspaceConflict("workspace_busy") from exc
        except OSError as exc:
            raise WorkspaceConflict("workspace_state_unavailable") from exc
        try:
            yield
        finally:
            lock.release()

    @staticmethod
    def _bind(
        db: sqlite3.Connection, key: str, session_id: str, binding: RootBinding, *, create: bool
    ) -> None:
        row = db.execute(
            "SELECT session_id,volume,file_id FROM bindings WHERE key=?", (key,)
        ).fetchone()
        identity = (session_id, str(binding.volume), binding.file_id)
        if row is not None:
            if tuple(row) != identity:
                raise WorkspaceConflict("workspace_root_changed")
        elif create:
            db.execute("INSERT INTO bindings VALUES (?,?,?,?)", (key, *identity))

    @staticmethod
    def _receipt(db: sqlite3.Connection, key: str) -> Receipt | None:
        row = db.execute(
            "SELECT operation_id,kind,status,attempt,first_error,last_error FROM receipts WHERE key=?",
            (key,),
        ).fetchone()
        return Receipt(*row) if row is not None else None

    @classmethod
    def _admit_write(cls, db: sqlite3.Connection, key: str) -> None:
        if db.execute(
            "SELECT 1 FROM empty_cleanups WHERE key=? AND status!='logical_delete_failed'", (key,)
        ).fetchone():
            raise WorkspaceConflict("workspace_cleanup_recorded")
        receipt = cls._receipt(db, key)
        if receipt is None:
            return
        if receipt.kind == "cleanup":
            if receipt.status == "cancelled" and receipt.last_error in {
                "session_delete_failed",
                "session_delete_retained",
            }:
                return
            raise WorkspaceConflict("workspace_cleanup_recorded")
        if receipt.status == "running" or (
            receipt.status in {"partial", "failed"}
            and not db.execute(
                "SELECT resources_settled FROM receipts WHERE key=?", (key,)
            ).fetchone()[0]
        ):
            raise WorkspaceConflict("workspace_maintenance_pending")

    @staticmethod
    def _no_users(db: sqlite3.Connection, key: str) -> None:
        if db.execute("SELECT 1 FROM uses WHERE key=? LIMIT 1", (key,)).fetchone():
            raise WorkspaceConflict("workspace_in_use")

    @staticmethod
    def _no_unbounded_hosts(db: sqlite3.Connection) -> None:
        if db.execute("SELECT 1 FROM unbounded_host_uses LIMIT 1").fetchone():
            raise WorkspaceConflict("workspace_unbounded_host_in_use")

    def begin_host_use(self, operation_id: str, *, runtime_instance_id: str | None = None) -> None:
        """An unrestricted host process can touch even a workspace absent from its argv."""
        _identifier(operation_id)
        with self._db() as db:
            # Use the same BEGIN IMMEDIATE transaction as maintenance admission.
            # Completed/failed operations with no live mutation do not globally
            # block future host commands merely because one root remains unusable.
            if (
                db.execute("SELECT 1 FROM receipts WHERE status='running' LIMIT 1").fetchone()
                or db.execute(
                    "SELECT 1 FROM empty_cleanups WHERE status='running' LIMIT 1"
                ).fetchone()
            ):
                raise WorkspaceConflict("workspace_maintenance_in_progress")
            for row in db.execute(
                "SELECT cleanup_result FROM receipts WHERE kind='cleanup' AND status IN ('partial','failed')"
            ):
                if _stored_cleanup(row[0])["pending"]:
                    raise WorkspaceConflict("workspace_cleanup_unverified")
            # A retained disposition intent is independent evidence. A stale
            # or damaged false flag must not override it.
            if db.execute(
                "SELECT 1 FROM operation_intents WHERE kind IN ('cleanup','absent') LIMIT 1"
            ).fetchone():
                raise WorkspaceConflict("workspace_cleanup_unverified")
            if db.execute(
                "SELECT 1 FROM unbounded_host_uses WHERE operation_id=?", (operation_id,)
            ).fetchone():
                raise WorkspaceConflict("workspace_use_already_registered")
            db.execute(
                "INSERT INTO unbounded_host_uses (operation_id,state,runtime_instance_id) VALUES (?,'active',?)",
                (operation_id, runtime_instance_id),
            )

    def finish_host_use(self, operation_id: str, *, resource_state: ResourceState) -> None:
        _identifier(operation_id)
        if resource_state not in {"active", "unverified", "closed", "not_created"}:
            raise ValueError("invalid workspace resource state")
        with self._db() as db:
            if resource_state in {"closed", "not_created"}:
                db.execute("DELETE FROM unbounded_host_uses WHERE operation_id=?", (operation_id,))
            elif not db.execute(
                "UPDATE unbounded_host_uses SET state=? WHERE operation_id=?",
                (resource_state, operation_id),
            ).rowcount:
                raise WorkspaceConflict("workspace_use_missing")

    def unbounded_host_uses(self) -> tuple[WorkspaceUse, ...]:
        """Jobs requiring explicit resource reconciliation after a restart."""
        with self._db(read=True) as db:
            return tuple(
                WorkspaceUse(row[0], "host", (), row[1])
                for row in db.execute(
                    "SELECT operation_id,state FROM unbounded_host_uses ORDER BY operation_id"
                )
            )

    def reconcile_command_uses(self, records: Iterable[LifecycleRecord]) -> None:
        """Only discharge the old command's own recorded roots and global host ticket."""
        closed = [
            (record.operation_id, record.runtime_instance_id, record.scope)
            for record in records
            if record.kind == "command"
            and record.phase == "finished"
            and not record.reconciliation_required
            and (
                record.resource_state == "closed"
                or (
                    record.execution_result == "not_started"
                    and record.resource_state == "not_created"
                )
            )
        ]
        if not closed:
            return
        with self._db() as db:
            db.executemany(
                "DELETE FROM uses WHERE operation_id=? AND runtime_instance_id=? AND domain=?",
                closed,
            )
            db.executemany(
                "DELETE FROM unbounded_host_uses WHERE operation_id=? AND runtime_instance_id=?",
                [(operation, owner) for operation, owner, domain in closed if domain == "host"],
            )

    def snapshot(self, session_id: str, binding: RootBinding) -> WorkspaceSnapshot:
        key = _session_key(session_id)
        with self._db(read=True) as db:
            self._bind(db, key, session_id, binding, create=False)
            uses = tuple(
                WorkspaceUse(row[0], row[1], tuple(json.loads(row[2])), row[3])
                for row in db.execute(
                    "SELECT operation_id,domain,roots,state FROM uses WHERE key=? ORDER BY operation_id",
                    (key,),
                )
            )
            return WorkspaceSnapshot(session_id, binding, uses, self._receipt(db, key))

    @contextmanager
    def inspection(self, session_id: str, binding: RootBinding | None) -> Iterator[None]:
        """Check write admission without enrolling a root or registering a use."""
        key = _session_key(session_id)
        with self._lock(key):
            with self._db(read=True) as db:
                self._admit_write(db, key)
                if binding is not None:
                    self._bind(db, key, session_id, binding, create=False)
                elif db.execute("SELECT 1 FROM bindings WHERE key=?", (key,)).fetchone():
                    raise WorkspaceConflict("workspace_root_missing")
            yield

    def begin_use(
        self,
        session_id: str,
        binding: RootBinding,
        operation_id: str,
        *,
        domain: str,
        roots: Iterable[str],
        runtime_instance_id: str | None = None,
    ) -> None:
        key = _session_key(session_id)
        _identifier(operation_id)
        _identifier(domain)
        if isinstance(roots, str):
            raise ValueError("expected a collection of workspace-relative roots")
        locations = sorted({relative_location(root) for root in roots})
        if not locations or len(locations) > 128:
            raise ValueError("invalid workspace-relative roots")
        with self._lock(key), self._db() as db:
            self._bind(db, key, session_id, binding, create=True)
            self._admit_write(db, key)
            if db.execute(
                "SELECT 1 FROM uses WHERE key=? AND operation_id=?", (key, operation_id)
            ).fetchone():
                raise WorkspaceConflict("workspace_use_already_registered")
            db.execute(
                "INSERT INTO uses (key,operation_id,domain,roots,state,runtime_instance_id) "
                "VALUES (?,?,?,?, 'active',?)",
                (key, operation_id, domain, json.dumps(locations), runtime_instance_id),
            )

    def finish_use(
        self,
        session_id: str,
        binding: RootBinding,
        operation_id: str,
        *,
        resource_state: ResourceState,
    ) -> None:
        key = _session_key(session_id)
        _identifier(operation_id)
        if resource_state not in {"active", "unverified", "closed", "not_created"}:
            raise ValueError("invalid workspace resource state")
        with self._lock(key), self._db() as db:
            self._bind(db, key, session_id, binding, create=False)
            if resource_state in {"closed", "not_created"}:
                db.execute("DELETE FROM uses WHERE key=? AND operation_id=?", (key, operation_id))
            elif not db.execute(
                "UPDATE uses SET state=? WHERE key=? AND operation_id=?",
                (resource_state, key, operation_id),
            ).rowcount:
                raise WorkspaceConflict("workspace_use_missing")

    @contextmanager
    def materialization(self, session_id: str, binding: RootBinding) -> Iterator[None]:
        """Hold only through publication; never across a command/approval."""
        key = _session_key(session_id)
        with self._lock(key):
            with self._db() as db:
                self._bind(db, key, session_id, binding, create=True)
                self._admit_write(db, key)
                self._no_users(db, key)
            yield

    def begin_maintenance(
        self,
        session_id: str,
        binding: RootBinding,
        operation_id: str,
        *,
        kind: MaintenanceKind,
        count_runtime: str | None = None,
        public_count: bool = False,
        intent: tuple[str, dict[str, Any]] | None = None,
        admin_count: tuple[str, str, int, int] | None = None,
        expected_cleanup: CleanupRecord | None = None,
    ) -> Receipt:
        key = _session_key(session_id)
        _identifier(operation_id)
        if kind not in {"maintenance", "cleanup"} or (count_runtime and kind != "maintenance"):
            raise ValueError("invalid workspace maintenance kind")
        with self._lock(key), self._db() as db:
            self._no_unbounded_hosts(db)
            self._bind(db, key, session_id, binding, create=True)
            self._no_users(db, key)
            prior = self._receipt(db, key)
            if expected_cleanup is not None and (
                kind != "cleanup"
                or operation_id != expected_cleanup.operation_id
                or self._cleanup_record(db, key) != expected_cleanup
            ):
                raise WorkspaceConflict("workspace_maintenance_changed")
            if admin_count is not None:
                if (
                    kind != "maintenance"
                    or count_runtime
                    or intent
                    or not self._failed_count_settled(db, key, operation_id)
                ):
                    raise WorkspaceConflict("workspace_admin_ineligible")
                if db.execute(
                    "SELECT 1 FROM admin_counts WHERE operation_id=? OR (key=? AND request_key=?)",
                    (operation_id, key, admin_count[1]),
                ).fetchone():
                    raise WorkspaceConflict("workspace_admin_request_exists")
            if db.execute(
                "SELECT 1 FROM empty_cleanups WHERE key=? AND status!='logical_delete_failed'",
                (key,),
            ).fetchone():
                raise WorkspaceConflict("workspace_cleanup_recorded")
            first_error = None
            attempt = 1
            if prior:
                if prior.status == "running":
                    raise WorkspaceConflict("workspace_maintenance_in_progress")
                if db.execute(
                    "SELECT 1 FROM operation_intents WHERE session_key=?", (session_id,)
                ).fetchone():
                    raise WorkspaceConflict("workspace_cleanup_unverified")
                same = prior.operation_id == operation_id and prior.kind == kind
                previous_delete_aborted = prior.status == "cancelled" and prior.last_error in {
                    "session_delete_failed",
                    "session_delete_retained",
                }
                if (
                    prior.kind == "cleanup"
                    and not previous_delete_aborted
                    and (prior.status == "verified" or not same)
                ):
                    raise WorkspaceConflict("workspace_cleanup_recorded")
                if same and prior.status == "verified":
                    raise WorkspaceConflict("workspace_operation_completed")
                if same:
                    first_error = prior.first_error
                attempt = prior.attempt + 1
            db.execute(
                "INSERT OR REPLACE INTO receipts (key,operation_id,kind,status,attempt,first_error,last_error)"
                " VALUES (?,?,?,?,?,?,?)",
                (key, operation_id, kind, "running", attempt, first_error, None),
            )
            if count_runtime is not None:
                db.execute(
                    "INSERT INTO count_attempts (operation_id,key,attempt,runtime_id,public) VALUES (?,?,?,?,?)",
                    (operation_id, key, attempt, _identifier(count_runtime), int(public_count)),
                )
            if admin_count is not None:
                rid, request_key, expires_ms, version = admin_count
                db.execute(
                    "INSERT INTO admin_counts VALUES(?,?,?,?,?,?,?,0)",
                    (
                        operation_id,
                        key,
                        rid,
                        request_key,
                        attempt,
                        expires_ms,
                        json.dumps(
                            {
                                "admin_request_id": rid,
                                "status": "running",
                                "phase": "admin_prepared",
                                "version": version,
                            }
                        ),
                    ),
                )
            if intent is not None:
                self._new_intent(db, session_id, operation_id, attempt, *intent)
            return Receipt(operation_id, kind, "running", attempt, first_error, None)

    @staticmethod
    def _new_intent(
        db: sqlite3.Connection,
        session_key: str,
        op: str,
        attempt: int,
        kind: str,
        data: dict[str, Any],
    ) -> None:
        if kind not in {"read", "cleanup", "absent"}:
            raise ValueError("unexpected intent")
        encoded = json.dumps(data)
        if len(encoded) > MAX_INTENT_BYTES:
            raise WorkspaceConflict("workspace_maintenance_limit")
        db.execute(
            "INSERT OR REPLACE INTO operation_intents (session_key,operation_id,attempt,kind,data) "
            "VALUES (?,?,?,?,?)",
            (session_key, op, attempt, kind, encoded),
        )
        if kind in {"cleanup", "absent"}:
            WorkspaceStore._remember_cleanup(db, session_key, op, attempt, data)

    @staticmethod
    def _remember_cleanup(
        db: sqlite3.Connection, session_key: str, op: str, attempt: int, data: dict[str, Any]
    ) -> None:
        # Do not retain workers, selected file names or file content. The
        # original parent also binds a workspace that did not exist yet.
        if not isinstance(data, dict):
            raise WorkspaceConflict("workspace_state_unavailable")
        subject = {k: data.get(k) for k in ("session_id", "binding", "parent", "anchor_depth")}
        db.execute(
            "INSERT OR REPLACE INTO cleanup_subjects VALUES (?,?,?,?,?,?)",
            (
                _session_key(session_key),
                uuid.uuid4().hex,
                session_key,
                op,
                attempt,
                json.dumps(subject),
            ),
        )

    def pending_intents(self, session_key: str | None = None) -> tuple[WorkspaceIntent, ...]:
        with self._db(read=True) as db:
            query = "SELECT session_key,operation_id,attempt,kind,data,workers_restarted FROM operation_intents"
            rows = db.execute(
                query if session_key is None else query + " WHERE session_key=?",
                () if session_key is None else (session_key,),
            )
            return tuple(
                WorkspaceIntent(r[0], r[1], r[2], r[3], _stored_intent(r[4], r[3]), bool(r[5]))
                for r in rows
            )

    def update_intent(self, session_key: str, op: str, attempt: int, **facts: Any) -> None:
        with self._db() as db:
            where = (session_key, op, attempt)
            row = db.execute(
                "SELECT data,kind FROM operation_intents WHERE session_key=? AND operation_id=? AND attempt=?",
                where,
            ).fetchone()
            if row is None:
                raise WorkspaceConflict("workspace_maintenance_changed")
            data = _stored_intent(row[0], row[1])
            data.update(facts)
            db.execute(
                "UPDATE operation_intents SET data=? WHERE session_key=? AND operation_id=? AND attempt=?",
                (json.dumps(data), *where),
            )

    def mark_intent_dispatch(
        self, session_key: str, capability: str, op: str, runtime_id: str, worker: str
    ) -> None:
        with self._db() as db:
            row = db.execute(
                "SELECT operation_id,attempt,kind,data FROM operation_intents WHERE session_key=?",
                (session_key,),
            ).fetchone()
            if row is None:
                if (
                    capability == "count"
                    and db.execute(
                        "SELECT 1 FROM count_attempts WHERE key=? AND operation_id=? AND runtime_id=? AND worker_id=?",
                        (_session_key(session_key), op, runtime_id, worker),
                    ).fetchone()
                ):
                    return
                raise WorkspaceConflict("workspace_maintenance_changed")
            prior, attempt, kind, raw = row
            receipt = self._receipt(db, _session_key(session_key))
            if not receipt or (receipt.operation_id, receipt.attempt, receipt.status) != (
                prior,
                attempt,
                "running",
            ):
                raise WorkspaceConflict("workspace_maintenance_changed")
            data = _stored_intent(raw, kind)
            allowed = (
                kind == "read"
                and prior == op
                and capability == "read"
                and data["runtime_id"] == runtime_id
            )
            if (
                kind == "cleanup"
                and data.get("phase") == "grant"
                and capability in {"count", "delete"}
            ):
                seed = json.dumps((session_key, prior, str(attempt)), separators=(",", ":"))
                allowed = (
                    op == f"clean_{hashlib.sha256(seed.encode()).hexdigest()[:32]}_{capability}"
                )
            if not allowed or op in data.get("workers", {}):
                raise WorkspaceConflict("workspace_maintenance_changed")
            data.setdefault("workers", {})[op] = [_identifier(runtime_id), _identifier(worker)]
            db.execute(
                "UPDATE operation_intents SET data=?,boot_observation=NULL,workers_restarted=0 WHERE session_key=?",
                (json.dumps(data), session_key),
            )

    def mark_count_dispatch(
        self, session_key: str, binding: RootBinding, operation: str, runtime_id: str, worker: str
    ) -> None:
        key = _session_key(session_key)
        with self._lock(key), self._db() as db:
            self._bind(db, key, session_key, binding, create=False)
            receipt = self._receipt(db, key)
            if receipt and receipt.kind == "cleanup" and receipt.status == "running":
                # Cleanup has a distinct authorization and journal for its count substep.
                seed = json.dumps(
                    (session_key, receipt.operation_id, str(receipt.attempt)), separators=(",", ":")
                )
                if operation == f"clean_{hashlib.sha256(seed.encode()).hexdigest()[:32]}_count":
                    return
            if (
                receipt is None
                or receipt.kind != "maintenance"
                or receipt.status != "running"
                or receipt.operation_id != operation
                or not db.execute(
                    "UPDATE count_attempts SET worker_id=?,boot_observation=NULL,workers_restarted=0 WHERE key=? AND operation_id=? AND attempt=?"
                    " AND runtime_id=? AND worker_id IS NULL AND projection IS NULL",
                    (_identifier(worker), key, operation, receipt.attempt, runtime_id),
                ).rowcount
            ):
                raise WorkspaceConflict("workspace_maintenance_changed")

    def count_attempts(self, operation: str | None = None) -> tuple[CountAttempt, ...]:
        with self._db(read=True) as db:
            query = (
                "SELECT b.session_id,b.volume,b.file_id,c.operation_id,c.attempt,c.runtime_id,"
                "c.worker_id,c.public,c.projection,c.workers_restarted FROM count_attempts c JOIN bindings b USING(key)"
            )
            rows = db.execute(
                query if operation is None else query + " WHERE c.operation_id=?",
                () if operation is None else (operation,),
            )
            return tuple(
                CountAttempt(
                    row[0],
                    RootBinding(int(row[1]), row[2]),
                    row[3],
                    row[4],
                    row[5],
                    row[6],
                    bool(row[7]),
                    _stored_object(row[8]) if row[8] is not None else None,
                    bool(row[9]),
                )
                for row in rows
            )

    def acknowledge_count(self, operation: str) -> None:
        with self._db() as db:
            db.execute(
                "DELETE FROM count_attempts WHERE operation_id=? AND projection IS NOT NULL",
                (operation,),
            )

    def _running_cleanup(
        self, db: sqlite3.Connection, session_key: str, binding: RootBinding, receipt: Receipt
    ) -> str:
        key = _session_key(session_key)
        self._no_unbounded_hosts(db)
        self._no_users(db, key)
        self._bind(db, key, session_key, binding, create=False)
        actual = self._receipt(db, key)
        if (
            actual is None
            or actual.kind != "cleanup"
            or actual.status != "running"
            or receipt.kind != actual.kind
            or receipt.status != actual.status
            or receipt.operation_id != actual.operation_id
            or receipt.attempt != actual.attempt
        ):
            raise WorkspaceConflict("workspace_maintenance_changed")
        return key

    def validate_running_cleanup(
        self, session_key: str, binding: RootBinding, receipt: Receipt
    ) -> None:
        with self._lock(_session_key(session_key)), self._db(read=True) as db:
            self._running_cleanup(db, session_key, binding, receipt)

    def note_cleanup_grant(
        self,
        session_key: str,
        binding: RootBinding,
        receipt: Receipt,
        *,
        error: str,
        cleanup: CleanupObservation,
    ) -> None:
        """Keep the original physical outcome before starting or reconciling a worker."""
        with self._lock(_session_key(session_key)), self._db() as db:
            key = self._running_cleanup(db, session_key, binding, receipt)
            db.execute(
                "UPDATE receipts SET first_error=coalesce(first_error,?),last_error=?,cleanup_result=?"
                " WHERE key=?",
                (_identifier(error), error, cleanup.encode(), key),
            )

    def finish_maintenance(
        self,
        session_id: str,
        binding: RootBinding,
        operation_id: str,
        *,
        attempt: int,
        status: MaintenanceResult,
        error: str | None = None,
        cleanup: CleanupObservation | None = None,
        count_projection: dict[str, str] | None = None,
        resources_settled: bool = False,
        settle_pending_cleanup: bool = False,
        expected_intent: WorkspaceIntent | None = None,
    ) -> None:
        """Reconciliation may settle an interrupted attempt only after checking actual resources."""
        key = _session_key(session_id)
        _identifier(operation_id)
        if status not in {"verified", "partial", "failed", "cancelled"} or attempt < 1:
            raise ValueError("invalid workspace maintenance outcome")
        if error is not None:
            _identifier(error)
        if status in {"partial", "failed"} and not error:
            raise ValueError("incomplete maintenance requires a bounded error code")
        with self._lock(key), self._db() as db:
            self._bind(db, key, session_id, binding, create=False)
            if expected_intent is not None:
                saved = db.execute(
                    "SELECT data FROM operation_intents WHERE session_key=? AND operation_id=? AND attempt=? AND kind=?",
                    (session_id, operation_id, attempt, expected_intent.kind),
                ).fetchone()
                if (
                    not saved
                    or _stored_intent(saved[0], expected_intent.kind) != expected_intent.data
                ):
                    raise WorkspaceConflict("workspace_maintenance_changed")
            facts = cleanup.encode() if cleanup is not None else None
            eligible = "status='running'"
            if settle_pending_cleanup:
                prior = db.execute(
                    "SELECT cleanup_result FROM receipts WHERE key=? AND kind='cleanup' AND status IN ('failed','partial') "
                    "AND operation_id=? AND attempt=?",
                    (key, operation_id, attempt),
                ).fetchone()
                if prior and prior[0] is not None and _stored_cleanup(prior[0])["pending"]:
                    eligible = "status IN ('partial','failed')"
            if not db.execute(
                "UPDATE receipts SET status=?,first_error=coalesce(first_error,?),last_error=?,cleanup_result=?,resources_settled=?"
                f" WHERE key=? AND operation_id=? AND attempt=? AND {eligible}",
                (status, error, error, facts, int(resources_settled), key, operation_id, attempt),
            ).rowcount:
                raise WorkspaceConflict("workspace_maintenance_changed")
            if cleanup is None or not cleanup.pending:
                db.execute(
                    "DELETE FROM operation_intents WHERE session_key=? AND operation_id=? AND attempt=?",
                    (session_id, operation_id, attempt),
                )
            if status in {"verified", "cancelled"}:
                db.execute("DELETE FROM cleanup_subjects WHERE key=?", (key,))
            if count_projection is not None:
                if not db.execute(
                    "UPDATE count_attempts SET projection=? WHERE operation_id=? AND key=? AND attempt=?"
                    " AND projection IS NULL",
                    (json.dumps(count_projection), operation_id, key, attempt),
                ).rowcount:
                    raise WorkspaceConflict("workspace_maintenance_changed")
                db.execute(
                    "DELETE FROM count_attempts WHERE operation_id=? AND public=0", (operation_id,)
                )

    def begin_absent_cleanup(
        self,
        session_id: str,
        operation_id: str,
        confirm_absent: Callable[[], None],
        *,
        intent: dict[str, Any] | None = None,
    ) -> None:
        key = _session_key(session_id)
        _identifier(operation_id)
        with self._lock(key):
            confirm_absent()
            with self._db() as db:
                self._no_unbounded_hosts(db)
                self._no_users(db, key)
                self._admit_write(db, key)
                if db.execute("SELECT 1 FROM bindings WHERE key=?", (key,)).fetchone():
                    raise WorkspaceConflict("workspace_root_missing")
                db.execute(
                    "INSERT OR REPLACE INTO empty_cleanups (key,operation_id,status) VALUES (?,?,'running')",
                    (key, operation_id),
                )
                if intent is not None:
                    self._new_intent(db, session_id, operation_id, 1, "absent", intent)

    def finish_absent_cleanup(
        self,
        session_id: str,
        operation_id: str,
        *,
        outcome: Literal[
            "absent", "unverified", "logical_delete_failed", "logical_delete_unconfirmed"
        ],
    ) -> None:
        key = _session_key(session_id)
        with self._lock(key), self._db() as db:
            if not db.execute(
                "UPDATE empty_cleanups SET status=? WHERE key=? AND operation_id=? AND status='running'",
                (outcome, key, operation_id),
            ).rowcount:
                raise WorkspaceConflict("workspace_maintenance_changed")
            db.execute(
                "DELETE FROM operation_intents WHERE session_key=? AND operation_id=? AND kind='absent'",
                (session_id, operation_id),
            )
            if outcome in {"absent", "logical_delete_failed"}:
                db.execute("DELETE FROM cleanup_subjects WHERE key=?", (key,))

    def cleanup_status(self, session_id: str) -> dict[str, object] | None:
        """Read by the original logical key even after the directory and session are gone."""
        key = _session_key(session_id)
        with self._db(read=True) as db:
            row = db.execute(
                "SELECT status,first_error,last_error,cleanup_result,resources_settled FROM receipts "
                "WHERE key=? AND kind='cleanup'",
                (key,),
            ).fetchone()
            if row is not None:
                facts = (
                    _stored_cleanup(row["cleanup_result"])
                    if row["cleanup_result"] is not None
                    else {}
                )
                status = facts.get("outcome", row["status"])
                result = {
                    "status": status,
                    "error": None if status == "retained" else row["last_error"],
                    "removed_count": facts.get("removed_count"),
                    "native_error": facts.get("native_error"),
                    "pending_object": facts.get("pending", False),
                    "reconciliation_required": status in {"running", "partial", "failed"},
                }
                if facts.get("grant_status"):
                    result.update(
                        grant_status=facts["grant_status"],
                        grant_error=facts.get("grant_error"),
                        first_error=row["first_error"],
                        first_native_error=facts.get("first_native_error"),
                    )
                if row["resources_settled"]:
                    result["resources_settled"] = True
                return result
            row = db.execute(
                "SELECT status,retained FROM empty_cleanups WHERE key=?", (key,)
            ).fetchone()
            if row is None:
                return None
            status = "retained" if row[1] else row[0]
            return {
                "status": status,
                "error": {
                    "logical_delete_failed": "session_delete_failed",
                    "logical_delete_unconfirmed": "session_delete_unconfirmed",
                    "unverified": "workspace_root_changed",
                }.get(status),
                "removed_count": 0,
                "native_error": None,
                "pending_object": False,
                "reconciliation_required": status
                in {"running", "unverified", "logical_delete_unconfirmed"},
            }

    def cleanup_observation(
        self, session_id: str, operation: str, attempt: int
    ) -> tuple[CleanupObservation | None, str | None]:
        with self._db(read=True) as db:
            row = db.execute(
                "SELECT cleanup_result,last_error FROM receipts WHERE key=? AND kind='cleanup' "
                "AND operation_id=? AND attempt=?",
                (_session_key(session_id), operation, attempt),
            ).fetchone()
            if not row:
                raise WorkspaceConflict("workspace_maintenance_changed")
            return (
                CleanupObservation(**_stored_cleanup(row[0])) if row[0] is not None else None,
                row[1],
            )

    def pending_cleanups(self) -> tuple[WorkspaceSnapshot, ...]:
        """Receipts survive deletion of the session transcript; rebind before any cleanup."""
        with self._db(read=True) as db:
            rows = db.execute(
                "SELECT b.session_id,b.volume,b.file_id,r.operation_id,r.kind,r.status,"
                " r.attempt,r.first_error,r.last_error FROM bindings b JOIN receipts r USING(key)"
                " WHERE r.kind='cleanup' AND r.status!='verified'"
                " AND NOT (r.status='cancelled' AND r.last_error IN ('session_delete_failed','session_delete_retained')) ORDER BY b.key"
            )
            return tuple(
                WorkspaceSnapshot(row[0], RootBinding(int(row[1]), row[2]), (), Receipt(*row[3:]))
                for row in rows
            )

    @staticmethod
    def _cleanup_record(db: sqlite3.Connection, key: str) -> CleanupRecord | None:
        row = db.execute(
            "SELECT b.session_id,b.volume,b.file_id,r.operation_id,r.attempt,r.status,r.last_error,"
            "r.cleanup_result,r.resources_settled FROM receipts r JOIN bindings b USING(key) "
            "WHERE r.key=? AND r.kind='cleanup' AND r.status IN ('running','partial','failed')",
            (key,),
        ).fetchone()
        if row:
            scope, volume, file_id, op, attempt, status, error, raw, settled = row
            binding = RootBinding(int(volume), file_id)
            facts = _stored_cleanup(raw) if raw is not None else {}
            removed = facts.get("removed_count")
        else:
            row = db.execute(
                "SELECT operation_id,status FROM empty_cleanups WHERE key=? "
                "AND status IN ('running','logical_delete_unconfirmed','unverified')",
                (key,),
            ).fetchone()
            if not row:
                return None
            op, status = row
            scope, attempt, binding, facts, removed = op.removeprefix("delete:"), 1, None, {}, 0
            error = {
                "logical_delete_unconfirmed": "session_delete_unconfirmed",
                "unverified": "workspace_root_changed",
            }.get(status)
            settled = status != "running"
        if not re.fullmatch(r"session-[a-f0-9]{64}", scope) or _session_key(scope) != key:
            raise WorkspaceConflict("workspace_scope_mismatch")
        origin = db.execute(
            "SELECT case_id,subject FROM cleanup_subjects WHERE key=? AND session_key=? "
            "AND operation_id=? AND attempt=?",
            (key, scope, op, attempt),
        ).fetchone()
        # v7 discarded the intent on settlement. The protected binding and
        # attempt still identify a retained session supplied by the host.
        case_id = (
            origin[0]
            if origin
            else hashlib.sha256(json.dumps((scope, op, attempt)).encode()).hexdigest()[:32]
        )
        pending = bool(
            facts.get("pending")
            or db.execute(
                "SELECT 1 FROM operation_intents WHERE session_key=?", (scope,)
            ).fetchone()
        )
        # A completed synchronous cleanup without a pending disposition
        # retains no worker. Older writers did not set resources_settled on
        # this path; a running or unverified grant must still be reconciled.
        if (
            origin
            and status in {"failed", "partial"}
            and not pending
            and facts.get("outcome") in {"failed", "partial"}
            and facts.get("grant_status") not in {"requested", "unverified"}
        ):
            settled = True
        subject = _stored_object(origin[1]) if origin else None
        if subject is not None:
            _check_subject(subject)
        return CleanupRecord(
            scope,
            op,
            attempt,
            case_id,
            subject,
            binding,
            status,
            error,
            pending,
            removed,
            bool(settled),
        )

    def unresolved_cleanups(self) -> tuple[CleanupRecord, ...]:
        with self._db(read=True) as db:
            return tuple(
                item
                for (key,) in db.execute(
                    "SELECT key FROM receipts WHERE kind='cleanup' AND status IN ('running','partial','failed') "
                    "UNION SELECT key FROM empty_cleanups WHERE status IN ('running','logical_delete_unconfirmed','unverified')"
                )
                if (item := self._cleanup_record(db, key)) is not None
            )

    def settle_logical_delete(self, record: CleanupRecord, *, retain: bool) -> None:
        """Resolve a pinned original, after its session writer and cleanup owner are held."""
        key = _session_key(record.session_key)
        with self._lock(key), self._db() as db:
            self._no_unbounded_hosts(db)
            self._no_users(db, key)
            if (
                self._cleanup_record(db, key) != record
                or record.pending
                or not record.settled
                or record.error != "session_delete_unconfirmed"
                or record.removed != 0
            ):
                raise WorkspaceConflict("workspace_maintenance_changed")
            if record.binding is None:
                if db.execute("SELECT 1 FROM bindings WHERE key=?", (key,)).fetchone():
                    raise WorkspaceConflict("workspace_root_changed")
                db.execute(
                    "UPDATE empty_cleanups SET status=?,retained=? WHERE key=?",
                    ("logical_delete_failed" if retain else "absent", int(retain), key),
                )
            elif retain:
                db.execute(
                    "UPDATE receipts SET status='cancelled',last_error='session_delete_retained',"
                    "cleanup_result=? WHERE key=?",
                    (CleanupObservation("retained", 0).encode(), key),
                )
            else:
                raise WorkspaceConflict("workspace_maintenance_changed")
            db.execute("DELETE FROM cleanup_subjects WHERE key=?", (key,))
