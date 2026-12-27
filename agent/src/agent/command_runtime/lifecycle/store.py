"""Durable, bounded ownership journal. Never persist a command, environment or credential."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import threading
import time
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Literal

import portalocker

from .boot import MAX_BOOT_OBSERVATION_LENGTH, capture_boot_observation, compare_boot_observations
from .windows import protect_directory, uptime_ms

Phase = Literal["queued", "preparing", "starting", "running", "reconciling", "stopping", "finished"]
ResourceState = Literal["not_created", "active", "closed", "unverified"]
ExecutionResult = Literal["not_started", "unknown", "exited"]
StartDisposition = Literal[
    "not_submitted", "may_have_started", "acknowledged", "rejected_before_start", "legacy_unknown"
]
MAX_RECORDS = 512
BootRelation = Literal["same", "changed", "unknown"]
MAX_BYTES = 2 * 1024 * 1024


def _digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class LifecycleUnavailable(RuntimeError):
    pass


@dataclass
class LifecycleRecord:
    operation_id: str
    runtime_instance_id: str
    kind: Literal["command", "prepare", "setup"] = "command"
    scope: Literal["sandbox", "host"] = "sandbox"
    parent_operation_id: str | None = None
    executor_instance_id: str | None = None
    session_id: str = ""
    run_id: str = ""
    tool_call_id: str = ""
    phase: Phase = "queued"
    execution_result: ExecutionResult = "not_started"
    resource_state: ResourceState = "not_created"
    resource_evidence: str = "not_submitted"
    reconciliation_required: bool = False
    stop_reason: str | None = None
    exit_code: int | None = None
    first_failure: str | None = None
    failures: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    uptime_ms: int | None = field(default_factory=uptime_ms)
    version: int = 1
    start_disposition: StartDisposition = "not_submitted"
    dispatch_sealed: bool = False
    # May be a later observation of an old unresolved record, not its creation epoch.
    boot_observation: str | None = None

    def public(self) -> dict[str, Any]:
        value = asdict(self)
        # Boot observations are host evidence, not a user action token.
        value.pop("uptime_ms", None)
        value.pop("boot_observation")
        return value


_V2_FIELDS = frozenset(f.name for f in fields(LifecycleRecord))
_V1_FIELDS = _V2_FIELDS - {"start_disposition", "dispatch_sealed", "boot_observation"}


def _settled(record: LifecycleRecord) -> bool:
    return (
        record.phase == "finished"
        and record.resource_state in {"closed", "not_created"}
        and not record.reconciliation_required
    )


class LifecycleStore:
    def __init__(self, runtime_instance_id: str, directory: Path | None = None) -> None:
        self.runtime_instance_id = runtime_instance_id
        self.directory = directory
        self._lock = threading.RLock()
        self._closed = False
        self._records: dict[str, LifecycleRecord] = {}
        self._recoveries: list[dict[str, Any]] = []
        self._owner: portalocker.Lock | None = None
        self.error: str | None = None
        self._boot: str | None = None
        self._boot_relations: dict[str, BootRelation] = {}
        if directory is None:
            return
        try:
            protect_directory(directory)
            self._owner = portalocker.Lock(
                directory / "owner.lock",
                mode="a+b",
                timeout=0,
                flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
            )
            self._owner.acquire()
            self._boot = capture_boot_observation()
            if self._boot is not None:
                self._boot_relations[self._boot] = "same"
            self._load()
        except portalocker.exceptions.LockException:
            self.error = "lifecycle_owner_active"
            self._owner = None
        except LifecycleUnavailable:
            # A failed migration/write keeps the last durable journal intact.
            self.error = "lifecycle_write_failed"
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            self.error = "lifecycle_state_unavailable"

    def require_available(self) -> None:
        if self._closed:
            raise LifecycleUnavailable("lifecycle_owner_closed")
        if self.error:
            raise LifecycleUnavailable(self.error)

    def recoveries(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._recoveries)

    def save_recoveries(self, recoveries: list[dict[str, Any]]) -> None:
        with self._lock:
            self.require_available()
            self._commit(self._records, copy.deepcopy(recoveries[-64:]))

    def begin(self, operation_id: str, **fields: Any) -> LifecycleRecord:
        with self._lock:
            self.require_available()
            if operation_id in self._records:
                raise LifecycleUnavailable("operation_already_registered")
            records = self._records.copy()
            self._prune(records)
            if len(records) >= MAX_RECORDS:
                raise LifecycleUnavailable("lifecycle_capacity_exhausted")
            record = LifecycleRecord(
                operation_id, self.runtime_instance_id, boot_observation=self._boot, **fields
            )
            self._validate(record)
            parent = records.get(record.parent_operation_id or "")
            if parent is not None and (
                parent.dispatch_sealed or parent.runtime_instance_id != self.runtime_instance_id
            ):
                raise LifecycleUnavailable("operation_dispatch_sealed")
            records[operation_id] = record
            self._commit(records, self._recoveries)
            return copy.deepcopy(record)

    def boot_status(self, record: LifecycleRecord) -> BootRelation:
        """Export only the comparison of previously captured observations."""
        return self._boot_relations.get(record.boot_observation or "", "unknown")

    def get(self, operation_id: str) -> LifecycleRecord | None:
        with self._lock:
            return copy.deepcopy(self._records.get(operation_id))

    def records(self, *, scope: str | None = None) -> tuple[LifecycleRecord, ...]:
        with self._lock:
            return tuple(
                copy.deepcopy(r)
                for r in self._records.values()
                if scope is None or r.scope == scope
            )

    def change(
        self, operation_id: str, *, failure: str | None = None, **changes: Any
    ) -> LifecycleRecord:
        with self._lock:
            self.require_available()
            old = self._records[operation_id]
            record = copy.deepcopy(old)
            if old.dispatch_sealed and (
                changes.get("dispatch_sealed") is False
                or changes.get("start_disposition") == "may_have_started"
            ):
                raise LifecycleUnavailable("operation_dispatch_sealed")
            for key, value in changes.items():
                if key not in {
                    "phase",
                    "execution_result",
                    "resource_state",
                    "resource_evidence",
                    "reconciliation_required",
                    "stop_reason",
                    "exit_code",
                    "executor_instance_id",
                    "start_disposition",
                    "dispatch_sealed",
                }:
                    raise ValueError(f"immutable lifecycle field: {key}")
                setattr(record, key, value)
            if (
                old.start_disposition in {"acknowledged", "rejected_before_start"}
                and record.start_disposition != old.start_disposition
            ):
                raise LifecycleUnavailable("conflicting_start_disposition")
            # A delayed caller or transport shutdown cannot reverse an observed closure.
            if _settled(old) and (old.resource_state == "closed" or old.dispatch_sealed):
                record.phase = old.phase
                record.resource_state = old.resource_state
                record.resource_evidence = old.resource_evidence
                record.reconciliation_required = False
            if old.execution_result == "exited":
                record.execution_result = old.execution_result
                record.exit_code = old.exit_code
            elif (
                old.start_disposition == "acknowledged" and record.execution_result == "not_started"
            ):
                record.execution_result = old.execution_result
            if failure is not None:
                if (
                    not failure
                    or len(failure) > 100
                    or not all(c.isalnum() or c == "_" for c in failure)
                ):
                    raise ValueError("failure must be a bounded diagnostic code")
                record.first_failure = record.first_failure or failure
                if failure not in record.failures:
                    record.failures = [*record.failures[-7:], failure]
            if record == old:
                return copy.deepcopy(old)
            record.version += 1
            record.updated_at = time.time()
            self._validate(record)
            records = {**self._records, operation_id: record}
            self._converge(records, record.parent_operation_id or operation_id)
            self._commit(records, self._recoveries)
            return copy.deepcopy(records[operation_id])

    def reopen_unstarted(self, operation_id: str) -> LifecycleRecord:
        """Continue the same authorized caller after an established pre-start failure."""
        with self._lock:
            self.require_available()
            record = self._records[operation_id]
            if (
                record.runtime_instance_id != self.runtime_instance_id
                or record.kind != "command"
                or not record.dispatch_sealed
                or not _settled(record)
                or record.execution_result != "not_started"
                or record.start_disposition not in {"not_submitted", "rejected_before_start"}
                or record.stop_reason is not None
                or any(
                    not _settled(child)
                    for child in self._records.values()
                    if child.parent_operation_id == operation_id
                )
            ):
                raise LifecycleUnavailable("operation_not_retryable")
            reopened = replace(
                record,
                phase="preparing",
                start_disposition="not_submitted",
                dispatch_sealed=False,
                resource_state="not_created",
                resource_evidence="not_submitted",
                executor_instance_id=None,
                version=record.version + 1,
                updated_at=time.time(),
            )
            self._commit({**self._records, operation_id: reopened}, self._recoveries)
            return copy.deepcopy(reopened)

    def blockers(self, *, maintenance: bool = False) -> tuple[LifecycleRecord, ...]:
        return tuple(
            r
            for r in self.records(scope="sandbox")
            if r.reconciliation_required
            or (maintenance and r.resource_state in {"active", "unverified"})
        )

    def all_settled(self) -> bool:
        """Include both sandbox and host operations, even without live process handles."""
        with self._lock:
            return (
                not self._closed
                and not self.error
                and all(_settled(record) for record in self._records.values())
            )

    @staticmethod
    def _converge(records: dict[str, LifecycleRecord], operation_id: str) -> None:
        parent = records.get(operation_id)
        if (
            parent is None
            or parent.kind != "command"
            or not parent.dispatch_sealed
            or parent.execution_result != "not_started"
            or parent.start_disposition not in {"not_submitted", "rejected_before_start"}
        ):
            return
        children = [r for r in records.values() if r.parent_operation_id == operation_id]
        if any(not _settled(child) for child in children):
            state: ResourceState = "unverified"
            evidence, pending = "preparation_children_pending", True
        elif _settled(parent) and (not children or parent.resource_state == "closed"):
            return
        elif children:
            state, evidence, pending = "closed", "preparation_children_closed", False
        else:
            state, pending = "not_created", False
            evidence = (
                "explicit_start_rejection"
                if parent.start_disposition == "rejected_before_start"
                else "not_submitted"
            )
        if (parent.resource_state, parent.resource_evidence, parent.reconciliation_required) == (
            state,
            evidence,
            pending,
        ) and (pending or parent.phase == "finished"):
            return
        records[operation_id] = replace(
            parent,
            phase=parent.phase if pending else "finished",
            resource_state=state,
            resource_evidence=evidence,
            reconciliation_required=pending,
            version=parent.version + 1,
            updated_at=time.time(),
        )

    @staticmethod
    def _prune(records: dict[str, LifecycleRecord]) -> None:
        # A finished child can still be the proof needed to retire its parent.
        protect_children_of = {
            r.operation_id
            for r in records.values()
            if r.kind == "command" and not (_settled(r) and r.dispatch_sealed)
        }
        protect_children_of.update(
            child.parent_operation_id
            for child in records.values()
            if child.parent_operation_id is not None and not _settled(child)
        )
        protected_parents = {
            r.parent_operation_id
            for r in records.values()
            if r.parent_operation_id in protect_children_of
        }
        completed = [
            r
            for r in records.values()
            if _settled(r)
            and r.parent_operation_id not in protect_children_of
            and r.operation_id not in protected_parents
        ]
        for record in sorted(completed, key=lambda r: r.updated_at)[:-128]:
            del records[record.operation_id]

    def _load(self) -> None:
        assert self.directory is not None
        path = self.directory / "state.json"
        if not path.exists():
            return
        if path.is_symlink() or path.is_junction() or path.stat().st_size > MAX_BYTES:
            raise ValueError("invalid lifecycle storage")
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("payloadSha256") != _digest(
            {"records": data.get("records"), "recoveries": data.get("recoveries", [])}
        ):
            raise ValueError("lifecycle checksum mismatch")
        schema = data.get("schemaVersion")
        if (
            type(schema) is not int
            or schema not in {1, 2}
            or not isinstance(data.get("records"), list)
            or len(data["records"]) > MAX_RECORDS
        ):
            raise ValueError("invalid lifecycle schema")
        recoveries = data.get("recoveries", [])
        if not isinstance(recoveries, list) or len(recoveries) > 64:
            raise ValueError("invalid recovery history")
        for recovery in recoveries:
            if (
                not isinstance(recovery, dict)
                or not isinstance(recovery.get("recovery_id"), str)
                or type(recovery.get("version")) is not int
                or recovery["version"] < 1
                or not isinstance(recovery.get("request_keys"), list)
                or len(recovery["request_keys"]) > 128
                or any(
                    not isinstance(key, str) or not key or len(key) > 128
                    for key in recovery["request_keys"]
                )
                or not isinstance(recovery.get("phase"), str)
                or recovery["phase"]
                not in {"reconciling", "stopping", "repairing", "verifying", "finished"}
                or (
                    recovery.get("result") is not None
                    and recovery.get("result")
                    not in {"succeeded", "blocked", "failed", "cancelled", "interrupted"}
                )
            ):
                raise ValueError("invalid recovery record")
        records: dict[str, LifecycleRecord] = {}
        for raw in data["records"]:
            if not isinstance(raw, dict) or raw.keys() != (
                _V1_FIELDS if schema == 1 else _V2_FIELDS
            ):
                raise ValueError("incomplete lifecycle record")
            record = LifecycleRecord(**raw)
            if schema == 1:
                # All supported v1 writers persist the executor before process/start.
                # This establishes only the parent's dispatch, never a helper's closure.
                record.start_disposition = (
                    "not_submitted"
                    if record.kind == "command"
                    and record.execution_result == "not_started"
                    and record.executor_instance_id is None
                    else "legacy_unknown"
                )
            self._validate(record)
            if (
                schema == 1
                and record.resource_evidence == "system_restarted"
                and record.resource_state == "closed"
                and _settled(record)
            ):
                # The v1 writer already established closure on this machine.
                # Keep its provenance distinct from closure established by a v2 capsule.
                record.resource_evidence = "legacy_system_restarted"
            if record.operation_id in records:
                raise ValueError("invalid operation identity")
            if (
                self._boot is not None
                and record.boot_observation is not None
                and record.boot_observation not in self._boot_relations
            ):
                self._boot_relations[record.boot_observation] = compare_boot_observations(
                    record.boot_observation, self._boot
                )
            relation = self.boot_status(record)
            if record.resource_evidence == "system_restarted" and relation != "changed":
                # A v2 machine-bound release needs its corresponding proof on reload.
                record.resource_state = "unverified"
                record.resource_evidence = "system_restart_unconfirmed_here"
                record.reconciliation_required = True
                record.version += 1
                record.updated_at = time.time()
            if record.runtime_instance_id != self.runtime_instance_id:
                before = copy.copy(record)
                record.dispatch_sealed = True
                if (
                    record.resource_state in {"active", "unverified"}
                    or record.reconciliation_required
                ):
                    if relation == "changed":
                        record.resource_state, record.resource_evidence = (
                            "closed",
                            "system_restarted",
                        )
                        record.reconciliation_required = False
                    else:
                        record.resource_state = "unverified"
                        record.reconciliation_required = True
                    record.phase = "finished"
                elif record.resource_state in {"not_created", "closed"}:
                    record.phase = "finished"
                if record != before:
                    record.version += 1
                    record.updated_at = time.time()
            if record.boot_observation is None:
                # The current boot now bounds how late this operation could have started.
                # Never replace an existing but undecipherable/different-machine witness.
                record.boot_observation = self._boot
            records[record.operation_id] = record
        for record in records.values():
            parent = records.get(record.parent_operation_id or "")
            if parent is not None and (
                record.kind != "prepare"
                or parent.kind != "command"
                or record.runtime_instance_id != parent.runtime_instance_id
                or record.scope != parent.scope
            ):
                raise ValueError("invalid lifecycle parent")
        for operation_id in records:
            self._converge(records, operation_id)
        self._commit(records, recoveries)

    @staticmethod
    def _validate(record: LifecycleRecord) -> None:
        if (
            any(
                not isinstance(value, str) or len(value) > 256
                for value in (
                    record.operation_id,
                    record.runtime_instance_id,
                    record.session_id,
                    record.run_id,
                    record.tool_call_id,
                    record.resource_evidence,
                )
            )
            or not record.operation_id
            or not record.runtime_instance_id
            or any(
                value is not None and (not isinstance(value, str) or len(value) > 256)
                for value in (
                    record.parent_operation_id,
                    record.executor_instance_id,
                    record.stop_reason,
                )
            )
        ):
            raise ValueError("invalid lifecycle identity")
        if (
            record.kind not in {"command", "prepare", "setup"}
            or record.scope not in {"sandbox", "host"}
            or record.phase
            not in {
                "queued",
                "preparing",
                "starting",
                "running",
                "reconciling",
                "stopping",
                "finished",
            }
            or record.execution_result not in {"not_started", "unknown", "exited"}
            or record.resource_state not in {"not_created", "active", "closed", "unverified"}
            or type(record.reconciliation_required) is not bool
            or type(record.dispatch_sealed) is not bool
            or record.start_disposition
            not in {
                "not_submitted",
                "may_have_started",
                "acknowledged",
                "rejected_before_start",
                "legacy_unknown",
            }
            or (
                record.boot_observation is not None
                and (
                    not isinstance(record.boot_observation, str)
                    or not 0 < len(record.boot_observation) <= MAX_BOOT_OBSERVATION_LENGTH
                )
            )
            or any(
                type(value) not in {float, int} or not math.isfinite(value)
                for value in (record.created_at, record.updated_at)
            )
            or type(record.version) is not int
            or record.version < 1
            or not record.resource_evidence
            or not all(c.isascii() and (c.isalnum() or c == "_") for c in record.resource_evidence)
            or not isinstance(record.failures, list)
            or len(record.failures) > 8
            or any(
                not isinstance(f, str)
                or not f
                or len(f) > 100
                or not all(c.isascii() and (c.isalnum() or c == "_") for c in f)
                for f in [
                    *record.failures,
                    *([record.first_failure] if record.first_failure is not None else []),
                ]
            )
            or (
                record.uptime_ms is not None
                and (type(record.uptime_ms) is not int or record.uptime_ms < 0)
            )
            or (record.exit_code is not None and type(record.exit_code) is not int)
        ):
            raise ValueError("invalid lifecycle facts")

    def _commit(
        self, records: dict[str, LifecycleRecord], recoveries: list[dict[str, Any]]
    ) -> None:
        if self.directory is not None:
            self._save(records, recoveries)
        self._records, self._recoveries = records, recoveries

    def _save(self, records: dict[str, LifecycleRecord], recoveries: list[dict[str, Any]]) -> None:
        assert self.directory is not None
        try:
            payload = {
                "records": [asdict(r) for r in records.values()],
                "recoveries": recoveries,
            }
            content = json.dumps(
                {"schemaVersion": 2, "payloadSha256": _digest(payload), **payload},
                ensure_ascii=False,
            )
            if len(content.encode("utf-8")) > MAX_BYTES:
                raise ValueError("lifecycle storage capacity exceeded")
            temporary = self.directory / "state.tmp"
            if temporary.exists() and (temporary.is_symlink() or temporary.is_junction()):
                raise ValueError("invalid lifecycle temporary file")
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.directory / "state.json")
        except (OSError, ValueError):
            self.error = "lifecycle_write_failed"
            raise LifecycleUnavailable(self.error) from None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._owner is not None:
                self._owner.release()
                self._owner = None
