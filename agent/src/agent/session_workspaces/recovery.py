"""Host-owned workspace recovery. Business commands never run through this service."""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

import portalocker

from . import native
from .admin_recovery import AdminCountRecovery
from .coordination import Receipt, WorkspaceConflict, WorkspaceStore
from .count_journal import CountJournal
from .count_reconciliation import count_owner, reconciled_count, worker_released
from .intent_reconciliation import reconcile_intent
from .maintenance_index import busy_admission, episode_keys, mark_verified, resolved_episodes
from .manager import WorkspaceManager, WorkspaceScope, WorkspaceUnavailable, workspace_name
from .types import AccessFailure, RootBinding, relative_location

if TYPE_CHECKING:
    from ..command_runtime import CommandProcessSnapshot, CommandRuntime
    from .usage import ScanBudget

log = logging.getLogger(__name__)
_PUBLIC = {
    "operation_id",
    "session_id",
    "status",
    "phase",
    "version",
    "error_code",
    "usage_status",
    "admin_request_id",
    "admin_recovery_available",
}
_OP = re.compile(r"[A-Za-z0-9_.-]{1,96}")
_MAX_STATE_BYTES = 4 * 1024 * 1024
ScopeInput = Iterable[WorkspaceScope | tuple[WorkspaceScope, Iterable[str]]]


def _key(*values: str) -> str:
    if any(not isinstance(v, str) or not 0 < len(v) <= 512 for v in values):
        raise WorkspaceConflict("workspace_invalid_reference")
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def _public(operation: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in operation.items() if k in _PUBLIC}


def _ordinary_attempts(data: dict[str, Any], episode: set[str]) -> int:
    return sum(
        op["fault_key"] in episode
        and not busy_admission(op)
        and not (op["phase"] == "admin_complete" and op["status"] == "cancelled")
        for op in data["operations"].values()
    )


def _admin_retry_candidate(op: dict[str, Any]) -> bool:
    if op["phase"] != "admin_complete" or not op.get("admin_request_id"):
        return False
    return (
        op["status"] == "cancelled"
        or (op["status"] == "failed" and op.get("error_code") == "workspace_admin_ticket_expired")
        or (
            op["status"] == "partial"
            and op.get("error_code")
            in {"workspace_admin_outcome_unknown", "workspace_admin_host_verification_failed"}
        )
    )


def _latest_operation(data: dict[str, Any], episode: set[str]) -> dict[str, Any] | None:
    return max(
        (op for op in data["operations"].values() if op["fault_key"] in episode),
        key=lambda op: op["created"],
        default=None,
    )


def _confirmation_projection(
    data: dict[str, Any], op: dict[str, Any], result: dict[str, Any]
) -> dict[str, Any]:
    projection = _public(result)
    if projection.get("error_code") == "workspace_count_reconciled_access_denied":
        episode = episode_keys(data, op["fault_key"])
        tries = _ordinary_attempts(data, episode)
        projection["error_code"] = (
            "workspace_count_retry_available" if tries < 2 else "workspace_count_retry_exhausted"
        )
    return projection


def _error(code: str, *, status: str = "failed", phase: str = "preparing") -> dict[str, Any]:
    return {"status": status, "phase": phase, "error_code": code}


def _error_code(error: Exception) -> str:
    code = getattr(error, "code", None)
    if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,96}", code):
        return code
    if isinstance(error, PermissionError):
        return "workspace_access_denied"
    if isinstance(error, FileNotFoundError):
        return "workspace_root_missing"
    return "workspace_recovery_failed"


def _frozen_workspace_image(pins: ExitStack, scope: WorkspaceScope, state_directory: Path) -> Path:
    """Accept only the running AF onedir image and its packaged runtime directory."""
    image = Path(sys.executable)
    bundle = image.parent
    internal = bundle / "_internal"
    if (
        not image.is_absolute()
        or image.name.casefold() != "agent-friend-runtime.exe"
        or Path(getattr(sys, "_MEIPASS", "")) != internal
        or bundle == Path(image.anchor)
        or any(
            bound.is_relative_to(bundle) or bundle.is_relative_to(bound)
            for bound in (scope.path, state_directory)
        )
    ):
        raise WorkspaceConflict("workspace_worker_image_untrusted")
    try:
        identity = json.loads(
            importlib.import_module("agent_friend_build_identity").BUILD_IDENTITY_JSON
        )
    except (ImportError, AttributeError, ValueError, TypeError) as error:
        raise WorkspaceConflict("workspace_worker_image_untrusted") from error
    if not isinstance(identity, dict) or not all(
        isinstance(identity.get(key), str) and identity[key]
        for key in ("buildId", "sourceCommit", "productVersion")
    ):
        raise WorkspaceConflict("workspace_worker_image_untrusted")
    held = pins.enter_context(native.pin_root(bundle))
    with os.scandir(bundle) as entries:
        if any(
            entry.name.casefold() not in {image.name.casefold(), "_internal"} for entry in entries
        ):
            # The packaging spec's onedir collection contains only the image
            # and _internal. Never grant inherited access over unrelated siblings.
            raise WorkspaceConflict("workspace_worker_image_untrusted")
    pins.enter_context(native.pin_relative(held, image.name, directory=False))
    libraries = pins.enter_context(native.pin_relative(held, internal.name, directory=True))
    for name in ("base_library.zip", f"python{sys.version_info.major}{sys.version_info.minor}.dll"):
        pins.enter_context(native.pin_relative(libraries, name, directory=False))
    return image


def _worker_stderr(
    process: CommandProcessSnapshot, proc_id: str, operation: str, session: str
) -> dict[str, Any]:
    if (
        process.process_id != proc_id
        or process.run_id != operation
        or process.tool_call_id != operation
        or process.session_id != session
        or process.tool_name != "workspace_maintenance"
    ):
        return {}
    raw = process.stderr_tail
    if not raw:
        return {"worker_stderr": {"category": "empty", "retained_bytes": 0}}
    message = raw[:1024].decode("utf-8", errors="replace")
    lower = raw.lower()
    if b"failed to load python dll" in lower:
        category = "python_dll_load"
    elif b"failed to start embedded python" in lower or b"failed to initialize python" in lower:
        category = "python_initialization"
    elif b"[pyi-" in lower:
        category = "pyinstaller_bootloader"
    elif b"traceback (most recent call last)" in lower:
        category = "python_exception"
    else:
        category = "unclassified"
    return {
        "worker_stderr": {
            "category": category,
            "retained_bytes": len(raw),
            "truncated": len(raw) > 1024 or bool(process.dropped_bytes),
            "excerpt": message,
        }
    }


def _canonical(scopes: ScopeInput) -> tuple[tuple[WorkspaceScope, tuple[str, ...]], ...]:
    groups: dict[WorkspaceScope, set[str]] = {}
    for value in scopes:
        scope, roots = (value, (".",)) if isinstance(value, WorkspaceScope) else value
        groups.setdefault(scope, set()).update(relative_location(v) for v in roots)
    return tuple((s, tuple(sorted(r))) for s, r in sorted(groups.items(), key=lambda v: v[0].key))


class _Journal:
    """Bound the private UI index. The workspace store remains the authority for admission."""

    def __init__(self, directory: Path, store: WorkspaceStore | None = None) -> None:
        self.root = directory
        self.store = store
        self.path = directory / "workspace-recoveries.json"

    @contextmanager
    def record(self) -> Iterator[dict[str, Any]]:
        lock = portalocker.Lock(
            self.root / "workspace-recoveries.lock",
            mode="a+b",
            timeout=3.0,
            flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
        )
        try:
            with lock:
                try:
                    with self.path.open("rb") as stream:
                        raw = stream.read(_MAX_STATE_BYTES + 1)
                except FileNotFoundError:
                    raw = b""
                    record = {"version": 1, "faults": {}, "requests": {}, "operations": {}}
                else:
                    if not raw or len(raw) > _MAX_STATE_BYTES:
                        raise WorkspaceConflict("workspace_recovery_state_invalid")
                    record = json.loads(raw)
                    if (
                        not isinstance(record, dict)
                        or record.get("version") != 1
                        or any(
                            not isinstance(record.get(k), dict)
                            for k in ("faults", "requests", "operations")
                        )
                    ):
                        raise WorkspaceConflict("workspace_recovery_state_invalid")
                previous = json.dumps(record, separators=(",", ":"), sort_keys=True)
                yield record
                next_state = json.dumps(record, separators=(",", ":"), sort_keys=True)
                if previous != next_state:
                    encoded = next_state.encode()
                    if len(encoded) > _MAX_STATE_BYTES:
                        raise WorkspaceConflict("workspace_recovery_state_full")
                    stage = self.root / f".workspace-recovery-{uuid4().hex}.tmp"
                    try:
                        with stage.open("xb") as stream:
                            stream.write(encoded)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(stage, self.path)
                    finally:
                        stage.unlink(missing_ok=True)
        except (portalocker.LockException, OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise WorkspaceConflict("workspace_recovery_state_unavailable") from exc

    def owner(self, operation: str) -> portalocker.Lock:
        if not re.fullmatch(r"wrec_[a-f0-9]{32}", operation):
            raise WorkspaceConflict("workspace_recovery_state_invalid")
        return portalocker.Lock(
            self.root / f".recovery-{operation}.lock",
            mode="a+b",
            timeout=0,
            flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
        )

    def reconcile_owner(self, op: dict[str, Any]) -> None:
        if op["status"] != "running" or op.get("count_protocol") == 1:
            return
        try:
            with self.owner(op["operation_id"]):
                op.update(
                    status="blocked",
                    phase="requires_reconciliation",
                    error_code="workspace_recovery_outcome_unknown",
                    version=op["version"] + 1,
                )
        except portalocker.LockException:
            pass  # An owner is still executing. Its process, not its PID, holds the file lock.

    def prune(self, state: dict[str, Any], *, preserve_fault: str | None = None) -> None:
        mark_verified(state)
        operations = state["operations"]
        faults = state["faults"]
        # Evict old settled confirmations together with their triggering fault.
        # An evicted historical tool event alone can never authorize another repair.
        while len(operations) >= 256 or len(faults) >= 1024 or len(state["requests"]) >= 1024:
            protected = {op for _, op in self.store.pending_admin_counts()} if self.store else set()
            candidates = [
                (op["created"], oid)
                for oid, op in operations.items()
                if oid not in protected
                and op["fault_key"] != preserve_fault
                and op["status"] != "running"
                and op["phase"] not in {"requires_reconciliation", "admin_reconciliation"}
            ]
            if candidates:
                _, oid = min(candidates)
                fkey = operations[oid]["fault_key"]
                del operations[oid]
                for key in [k for k, val in state["requests"].items() if val["op"] == oid]:
                    del state["requests"][key]
                if not any(op["fault_key"] == fkey for op in operations.values()):
                    faults.pop(fkey, None)
                if not re.fullmatch(r"wrec_[a-f0-9]{32}", oid):
                    raise WorkspaceConflict("workspace_recovery_state_invalid")
                with suppress(PermissionError):
                    (self.root / f".recovery-{oid}.lock").unlink(missing_ok=True)
                continue
            unused = [
                (f["created"], k)
                for k, f in faults.items()
                if k != preserve_fault
                and not any(op["fault_key"] == k for op in operations.values())
            ]
            if len(faults) >= 1024 and unused:
                del faults[min(unused)[1]]
                continue
            raise WorkspaceConflict("workspace_recovery_state_full")


class WorkspaceRecoveryService:
    # The runtime can prove descendant closure from its owned Windows Job.
    # POSIX root/pipe exit cannot settle a durable workspace writer reservation.
    _tracks_owned_jobs = sys.platform == "win32"

    def __init__(self, manager: WorkspaceManager, runtime: CommandRuntime | None) -> None:
        self.manager = manager
        self.runtime = runtime
        self._journal = (
            _Journal(manager.store.directory, manager.store) if manager.state_available else None
        )
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="workspace-recovery")
        self._lock = threading.RLock()
        self._closed = False
        self._startup_reconciliation_error: str | None = None
        self._failure_listener: Callable[[str, str], None] | None = None
        self._uses: dict[str, tuple[tuple[WorkspaceScope, ...], bool, ExitStack]] = {}
        # Preserve live pin handles when process/start or process/wait was ambiguous.
        self._uncertain: dict[str, ExitStack] = {}
        self._worker_closed: dict[str, threading.Event] = {}
        self._admin = AdminCountRecovery(self)
        try:
            if self._admin.supported() and manager.store.pending_admin_counts():
                self._admin.ensure_monitor()
        except WorkspaceConflict:
            log.warning("workspace administrator receipts unavailable")
        if self._tracks_owned_jobs and runtime is not None:
            runtime.add_evidence_listener(self._observe)
            if manager.state_available:
                try:
                    manager.store.reconcile_command_uses(runtime.prior_command_records())
                    pending = manager.store.count_attempts()
                    if pending:
                        self._executor.submit(
                            self._reconcile_counts, tuple(a.operation_id for a in pending)
                        )
                    if manager.store.pending_intents():
                        self._executor.submit(self._reconcile_intents)
                except WorkspaceConflict as exc:
                    # The durable writer records remain until a later verified
                    # reconciliation. Assembly of unrelated chat must still work.
                    if exc.code == "workspace_state_unavailable":
                        self._startup_reconciliation_error = exc.code
                    log.warning("workspace command-use reconciliation unavailable")

    @property
    def available(self) -> bool:
        return bool(
            self._tracks_owned_jobs
            and not self._closed
            and self._journal is not None
            and self.runtime is not None
            and self.runtime.available
            and self.runtime.windows_sandbox_ready
        )

    def _index(self) -> _Journal:
        if self._journal is None:
            raise WorkspaceConflict("workspace_state_unavailable")
        return self._journal

    def reconcile_read(self, session_key: str) -> None:
        if self.manager.state_available:
            reconcile_intent(self, session_key, read=True)

    def reconcile_cleanup(self, session_id: str) -> None:
        if self.manager.state_available:
            reconcile_intent(self, workspace_name(session_id), read=False)

    def _reconcile_intents(self, scope_key: str | None = None) -> None:
        for attempt in self.manager.store.pending_intents(scope_key):
            if self._closed:
                return
            reconcile_intent(self, attempt.session_key, read=attempt.kind == "read")

    def _reconcile_counts(self, operations: tuple[str, ...]) -> None:
        for operation in operations:
            if self.runtime is None or self._closed:
                break
            try:
                attempts = self.manager.store.count_attempts(operation)
                if not attempts:
                    continue
                if not attempts[0].public:
                    reconciled_count(self.manager, self.runtime, operation)
                    continue
                index = self._index()
                with index.record() as state:
                    public = state["operations"].get(operation)
                    session = public["session_id"] if public else None
                if session:
                    self.get(session, operation)
            except (WorkspaceConflict, OSError, ValueError):
                log.warning("interrupted workspace count still needs reconciliation")

    def set_failure_listener(self, callback: Callable[[str, str], None] | None) -> None:
        self._failure_listener = callback

    def unresolved_episodes(self) -> dict[str, str]:
        """Used for durable notification reconciliation, without reading transcripts."""
        if not self._tracks_owned_jobs:
            return {}
        with self._index().record() as data:
            resolved = resolved_episodes(data)
            result: dict[str, str] = {}
            for key, fault in data["faults"].items():
                episode = fault.get("episode_id", key)
                sid = fault.get("session_id")
                if sid and episode not in resolved and workspace_name(sid) == fault["scope_key"]:
                    result[episode] = sid
            return result

    def note_failure(
        self,
        session_id: str,
        tool_call_id: str,
        scope: WorkspaceScope,
        *,
        source: Literal["command", "attachment", "screenshot"] = "command",
        failure: AccessFailure | None = None,
        budget: ScanBudget | None = None,
    ) -> bool:
        """Record the host's preflight observation even if the worker is currently offline."""
        try:
            if (
                not self._tracks_owned_jobs
                or self._closed
                or scope.key != workspace_name(session_id)
            ):
                return False
            with self.manager._pinned(scope):
                self.manager.store.snapshot(scope.key, scope.binding)
            if failure is None:
                failure = self.manager.inspect(scope, budget=budget).failure
            if not failure or failure.kind != "access_denied":
                return False
            return (
                self._bind_failure(
                    _key(session_id, tool_call_id), scope, failure, source, session_id, tool_call_id
                )
                and self.available
            )
        except (WorkspaceConflict, WorkspaceUnavailable, OSError, ValueError):
            # Keep the original access fault. Only advertise a confirmation
            # when its authority has actually reached protected storage.
            return False

    def note_workspace_failure(
        self,
        session_id: str,
        *,
        source: Literal["attachment", "screenshot"],
        failure: AccessFailure | None = None,
        binding: RootBinding | None = None,
        budget: ScanBudget | None = None,
    ) -> bool:
        """Register a host-owned failure with no corresponding command tool call."""
        try:
            if not self._tracks_owned_jobs or self._closed:
                return False
            with self.manager.bound_scope(session_id) as scope:
                if failure is None and binding is None:
                    failure = self.manager.inspect(scope, budget=budget).failure
                elif scope.binding != binding:
                    return False
                if not failure or failure.kind != "access_denied":
                    return False
                return (
                    self._bind_failure(
                        _key(session_id, uuid4().hex), scope, failure, source, session_id
                    )
                    and self.available
                )
        except (WorkspaceConflict, WorkspaceUnavailable, OSError, ValueError):
            return False

    def _bind_failure(
        self,
        identifier: str,
        scope: WorkspaceScope,
        failure: AccessFailure,
        source: str,
        session_id: str | None,
        tool_call_id: str | None = None,
    ) -> bool:
        if session_id is not None and scope.key != workspace_name(session_id):
            return False
        index = self._index()
        with index.record() as data:
            existing = data["faults"].get(identifier)
            if existing is not None:
                return bool(
                    existing["binding"] == asdict(scope.binding)
                    and existing["scope_key"] == scope.key
                )
            resolved = resolved_episodes(data)
            episode = identifier
            for key, fault in data["faults"].items():
                prior = fault.get("episode_id", key)
                if (
                    prior in resolved
                    or fault["scope_key"] != scope.key
                    or fault["binding"] != asdict(scope.binding)
                ):
                    continue
                episode = prior
                if tool_call_id is None and fault.get("source") == source:
                    return True
            index.prune(data)
            data["faults"][identifier] = {
                "binding": asdict(scope.binding),
                "scope_key": scope.key,
                "created": time.time(),
                "first_failure": asdict(failure),
                "source": source,
                "session_id": session_id,
                "episode_id": episode,
                **({"tool_call_id": tool_call_id} if tool_call_id is not None else {}),
            }
        listener = self._failure_listener
        if listener is not None and session_id:
            try:
                listener(session_id, episode)
            except Exception:
                log.warning("workspace failure notification unavailable", exc_info=True)
        return True

    def start(self, session_id: str, tool_call_id: str, request_key: str) -> dict[str, Any]:
        return self.start_registered(session_id, _key(session_id, tool_call_id), request_key)

    def maintenance_failures(self, sessions: Mapping[str, str | None]) -> list[dict[str, Any]]:
        """Project protected observations against the host's live session catalog.

        Version 1 stores the session's hashed scope, including for old failures with
        no reversible call identifier. No transcript or client-provided path is needed.
        Listing must not start workers or re-scan every workspace.
        """
        if self._startup_reconciliation_error:
            raise WorkspaceConflict(self._startup_reconciliation_error)
        owners = {workspace_name(sid): sid for sid in sessions}
        with self._index().record() as data:
            resolved = resolved_episodes(data)
            latest: dict[str, dict[str, Any]] = {}
            for op in data["operations"].values():
                fault_key = op["fault_key"]
                key = data["faults"].get(fault_key, {}).get("episode_id", fault_key)
                if key not in latest or op["created"] > latest[key]["created"]:
                    latest[key] = op
            results: list[dict[str, Any]] = []
            for key, fault in data["faults"].items():
                sid = owners.get(fault["scope_key"])
                if sid is None or fault["first_failure"]["kind"] != "access_denied":
                    continue
                source = fault.get("source", "legacy")
                if source not in {"command", "attachment", "screenshot", "post_exit", "legacy"}:
                    raise WorkspaceConflict("workspace_recovery_state_invalid")
                episode = fault.get("episode_id", key)
                op = latest.get(episode)
                if op and (
                    op["session_id"] != sid
                    or op["scope_key"] != fault["scope_key"]
                    or op["binding"] != fault["binding"]
                ):
                    raise WorkspaceConflict("workspace_confirmation_mismatch")
                item = {
                    "fault_id": key,
                    "episode_id": episode,
                    "resolved": episode in resolved,
                    "session_id": sid,
                    "source": source,
                    "origin_kind": sessions[sid],
                    "created": fault["created"],
                    "operation": _public(op) if op else None,
                }
                call = fault.get("tool_call_id")
                if call and _key(sid, call) == key:
                    item["tool_call_id"] = call
                results.append(item)
        return sorted(results, key=lambda item: item["created"], reverse=True)

    def maintenance_session(self, operation_id: str) -> str:
        """Resolve an operation only through its retained private observation."""
        with self._index().record() as data:
            op = data["operations"].get(operation_id)
            if not op:
                raise WorkspaceConflict("workspace_recovery_not_found")
            sid = str(op["session_id"])
            fault = data["faults"].get(op["fault_key"])
            if (
                not fault
                or fault["scope_key"] != workspace_name(sid)
                or op["scope_key"] != fault["scope_key"]
                or op["binding"] != fault["binding"]
            ):
                raise WorkspaceConflict("workspace_confirmation_mismatch")
            return sid

    def inspect_existing(self, session_id: str) -> dict[str, Any]:
        """Inspect one existing root selected from the host's catalog, without creating it."""
        plan = self.manager.plan(session_id)
        if plan.existing_binding is None:
            # Distinguish never-created roots from a missing, previously bound object.
            self.manager.preflight(plan)
            return {"session_id": session_id, "status": "absent", "reason": None}
        with self.manager.bound_scope(session_id) as scope:
            usage = self.manager.inspect(scope)
            if usage.failure and usage.failure.kind == "access_denied" and self._tracks_owned_jobs:
                self._bind_failure(
                    _key(session_id, uuid4().hex), scope, usage.failure, "legacy", session_id
                )
            elif usage.status != "unknown":
                self._resolve_access(scope)
            return {
                "session_id": session_id,
                "status": usage.status,
                "reason": usage.failure.kind if usage.failure else None,
            }

    def _resolve_access(self, scope: WorkspaceScope) -> None:
        with self._index().record() as data:
            for fault in data["faults"].values():
                if fault["scope_key"] == scope.key and fault["binding"] == asdict(scope.binding):
                    fault["resolved"] = True

    def start_registered(self, session_id: str, fault_id: str, request_key: str) -> dict[str, Any]:
        snapshot = self._start(session_id, fault_id, request_key)
        if snapshot["status"] in {"failed", "partial"} and self._admin.supported():
            return self.get(session_id, snapshot["operation_id"]) or snapshot
        return snapshot

    def prepare_admin(self, session_id: str, operation_id: str, request_key: str) -> dict[str, Any]:
        return self._admin.prepare(session_id, operation_id, request_key)

    def _check_admin_retry(self, op: dict[str, Any]) -> Literal["ready", "inactive", "blocked"]:
        scope = WorkspaceScope(
            op["scope_key"],
            self.manager.workspaces_root / op["scope_key"],
            RootBinding(**op["binding"]),
        )
        record = self.manager.store.admin_count(scope.key, op["operation_id"])
        if (
            not record
            or not record["settled"]
            or record["request_id"] != op["admin_request_id"]
            or any(
                record["projection"].get(k) != op.get(k)
                for k in ("status", "phase", "version", "error_code")
            )
        ):
            return "blocked"
        if (
            self.manager.store.snapshot(scope.key, scope.binding).uses
            or self.manager.store.unbounded_host_uses()
        ):
            return "blocked"
        # This read is outside the shared journal lock. Admission rechecks the physical
        # binding and all live reservations under its own lock before any worker runs.
        usage = self.manager.inspect(scope)
        if not usage.failure or usage.failure.kind != "access_denied":
            return "inactive"
        return "ready"

    def _start(self, session_id: str, fault_key: str, request_key: str) -> dict[str, Any]:
        if not self.available:
            raise WorkspaceConflict("workspace_recovery_unavailable")
        index = self._index()
        key = _key(session_id, request_key)
        # Reopen a lost response against the same operation. Host reinspection
        # can take time and must not hold the shared confirmation journal lock.
        with index.record() as data:
            episode = episode_keys(data, fault_key)
            previous = _latest_operation(data, episode)
            retry = (
                previous
                if previous
                and previous["session_id"] == session_id
                and key not in data["requests"]
                and _admin_retry_candidate(previous)
                else None
            )
            related = [
                op["operation_id"]
                for op in data["operations"].values()
                if op["fault_key"] in episode
                and (
                    op["status"] == "running"
                    or op["phase"] in {"requires_reconciliation", "admin_reconciliation"}
                    or (
                        op["phase"] != "admin_complete"
                        and self._admin.supported()
                        and self.manager.store.admin_count(op["scope_key"], op["operation_id"])
                    )
                )
            ]
        for oid in related:
            self.get(session_id, oid)
        admin_retry = self._check_admin_retry(retry) if retry is not None else None
        owner = None
        try:
            with index.record() as data:
                prior = data["requests"].get(key)
                if prior is not None:
                    if prior["fault"] != fault_key:
                        raise WorkspaceConflict("workspace_confirmation_mismatch")
                    operation = data["operations"][prior["op"]]
                    index.reconcile_owner(operation)
                    return _public(operation)
                fault = data["faults"].get(fault_key)
                if (
                    not fault
                    or fault["scope_key"] != workspace_name(session_id)
                    or fault["first_failure"]["kind"] != "access_denied"
                ):
                    raise WorkspaceConflict("workspace_failure_not_registered")
                scope = WorkspaceScope(
                    fault["scope_key"],
                    self.manager.workspaces_root / fault["scope_key"],
                    RootBinding(**fault["binding"]),
                )
                episode = episode_keys(data, fault_key)
                prior_attempts = _ordinary_attempts(data, episode)
                latest = _latest_operation(data, episode)
                if latest and (
                    latest["scope_key"] != scope.key
                    or latest["session_id"] != session_id
                    or latest["binding"] != fault["binding"]
                ):
                    raise WorkspaceConflict("workspace_confirmation_mismatch")
                reuse = None
                for op in data["operations"].values():
                    if op["scope_key"] != scope.key or op["binding"] != fault["binding"]:
                        continue
                    index.reconcile_owner(op)
                    if op["status"] == "running" or op["phase"] in {
                        "requires_reconciliation",
                        "admin_reconciliation",
                    }:
                        reuse = op
                        break
                if reuse is None and latest is not None:
                    # A successor published since this click satisfies its confirmation,
                    # including when the successor has already reached a terminal state.
                    same = (
                        previous is not None and previous["operation_id"] == latest["operation_id"]
                    )
                    if retry is not None and same and retry["version"] == latest["version"]:
                        if admin_retry == "inactive":
                            raise WorkspaceConflict("workspace_failure_no_longer_active")
                        if latest["status"] != "cancelled" and prior_attempts >= 2:
                            raise WorkspaceConflict("workspace_count_retry_exhausted")
                        retryable = admin_retry == "ready"
                    elif busy_admission(latest):
                        retryable = prior_attempts < 2 and not (
                            self.manager.store.snapshot(scope.key, scope.binding).uses
                            or self.manager.store.unbounded_host_uses()
                        )
                    else:
                        retryable = (
                            prior_attempts < 2
                            and latest.get("error_code") == "workspace_count_retry_available"
                        )
                    if not same or not retryable:
                        reuse = latest
                if reuse is not None:
                    if len(data["requests"]) >= 1024:
                        raise WorkspaceConflict("workspace_recovery_state_full")
                    data["requests"][key] = {"fault": fault_key, "op": reuse["operation_id"]}
                    return _public(reuse)
                if fault.get("resolved"):
                    raise WorkspaceConflict("workspace_failure_no_longer_active")
                index.prune(data, preserve_fault=fault_key)
                op_id = "wrec_" + uuid4().hex
                owner = index.owner(op_id)
                owner.acquire()
                operation = {
                    "operation_id": op_id,
                    "session_id": session_id,
                    "status": "running",
                    "phase": "queued",
                    "version": 1,
                    "scope_key": scope.key,
                    "binding": fault["binding"],
                    "fault_key": fault_key,
                    "created": time.time(),
                    "count_protocol": 1,
                }
                data["operations"][op_id] = operation
                data["requests"][key] = {"fault": fault_key, "op": op_id}
            self._executor.submit(self._confirmed_repair, operation["operation_id"], scope, owner)
            owner = None
            return _public(operation)
        finally:
            if owner is not None:
                owner.release()

    def _confirmed_repair(self, op_id: str, scope: WorkspaceScope, owner: portalocker.Lock) -> None:
        try:
            index = self._index()
            result = self.repair(scope, operation_id=op_id, public_count=True)
            with index.record() as state:
                op = state["operations"][op_id]
                op.update(_confirmation_projection(state, op, result), version=op["version"] + 1)
            self.manager.store.acknowledge_count(op_id)
        except Exception:
            log.exception("workspace recovery could not persist its terminal observation")
        finally:
            owner.release()

    def get(self, session_id: str, operation_id: str) -> dict[str, Any] | None:
        index = self._index()
        with index.record() as data:
            op = data["operations"].get(operation_id)
            if op is None or op["session_id"] != session_id:
                return None
            modern = op.get("count_protocol") == 1
            scope = WorkspaceScope(
                workspace_name(session_id),
                self.manager.workspaces_root / workspace_name(session_id),
                RootBinding(**op["binding"]),
            )
        if modern and (op.get("admin_request_id") or self._admin.supported()):
            admin = self._admin.get(op)
            if admin is not None:
                return admin
        if op["status"] == "running" or op["phase"] == "requires_reconciliation":
            op = self._reconcile_count_for_read(index, operation_id, scope, modern=modern)
        snapshot = _public(op)
        if modern and op["status"] != "running" and op["phase"] != "requires_reconciliation":
            self.manager.store.acknowledge_count(operation_id)
            if self._admin.eligible(op):
                snapshot["admin_recovery_available"] = True
        return snapshot

    def _reconcile_count_for_read(
        self, index: _Journal, operation_id: str, scope: WorkspaceScope, *, modern: bool
    ) -> dict[str, Any]:
        try:
            with index.owner(operation_id):
                result = None
                if modern and self.runtime is not None:
                    result = reconciled_count(
                        self.manager, self.runtime, operation_id, public_scope=scope
                    )
                with index.record() as data:
                    op: dict[str, Any] = data["operations"][operation_id]
                    if op["status"] != "running" and op["phase"] != "requires_reconciliation":
                        return op
                    if (
                        modern
                        and self.runtime is not None
                        and op["phase"] == "queued"
                        and result is None
                        and not self.manager.store.count_attempts(operation_id)
                    ):
                        # In this protocol the owner spans acceptance and terminal
                        # journal publication. No worker can exist without its SQL
                        # attempt; a completed attempt remains until publication.
                        result = {
                            "status": "failed",
                            "phase": "count_not_dispatched",
                            "error_code": "workspace_count_reconciled_access_denied",
                        }
                    if result is None:
                        result = _error(
                            "workspace_recovery_outcome_unknown",
                            status="blocked",
                            phase="requires_reconciliation",
                        )
                    result = _confirmation_projection(data, op, result)
                    if any(op.get(k) != v for k, v in result.items()):
                        op.pop("error_code", None)
                        op.update(result, version=op["version"] + 1)
        except portalocker.LockException:
            with index.record() as data:
                op = data["operations"][operation_id]
        return op

    def track_process(
        self, scopes: ScopeInput, process_id: str, domain: str, *, budget: ScanBudget | None = None
    ) -> None:
        if not self._tracks_owned_jobs:
            return
        if self.runtime is None:
            raise WorkspaceConflict("workspace_runtime_unavailable")
        owner = self.runtime.instance_id
        values = _canonical(scopes)
        if domain not in {"host", "sandbox"}:
            raise ValueError("unexpected workspace process domain")
        if not values and domain != "host":
            return
        with self._lock:
            if process_id in self._uses:
                raise WorkspaceConflict("workspace_use_already_registered")
            registered: list[WorkspaceScope] = []
            global_host = False
            pins = ExitStack()
            try:
                if domain == "host":
                    self.manager.store.begin_host_use(process_id, runtime_instance_id=owner)
                    global_host = True
                for scope, roots in values:
                    pins.enter_context(self.manager._pinned(scope))
                    self.manager.use(
                        scope, process_id, domain, roots, runtime_instance_id=owner, budget=budget
                    )
                    registered.append(scope)
                self._uses[process_id] = (tuple(registered), global_host, pins)
            except Exception:
                self._uses[process_id] = (tuple(registered), global_host, pins)
                self._finish(
                    process_id, "not_created"
                )  # failed registration precedes process/start
                raise

    def _finish(
        self, process_id: str, state: Literal["closed", "not_created"]
    ) -> tuple[WorkspaceScope, ...]:
        with self._lock:
            registration = self._uses.get(process_id)
            if registration is None:
                return ()
            scopes, host, pins = registration
            for scope in scopes:
                self.manager.finish_use(scope, process_id, state)
            if host:
                self.manager.store.finish_host_use(process_id, resource_state=state)
            pins.close()
            self._uses.pop(process_id, None)
            return scopes

    def release_unstarted(self, scopes: ScopeInput, process_id: str) -> None:
        with self._lock:
            registered = self._uses.get(process_id)
            if registered and set(registered[0]) != {s for s, _ in _canonical(scopes)}:
                raise WorkspaceConflict("workspace_scope_mismatch")
            self._finish(process_id, "not_created")

    def _observe(self, process: CommandProcessSnapshot) -> None:
        if process.phase != "finished":
            return
        if process.resource_state == "closed":
            scopes = self._finish(process.process_id, "closed")
            # Cancellation, crash and even an unknown business result may have produced
            # files. The owned job's closure, not the command's success, permits inspection.
            if scopes and process.execution_result != "not_started":
                with self._lock:
                    if not self._closed:
                        for scope in scopes:
                            self._executor.submit(
                                self._post_exit, scope, process.process_id, process.session_id
                            )
        elif process.execution_result == "not_started" and process.resource_state == "not_created":
            self._finish(process.process_id, "not_created")
        if process.resource_state == "closed" or (
            process.resource_state == "not_created" and process.execution_result == "not_started"
        ):
            with self._lock:
                settled = self._worker_closed.get(process.process_id)
                if settled is not None:
                    settled.set()
                pending = self._uncertain.pop(process.process_id, None)
            if pending is not None:
                pending.close()
            if process.tool_name == "workspace_maintenance":
                with self._lock:
                    if not self._closed:
                        self._executor.submit(self._reconcile_counts, (process.run_id,))
                        self._executor.submit(self._reconcile_intents, process.session_id)

    def close(self) -> None:
        self._admin.close()
        with self._lock:
            self._closed = True
            self._executor.shutdown(wait=False)

    def _post_exit(self, scope: WorkspaceScope, process_id: str, session_id: str) -> None:
        operation = "post_" + _key(process_id, scope.key)[:32]
        try:
            usage = self.manager.inspect(scope)
            observation: dict[str, Any] = {
                "operation_id": operation,
                "business_process_id": process_id,
                "binding": asdict(scope.binding),
                "usage_status": usage.status,
                "files": usage.files,
                "bytes": usage.bytes,
                "failure": asdict(usage.failure) if usage.failure else None,
            }
            if (
                usage.status == "unknown"
                and usage.failure
                and usage.failure.kind == "access_denied"
            ):
                result = self.repair(scope, capability="count", operation_id=operation)
                observation["maintenance"] = _public(result)
                if result["status"] != "verified":
                    self._bind_failure(
                        _key(operation, scope.key),
                        scope,
                        usage.failure,
                        "post_exit",
                        session_id
                        if session_id and workspace_name(session_id) == scope.key
                        else None,
                    )
                else:
                    self._resolve_access(scope)
            elif usage.status != "unknown" and self._index().path.exists():
                self._resolve_access(scope)
            # Keep post-command artifact health apart from both the business
            # execution snapshot and the active maintenance receipt.
            target = self._index().root / f"workspace-artifacts-{_key(scope.key)}.json"
            self._atomic_record(target, observation)
        except Exception:
            log.exception(
                "workspace artifact inspection could not settle", extra={"process_id": process_id}
            )

    def _audit(self, operation: str, scope: WorkspaceScope, outcome: dict[str, Any]) -> None:
        # The coordination receipt is authoritative. Keep the latest object-level
        # evidence per bound session, without stdout, command arguments or content.
        index = self._index()
        key = _key(scope.key)
        target = index.root / f"workspace-maintenance-{key}.json"
        record = {
            "schema_version": 1,
            "scope_key": scope.key,
            "binding": asdict(scope.binding),
            "operation_id": operation,
            "observed_at": time.time(),
            **outcome,
        }
        self._atomic_record(target, record)

    @staticmethod
    def _atomic_record(target: Path, record: dict[str, Any]) -> None:
        stage = target.with_suffix(f".{uuid4().hex}.tmp")
        encoded = json.dumps(record, separators=(",", ":")).encode()
        if len(encoded) > 256 * 1024:
            raise WorkspaceConflict("workspace_maintenance_evidence_too_large")
        try:
            with stage.open("xb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(stage, target)
        finally:
            stage.unlink(missing_ok=True)

    def _worker(
        self,
        scope: WorkspaceScope,
        capability: native.Capability,
        selected: tuple[str, ...],
        op: str,
        expected_selected: Mapping[str, RootBinding] | None = None,
    ) -> dict[str, Any]:
        from ..command_runtime.runtime import CommandRuntimeError, sandbox_context

        runtime = self.runtime
        if runtime is None or not runtime.windows_sandbox_ready:
            return _error("workspace_worker_unavailable", status="blocked")
        actor = native.current_identity()
        if actor.elevated:
            return _error("workspace_ordinary_host_required", status="blocked")
        proc_id = "proc_" + uuid4().hex
        phase = "preparing"
        with ExitStack() as resources:
            root = resources.enter_context(native.pin_root(scope.path, expected=scope.binding))
            scratch = Path(tempfile.mkdtemp(prefix="af-workspace-maintenance-")).resolve()
            supply, requests = scratch / "worker", scratch / "requests"
            owned: list[tuple[Path, RootBinding, bool]] = []

            def remember(path: Path, *, directory: bool = False) -> None:
                with (
                    native.pin_root(path.parent) as parent,
                    native.pin_relative(parent, path.name, directory=directory) as item,
                ):
                    owned.append((path, item.binding, directory))

            def reclaim() -> None:
                from .safe_cleanup import _dispose

                # Remove only objects created by this invocation. A retained or
                # replaced ticket is a separate cleanup fact, not a change to an
                # already observed worker result.
                try:
                    for path, binding, is_directory in reversed(owned):
                        with (
                            native.pin_root(path.parent) as parent,
                            native.pin_relative(
                                parent, path.name, directory=is_directory, access="remove"
                            ) as item,
                        ):
                            if item.binding != binding:
                                raise WorkspaceConflict("workspace_supply_changed")
                            _dispose(item)
                except (OSError, ValueError, WorkspaceConflict) as error:
                    log.warning(
                        "workspace maintenance supply cleanup incomplete",
                        extra={"operation_id": op},
                    )
                    try:
                        self._atomic_record(
                            self._index().root / f"workspace-supply-{_key(scope.key)}.json",
                            {
                                "operation_id": op,
                                "supply_directory": scratch.name,
                                "status": "partial",
                                "error_code": _error_code(error),
                            },
                        )
                    except (OSError, ValueError, WorkspaceConflict):
                        log.exception("workspace supply cleanup receipt unavailable")

            resources.callback(reclaim)
            remember(scratch, directory=True)
            requests.mkdir()
            remember(requests, directory=True)
            supply.mkdir()
            remember(supply, directory=True)
            supplier = resources.enter_context(native.pin_root(requests))
            request = requests / "request.json"
            wire: dict[str, Any] = {
                "schema_version": 1,
                "operation_id": op,
                "host_sid": actor.sid,
                "workspace_path": str(scope.path),
                "workspace_binding": asdict(root.binding),
                "request_parent_binding": asdict(supplier.binding),
                "capability": capability,
            }
            from .host_inspection import HostInspection
            from .maintenance_worker import MAX_REQUEST

            journal = None
            inspected = None
            if capability == "read":
                wire["selected_relative_paths"] = list(selected)
                wire["expected_selected"] = {
                    name: asdict(binding) for name, binding in (expected_selected or {}).items()
                }
            else:
                inspected = HostInspection(
                    resources, root, actor.sid, count_only=capability == "count"
                )
                wire["host_exclusions"] = [asdict(branch) for branch in inspected.branches]
            if capability == "count":
                wire["count_journal"] = True
                ack = requests / "count.ack"
                ack.touch(exist_ok=False)
                remember(ack)
                journal = CountJournal(
                    self._index().root / f"workspace-count-{_key(scope.key)}.jsonl",
                    op,
                    scope.binding,
                    ack,
                )
                resources.callback(journal.close)
            argv: tuple[str, ...]
            frozen = bool(getattr(sys, "frozen", False))
            if frozen:
                executable = _frozen_workspace_image(resources, scope, self._index().root)
                readonly = executable.parent
                argv = (str(executable), "workspace-maintenance", "--request", str(request))
            else:
                for name in ("native.py", "types.py", "maintenance_worker.py"):
                    target = supply / name
                    with target.open("xb") as stream:
                        stream.write(Path(__file__).with_name(name).read_bytes())
                    remember(target)
                executable = Path(sys.base_prefix) / "python.exe"
                readonly = supply
                argv = (
                    str(executable),
                    "-I",
                    "-B",
                    str(supply / "maintenance_worker.py"),
                    str(request),
                )
            if not executable.is_file():
                return _error("workspace_worker_missing", status="blocked")
            context = sandbox_context(
                workdir=scope.path,
                writable=True,
                additional_roots=((requests, False), (readonly, False)),
                network_enabled=False,
            )
            allowed = {
                "SYSTEMROOT",
                "WINDIR",
                "COMSPEC",
                "PATHEXT",
                "PATH",
                "USERPROFILE",
                "HOMEPATH",
                "HOMEDRIVE",
                "LOCALAPPDATA",
                "APPDATA",
            }
            env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
            env.update(
                TEMP=str(scope.path),
                TMP=str(scope.path),
                TMPDIR=str(scope.path),
                LITELLM_LOCAL_MODEL_COST_MAP="True",
            )
            self._audit(
                op,
                scope,
                {
                    "phase": "starting_worker",
                    "capability": capability,
                    "worker_process_id": proc_id,
                },
            )
            if capability == "count":
                self.manager.store.mark_count_dispatch(
                    scope.key, scope.binding, op, runtime.instance_id, proc_id
                )
            self.manager.store.mark_intent_dispatch(
                scope.key, capability, op, runtime.instance_id, proc_id
            )
            closed = threading.Event()
            with self._lock:
                self._worker_closed[proc_id] = closed
            registered = False
            preparation_error = None
            try:
                phase = "worker_admission"
                with runtime.ready_sandbox_scope():
                    if frozen:
                        phase = "registering_worker"
                        runtime.register_preparing_process(
                            process_id=proc_id,
                            session_id=scope.key,
                            run_id=op,
                            tool_call_id=op,
                            mode="buffered",
                            sandboxed=True,
                            tool_name="workspace_maintenance",
                        )
                        registered = True
                        phase = "preparing_worker_image"
                        runtime.prepare_environment_read_access(
                            proc_id,
                            [readonly],
                            check_cancelled=lambda: runtime.check_process_cancelled(proc_id),
                        )
                        runtime.check_process_cancelled(proc_id)
                    phase = "issuing_request"
                    wire["expires_at"] = time.time() + 30
                    encoded = json.dumps(wire, separators=(",", ":")).encode()
                    if len(encoded) > MAX_REQUEST:
                        raise WorkspaceConflict("workspace_maintenance_limit")
                    with request.open("xb") as ticket:
                        ticket.write(encoded)
                    remember(request)
                    phase = "starting_worker"
                    runtime.start_process(
                        process_id=proc_id,
                        argv=argv,
                        workdir=scope.path,
                        env=env,
                        mode="buffered",
                        session_id=scope.key,
                        run_id=op,
                        tool_call_id=op,
                        sandbox=context,
                        tool_name="workspace_maintenance",
                        stdout_observer=journal.receive if journal else None,
                    )
                phase = "waiting_worker"
                process = runtime.wait(proc_id, session_id=scope.key, run_id=op, timeout_seconds=35)
                # wait(exit) observes the root before Windows Job accounting can
                # publish closure. Allow the bounded native observer to finish.
                if (
                    process.execution_result == "exited"
                    and process.resource_state == "unverified"
                    and closed.wait(3)
                ):
                    process = next(
                        (
                            s
                            for s in runtime.snapshots(session_id=scope.key)
                            if s.process_id == proc_id
                        ),
                        process,
                    )
            except Exception as error:
                process = None
                definitely_unsubmitted = phase not in {"starting_worker", "waiting_worker"} or (
                    isinstance(error, CommandRuntimeError)
                    and phase == "starting_worker"
                    and error.code
                    in {
                        "windows_sandbox_setup_required",
                        "process_start_failed",
                        "command_runtime_unavailable",
                        "exec_server_start_failed",
                        "command_runtime_closed",
                        "windows_sandbox_home_access_denied",
                        "command_lifecycle_unavailable",
                    }
                )
                if definitely_unsubmitted:
                    code = _error_code(error)
                    if phase == "worker_admission":
                        code = "workspace_worker_unavailable"
                    failed = _error(code, phase=phase) | {
                        "worker_execution": "not_started",
                        "worker_process_id": proc_id,
                    }
                    if not registered:
                        return failed | {"resource_state": "not_created"}
                    preparation_error = code
                    try:
                        runtime.finish_unstarted_process(proc_id, cancelled=False)
                        record = runtime.command_resource_record(proc_id)
                        if (
                            record
                            and record.runtime_instance_id == runtime.instance_id
                            and (
                                record.operation_id,
                                record.session_id,
                                record.run_id,
                                record.tool_call_id,
                            )
                            == (proc_id, scope.key, op, op)
                            and record.kind == "command"
                            and record.phase == "finished"
                            and record.execution_result == "not_started"
                            and record.resource_state in {"closed", "not_created"}
                            and not record.reconciliation_required
                        ):
                            return failed | {"resource_state": record.resource_state}
                    except Exception:
                        log.exception("could not confirm cleanup of the frozen worker preparation")
            finally:
                with self._lock:
                    self._worker_closed.pop(proc_id, None)
            if (
                process
                and process.phase == "finished"
                and process.execution_result == "not_started"
                and process.resource_state == "not_created"
            ):
                return _error("workspace_worker_not_started", phase=phase) | {
                    "worker_execution": "not_started",
                    "worker_process_id": proc_id,
                    "resource_state": "not_created",
                }
            if process is None or not (
                process.phase == "finished"
                and process.execution_result == "exited"
                and process.resource_state == "closed"
            ):
                # A worker may still be using its ticket and bound ancestors.
                # Keep ownership and the durable admission fence until evidence settles it.
                with self._lock:
                    self._uncertain[proc_id] = resources.pop_all()
                try:
                    for snapshot in runtime.snapshots(session_id=scope.key):
                        if snapshot.process_id == proc_id:
                            self._observe(snapshot)
                except Exception:
                    log.exception("could not reconcile the uncertain maintenance process")
                return _error(
                    "workspace_worker_outcome_unknown",
                    status="blocked",
                    phase="requires_reconciliation",
                ) | (
                    {
                        "worker_execution": "not_started",
                        "preparation_error": preparation_error,
                        "resource_state": "unverified",
                        "worker_process_id": proc_id,
                    }
                    if preparation_error
                    else {"worker_execution": "unknown", "worker_process_id": proc_id}
                )
            facts: dict[str, Any] = {
                "resource_state": "closed",
                "worker_execution": "exited",
                "worker_exit_code": process.exit_code,
                "worker_process_id": proc_id,
            }
            if process.exit_code != 0 or process.stderr_tail:
                facts.update(_worker_stderr(process, proc_id, op, scope.key))
            if journal:
                facts.update(
                    changed_count=journal.changed, change_journal=Path(journal.stream.name).name
                )
            if (
                process.dropped_bytes
                or len(process.stdout_tail) > 256 * 1024
                or process.sandbox_type != "windowsRestrictedToken"
            ):
                return (
                    _error(
                        "workspace_worker_evidence_incomplete",
                        status="partial",
                        phase="worker_exited",
                    )
                    | facts
                )
            try:
                output = journal.finish() if journal else json.loads(process.stdout_tail)
                if (
                    not isinstance(output, dict)
                    or output.get("schema_version") != 1
                    or output.get("operation_id") not in (None, op)
                ):
                    raise ValueError
                changes = output["changed"]
                if not isinstance(changes, list) or len(changes) > 4096:
                    raise ValueError
                cleaned = [
                    {
                        "relative_path": relative_location(entry["relative_path"]),
                        "binding": asdict(RootBinding(**entry["binding"])),
                    }
                    for entry in changes
                ]
                facts.update(changed=cleaned, worker_phase=output["phase"])
                if (
                    output["status"] == "verified"
                    and process.exit_code == 0
                    and output["operation_id"] == op
                    and output["phase"] == "complete"
                    and output["first_error"] is None
                ):
                    if inspected is not None:
                        try:
                            inspected.verify()
                        except (ValueError, OSError) as error:
                            usage = self.manager.inspect(scope)
                            facts.update(
                                usage_status=usage.status,
                                files=usage.files,
                                bytes=usage.bytes,
                                failure=asdict(usage.failure) if usage.failure else None,
                            )
                            return (
                                _error(
                                    _error_code(error), status="partial", phase="host_verification"
                                )
                                | facts
                            )
                    return {"status": "verified", "phase": "worker_verified", **facts}
                failure = output["first_error"]
                if not isinstance(failure, dict) or not re.fullmatch(
                    "[a-z_]{1,96}", failure["code"]
                ):
                    raise ValueError
                location = failure.get("relative_path")
                return (
                    _error(
                        failure["code"],
                        status="partial"
                        if cleaned or (journal and (journal.changed or journal.pending))
                        else "failed",
                        phase="worker_exited",
                    )
                    | facts
                    | {
                        "relative_path": relative_location(location)
                        if location is not None
                        else None,
                        "winerror": failure.get("winerror"),
                    }
                )
            except (KeyError, TypeError, ValueError, OSError):
                return (
                    _error(
                        "workspace_worker_evidence_incomplete",
                        status="partial",
                        phase="worker_exited",
                    )
                    | facts
                )

    def _verify(
        self,
        scope: WorkspaceScope,
        capability: native.Capability,
        selected: tuple[str, ...],
        expected_selected: Mapping[str, RootBinding] | None = None,
    ) -> dict[str, Any]:
        if capability == "count":
            usage = self.manager.inspect(scope)
            if usage.status == "unknown":
                return _error(
                    "workspace_host_verification_failed",
                    status="partial",
                    phase="host_verification",
                ) | {
                    "usage_status": "unknown",
                    "failure": asdict(usage.failure) if usage.failure else None,
                }
            return {
                "status": "verified",
                "phase": "complete",
                "usage_status": usage.status,
                "files": usage.files,
                "bytes": usage.bytes,
            }
        if sys.platform != "win32":
            raise WorkspaceConflict("workspace_native_unsupported")
        if capability == "read":
            import msvcrt

            with native.pin_root(scope.path, expected=scope.binding) as root:
                for location in selected:
                    with (
                        native.pin_relative(root, location, directory=False) as item,
                        item.path.open("rb") as stream,
                    ):
                        if native._binding(
                            msvcrt.get_osfhandle(stream.fileno()), False
                        ) != item.binding or item.binding != (expected_selected or {}).get(
                            location
                        ):
                            raise WorkspaceConflict("workspace_object_changed")
                        stream.read(1)
        else:
            # Verify DELETE and directory traversal on each object without setting a disposition.
            from .safe_cleanup import MAX_DEPTH, MAX_ENTRIES, MAX_SECONDS, _entries

            deadline, count = time.monotonic() + MAX_SECONDS, 1
            with ExitStack() as pins, native.pin_root(scope.path.parent) as parent:
                root = pins.enter_context(
                    native.pin_relative(parent, scope.path.name, directory=True, access="remove")
                )
                if root.binding != scope.binding:
                    raise WorkspaceConflict("workspace_object_changed")
                directories = [(root, 0)]
                while directories:
                    directory, depth = directories.pop()
                    for name, is_directory, identity in _entries(directory, deadline):
                        count += 1
                        if count > MAX_ENTRIES or depth >= MAX_DEPTH:
                            raise WorkspaceConflict("workspace_maintenance_limit")
                        item = pins.enter_context(
                            native.pin_relative(
                                directory, name, directory=is_directory, access="remove"
                            )
                        )
                        if item.binding != identity:
                            raise WorkspaceConflict("workspace_object_changed")
                        if is_directory:
                            directories.append((item, depth + 1))
        return {"status": "verified", "phase": "complete"}

    def repair(
        self,
        scope: WorkspaceScope,
        *,
        capability: native.Capability = "count",
        selected: Iterable[str] = (),
        expected_selected: Mapping[str, RootBinding] | None = None,
        operation_id: str | None = None,
        public_count: bool = False,
    ) -> dict[str, Any]:
        op = operation_id or "wrec_" + uuid4().hex
        count_runtime = (
            self.runtime.instance_id
            if capability == "count" and self.runtime and self.available
            else None
        )
        try:
            with ExitStack() as ownership:
                if self.manager.state_available and self.manager.store.pending_intents(scope.key):
                    self.reconcile_read(scope.key)
                if count_runtime is not None or (capability == "read" and self.available):
                    owner = count_owner(self.manager.store.directory, scope.key)
                    owner.acquire()
                    ownership.callback(owner.release)
                result = self._repair(
                    scope,
                    capability,
                    selected,
                    expected_selected,
                    op,
                    count_runtime=count_runtime,
                    public_count=public_count,
                )
            if capability == "read" and result.get("phase") == "requires_reconciliation":
                self.reconcile_read(scope.key)
            if (
                self.runtime is not None
                and count_runtime is not None
                and not public_count
                and result.get("phase") == "requires_reconciliation"
            ):
                # A delayed Job notification may have run while the owner held
                # the lock. Consult its final durable evidence after release.
                settled = reconciled_count(self.manager, self.runtime, op)
                if settled is not None:
                    return {
                        "worker_execution": result.get("worker_execution"),
                        **settled,
                        "operation_id": op,
                    }
            return result
        except portalocker.LockException:
            return _error(
                "workspace_maintenance_in_progress", status="blocked", phase="admission"
            ) | {"operation_id": op}

    def _repair(
        self,
        scope: WorkspaceScope,
        capability: native.Capability,
        selected: Iterable[str],
        expected_selected: Mapping[str, RootBinding] | None,
        op: str,
        *,
        count_runtime: str | None,
        public_count: bool,
    ) -> dict[str, Any]:
        paths = tuple(relative_location(path) for path in selected)
        if (
            not _OP.fullmatch(op)
            or capability not in ("count", "read", "delete")
            or (capability == "read") != bool(paths)
            or len(paths) > 4096
        ):
            raise ValueError("invalid internal workspace maintenance request")
        if capability == "delete":
            return _error(
                "workspace_cleanup_authorization_required", status="blocked", phase="admission"
            ) | {"operation_id": op}
        expected = dict(expected_selected or {})
        if set(expected) != set(paths) or any(
            not isinstance(binding, RootBinding) or binding.volume != scope.binding.volume
            for binding in expected.values()
        ):
            return _error(
                "workspace_selection_identity_required", status="blocked", phase="admission"
            ) | {"operation_id": op}
        if not self.available:
            return _error("workspace_recovery_unavailable", status="blocked") | {"operation_id": op}
        self.manager._validate_path(scope.key, scope.path)
        try:
            with self.manager._pinned(scope):
                receipt = self.manager.store.begin_maintenance(
                    scope.key,
                    scope.binding,
                    op,
                    kind="maintenance",
                    count_runtime=count_runtime,
                    public_count=public_count,
                    intent=(
                        "read",
                        {
                            "binding": asdict(scope.binding),
                            "selected": {k: asdict(v) for k, v in expected.items()},
                            "workers": {},
                            "runtime_id": self.runtime.instance_id,
                        },
                    )
                    if capability == "read" and self.runtime
                    else None,
                )
        except (OSError, ValueError, RuntimeError) as error:
            return _error(_error_code(error), status="blocked", phase="admission") | {
                "operation_id": op
            }
        result: dict[str, Any] = {}
        try:
            if public_count and count_runtime is not None:
                with self._index().record() as state:
                    accepted = state["operations"][op]
                    accepted.update(phase="repairing", version=accepted["version"] + 1)
            self._audit(op, scope, {"phase": "preflight", "capability": capability})
            # A healthy, completely known scope needs no worker action.
            if capability == "count":
                before = self.manager.inspect(scope)
                if before.status != "unknown":
                    result = {
                        "status": "verified",
                        "phase": "complete",
                        "usage_status": before.status,
                        "files": before.files,
                        "bytes": before.bytes,
                        "worker_execution": "not_started",
                        "changed": [],
                    }
                elif not before.failure or before.failure.kind != "access_denied":
                    result = _error(
                        "workspace_not_repairable", status="blocked", phase="preflight"
                    ) | {"usage_status": "unknown", "worker_execution": "not_started"}
            else:
                with suppress(PermissionError):
                    result = self._verify(scope, capability, paths, expected) | {
                        "worker_execution": "not_started",
                        "changed": [],
                    }
            if not result:
                result = (
                    self._worker(scope, capability, paths, op, expected)
                    if expected
                    else self._worker(scope, capability, paths, op)
                )
                if result["status"] == "verified":
                    verification = (
                        self._verify(scope, capability, paths, expected)
                        if expected
                        else self._verify(scope, capability, paths)
                    )
                    result.update(verification)
        except Exception as error:
            result.update(
                _error(
                    _error_code(error),
                    status="partial"
                    if result.get("changed_count") or result.get("changed")
                    else "failed",
                    phase="host_verification" if result else "preparing",
                )
            )
        result["operation_id"] = op
        if result["phase"] != "requires_reconciliation":
            if count_runtime:
                (count,) = self.manager.store.count_attempts(op)
                worker = count.worker_id
                owner = count.runtime_id
            elif capability == "read" and self.runtime is not None:
                (intent,) = self.manager.store.pending_intents(scope.key)
                owner, worker = intent.data["workers"].get(op, (None, None))
            else:
                owner, worker = "", None
            if worker is not None and not (
                (
                    result.get("worker_process_id") == worker
                    and (
                        result.get("resource_state") == "closed"
                        or (
                            result.get("resource_state") == "not_created"
                            and result.get("worker_execution") == "not_started"
                        )
                    )
                )
                or (self.runtime and worker_released(self.runtime, scope.key, op, owner, worker))
            ):
                result.update(
                    status="blocked",
                    phase="requires_reconciliation",
                    error_code=result.get("error_code") or "workspace_worker_outcome_unknown",
                )
        self._audit(op, scope, {"capability": capability, **result})
        if result["phase"] == "requires_reconciliation":
            return result
        terminal = {
            "verified": "verified",
            "partial": "partial",
            "failed": "failed",
            "blocked": "failed",
        }[result["status"]]
        projection = _public(result)
        if public_count and result["status"] != "verified":
            usage = self.manager.inspect(scope)
            if usage.failure and usage.failure.kind == "access_denied":
                # The private receipt retains the original worker failure. The UI may
                # offer its existing single new confirmation for a continuing access fault.
                projection["error_code"] = "workspace_count_reconciled_access_denied"
        self.manager.store.finish_maintenance(
            scope.key,
            scope.binding,
            op,
            attempt=receipt.attempt,
            status=cast(Literal["verified", "partial", "failed"], terminal),
            error=result.get("error_code"),
            count_projection=projection if count_runtime is not None else None,
            resources_settled=True,
        )
        return (result | projection) if public_count else result

    def grant_for_cleanup(self, scope: WorkspaceScope, receipt: Receipt) -> dict[str, Any]:
        """Use the existing user-authorized cleanup receipt. The caller owns physical deletion."""
        if not self.available or receipt.kind != "cleanup" or receipt.status != "running":
            return _error(
                "workspace_cleanup_authorization_required", status="blocked", phase="admission"
            )
        self.manager._validate_path(scope.key, scope.path)
        identity = _key(scope.key, receipt.operation_id, str(receipt.attempt))
        index = self._index()
        ticket = index.root / f"workspace-cleanup-grant-{_key(scope.key)}.json"
        claim = {
            "receipt": receipt.operation_id,
            "attempt": receipt.attempt,
            "binding": asdict(scope.binding),
            "status": "running",
            "phase": "checking",
        }
        try:
            with self.manager._pinned(scope), index.record():
                self.manager.store.validate_running_cleanup(scope.key, scope.binding, receipt)
                if ticket.exists():
                    with ticket.open("rb") as stream:
                        raw = stream.read(256 * 1024 + 1)
                    if len(raw) > 256 * 1024:
                        raise WorkspaceConflict("workspace_recovery_state_invalid")
                    prior = json.loads(raw)
                    if (prior.get("receipt"), prior.get("attempt"), prior.get("binding")) == (
                        receipt.operation_id,
                        receipt.attempt,
                        asdict(scope.binding),
                    ):
                        if prior.get("status") == "running":
                            return _error(
                                "workspace_cleanup_grant_outcome_unknown",
                                status="blocked",
                                phase="requires_reconciliation",
                            )
                        return {
                            k: prior[k]
                            for k in (
                                "status",
                                "phase",
                                "error_code",
                                "usage_status",
                                "changed_count",
                            )
                            if k in prior
                        }
                self._atomic_record(ticket, claim)
        except (OSError, ValueError, WorkspaceConflict) as error:
            return _error(_error_code(error), status="blocked", phase="admission")
        outcome: dict[str, Any] = {}
        stages: list[dict[str, Any]] = []
        try:
            capabilities: tuple[native.Capability, ...] = ("count", "delete")
            for access in capabilities:
                self.manager.store.validate_running_cleanup(scope.key, scope.binding, receipt)
                try:
                    check = self._verify(scope, access, ())
                except PermissionError:
                    check = {"status": "blocked", "failure": {"kind": "access_denied"}}
                if check.get("status") != "verified":
                    # A physical fault other than access denial does not establish
                    # a need for additional rights.
                    if (
                        access == "count"
                        and (check.get("failure") or {}).get("kind") != "access_denied"
                    ):
                        outcome = _error(
                            "workspace_not_repairable", status="blocked", phase="preflight"
                        )
                        break
                    op = f"clean_{identity[:32]}_{access}"
                    applied = self._worker(scope, access, (), op)
                    fact = {
                        k: v for k, v in applied.items() if k not in {"changed", "operation_id"}
                    }
                    fact["changed_count"] = applied.get(
                        "changed_count", len(applied.get("changed", ()))
                    )
                    fact["capability"] = access
                    stages.append(fact)
                    self._atomic_record(
                        index.root / f"workspace-cleanup-{access}-{_key(scope.key)}.json",
                        {
                            "operation_id": op,
                            "receipt": receipt.operation_id,
                            "attempt": receipt.attempt,
                            **applied,
                        },
                    )
                    if applied["status"] != "verified":
                        outcome = applied
                        break
                    check = self._verify(scope, access, ())
                if check.get("status") != "verified":
                    outcome = check
                    break
                if access == "count":
                    claim["usage_status"] = check.get("usage_status")
            else:
                self.manager.store.validate_running_cleanup(scope.key, scope.binding, receipt)
                outcome = {
                    "status": "verified",
                    "phase": "complete",
                    "usage_status": claim["usage_status"],
                }
        except (OSError, ValueError, RuntimeError) as error:
            outcome = _error(
                _error_code(error),
                status="partial" if stages else "failed",
                phase="host_verification",
            )
        changed = sum(stage["changed_count"] for stage in stages)
        if (
            changed
            and outcome["status"] != "verified"
            and outcome["phase"] != "requires_reconciliation"
        ):
            outcome["status"] = "partial"
        summary = {
            k: outcome[k] for k in ("status", "phase", "error_code", "usage_status") if k in outcome
        }
        if "usage_status" in claim:
            summary.setdefault("usage_status", claim["usage_status"])
        summary["changed_count"] = changed
        # The coordinator must retain its original running fence for an unknown
        # worker. This narrower record never completes or replays a deletion.
        self._atomic_record(ticket, {**claim, **summary, "stages": stages})
        return summary
