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
from .manager import WorkspaceManager, WorkspaceScope, workspace_name
from .types import RootBinding, relative_location

if TYPE_CHECKING:
    from ..command_runtime import CommandProcessSnapshot, CommandRuntime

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
    def locked(self) -> Iterator[None]:
        """Serialize legacy projection and grant publication across versions."""
        lock = portalocker.Lock(
            self.root / "workspace-recoveries.lock",
            mode="a+b",
            timeout=3.0,
            flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
        )
        try:
            with lock:
                yield
        except (portalocker.LockException, OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise WorkspaceConflict("workspace_recovery_state_unavailable") from exc

    @contextmanager
    def record(self) -> Iterator[dict[str, Any]]:
        with self.locked():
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

    def owner(self, operation: str) -> portalocker.Lock:
        if not re.fullmatch(r"wrec_[a-f0-9]{32}", operation):
            raise WorkspaceConflict("workspace_recovery_state_invalid")
        return portalocker.Lock(
            self.root / f".recovery-{operation}.lock",
            mode="a+b",
            timeout=0,
            flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
        )


class WorkspaceRecoveryService:
    # The runtime can prove descendant closure from its owned Windows Job.
    # POSIX root/pipe exit cannot settle a durable workspace writer reservation.
    _tracks_owned_jobs = sys.platform == "win32"

    def __init__(self, manager: WorkspaceManager, runtime: CommandRuntime | None) -> None:
        self.manager = manager
        self.runtime = runtime
        self._journal: _Journal | None = None
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="workspace-recovery")
        self._lock = threading.RLock()
        self._closed = False
        self._startup_reconciliation_error: str | None = None
        self._uses: dict[str, tuple[tuple[WorkspaceScope, ...], bool, ExitStack]] = {}
        # Preserve live pin handles when process/start or process/wait was ambiguous.
        self._uncertain: dict[str, ExitStack] = {}
        self._worker_closed: dict[str, threading.Event] = {}
        self._admin = AdminCountRecovery(self)
        if self._tracks_owned_jobs and runtime is not None:
            runtime.add_evidence_listener(self._observe)
        manager.attach_recovery(self._prepare_store)

    def _prepare_store(self, store: WorkspaceStore) -> Callable[[], None]:
        """Apply the same ownership checks at startup and after a transient outage."""
        pending: tuple[str, ...] = ()
        intents = False
        if not self._closed and self._tracks_owned_jobs and self.runtime is not None:
            try:
                store.reconcile_command_uses(self.runtime.prior_command_records())
                pending = tuple(a.operation_id for a in store.count_attempts())
                intents = bool(store.pending_intents())
            except WorkspaceConflict as exc:
                if exc.state_reason == "busy" or not self.manager.state_available:
                    # Do not publish a reopened store until its old reservations
                    # have been checked. Never guess an unavailable owner's state.
                    raise
                if exc.code == "workspace_state_unavailable":
                    self._startup_reconciliation_error = exc.code
                log.warning("workspace command-use reconciliation unavailable")
        self._journal = _Journal(store.directory, store)

        def activate() -> None:
            with self._lock:
                if self._closed:
                    return
                if pending:
                    self._executor.submit(self._reconcile_counts, pending)
                if intents:
                    self._executor.submit(self._reconcile_intents)
            try:
                if self._admin.supported() and store.pending_admin_counts():
                    self._admin.ensure_monitor()
            except WorkspaceConflict:
                log.warning("workspace administrator receipts unavailable")

        return activate

    @property
    def available(self) -> bool:
        return bool(
            self._tracks_owned_jobs
            and not self._closed
            and self.runtime is not None
            and self.runtime.available
            and self.runtime.windows_sandbox_ready
            and self._has_journal()
        )

    def _has_journal(self) -> bool:
        try:
            self._index()
        except WorkspaceConflict:
            return False
        return True

    def _index(self) -> _Journal:
        # The manager also attaches this service when it reopens.
        store = self.manager.store
        if (
            self._journal is None
            or self._journal.store is None
            or self._journal.store.database_identity != store.database_identity
        ):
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

    def require_reconciled_store(self) -> None:
        """Reopen a transiently unavailable store before projecting maintenance state."""
        self._index()
        if self._startup_reconciliation_error:
            raise WorkspaceConflict(self._startup_reconciliation_error)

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
        # An older process may have committed the administrator reservation
        # before updating this index. Always prefer that durable receipt.
        if modern:
            admin = self._admin.get(op)
            if admin is not None:
                return admin
        if op["status"] == "running" or op["phase"] == "requires_reconciliation":
            op = self._reconcile_count_for_read(index, operation_id, scope, modern=modern)
        snapshot = _public(op)
        if modern and op["status"] != "running" and op["phase"] != "requires_reconciliation":
            self.manager.store.acknowledge_count(operation_id)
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
                            "error_code": "workspace_count_not_dispatched",
                        }
                    if result is None:
                        result = _error(
                            "workspace_recovery_outcome_unknown",
                            status="blocked",
                            phase="requires_reconciliation",
                        )
                    result = _public(result)
                    if any(op.get(k) != v for k, v in result.items()):
                        op.pop("error_code", None)
                        op.pop("usage_status", None)
                        op.update(result, version=op["version"] + 1)
        except portalocker.LockException:
            with index.record() as data:
                op = data["operations"][operation_id]
        return op

    def track_process(self, scopes: ScopeInput, process_id: str, domain: str) -> None:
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
                    self.manager.use(scope, process_id, domain, roots, runtime_instance_id=owner)
                    registered.append(scope)
                self._uses[process_id] = (tuple(registered), global_host, pins)
            except Exception:
                self._uses[process_id] = (tuple(registered), global_host, pins)
                self._finish(
                    process_id, "not_created"
                )  # failed registration precedes process/start
                raise

    def _finish(self, process_id: str, state: Literal["closed", "not_created"]) -> None:
        with self._lock:
            registration = self._uses.get(process_id)
            if registration is None:
                return
            scopes, host, pins = registration
            for scope in scopes:
                self.manager.finish_use(scope, process_id, state)
            if host:
                self.manager.store.finish_host_use(process_id, resource_state=state)
            pins.close()
            self._uses.pop(process_id, None)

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
            self._finish(process.process_id, "closed")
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
                        self._executor.submit(self._reconcile_intents, process.session_id)

    def close(self) -> None:
        self._admin.close()
        with self._lock:
            self._closed = True
            self._executor.shutdown(wait=False)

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
            # The historical "count" grant is now exclusive to cleanup. Check
            # directory traversal without requesting file contents or measuring
            # usage. The delete phase verifies each handle before any removal.
            from .safe_cleanup import MAX_DEPTH, MAX_ENTRIES, MAX_SECONDS, _entries

            access: native.Access = "list" if capability == "count" else "remove"
            deadline, count = time.monotonic() + MAX_SECONDS, 1
            with ExitStack() as pins, native.pin_root(scope.path.parent) as parent:
                root = pins.enter_context(
                    native.pin_relative(parent, scope.path.name, directory=True, access=access)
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
                        if capability == "count" and not is_directory:
                            native.verify_file_attributes(directory, name, identity)
                            continue
                        item = pins.enter_context(
                            native.pin_relative(
                                directory, name, directory=is_directory, access=access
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
        capability: native.Capability,
        selected: Iterable[str] = (),
        expected_selected: Mapping[str, RootBinding] | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Recover only explicitly selected reads. Cleanup has its own authorization."""
        op = operation_id or "wrec_" + uuid4().hex
        if capability != "read":
            return _error(
                "workspace_cleanup_authorization_required", status="blocked", phase="admission"
            ) | {"operation_id": op}
        paths = tuple(relative_location(path) for path in selected)
        if not _OP.fullmatch(op) or not paths or len(paths) > 4096:
            raise ValueError("invalid internal workspace maintenance request")
        expected = dict(expected_selected or {})
        if set(expected) != set(paths) or any(
            not isinstance(binding, RootBinding) or binding.volume != scope.binding.volume
            for binding in expected.values()
        ):
            return _error(
                "workspace_selection_identity_required", status="blocked", phase="admission"
            ) | {"operation_id": op}
        if not self.available or self.runtime is None:
            return _error("workspace_recovery_unavailable", status="blocked") | {"operation_id": op}
        try:
            if self.manager.store.pending_intents(scope.key):
                self.reconcile_read(scope.key)
            with count_owner(self.manager.store.directory, scope.key):
                result = self._repair_read(scope, paths, expected, op, self.runtime)
            if result.get("phase") == "requires_reconciliation":
                self.reconcile_read(scope.key)
            return result
        except portalocker.LockException:
            return _error(
                "workspace_maintenance_in_progress", status="blocked", phase="admission"
            ) | {"operation_id": op}

    def _repair_read(
        self,
        scope: WorkspaceScope,
        paths: tuple[str, ...],
        expected: Mapping[str, RootBinding],
        op: str,
        runtime: CommandRuntime,
    ) -> dict[str, Any]:
        self.manager._validate_path(scope.key, scope.path)
        try:
            with self.manager._pinned(scope):
                receipt = self.manager.store.begin_maintenance(
                    scope.key,
                    scope.binding,
                    op,
                    kind="maintenance",
                    intent=(
                        "read",
                        {
                            "binding": asdict(scope.binding),
                            "selected": {k: asdict(v) for k, v in expected.items()},
                            "workers": {},
                            "runtime_id": runtime.instance_id,
                        },
                    ),
                )
        except (OSError, ValueError, RuntimeError) as error:
            return _error(_error_code(error), status="blocked", phase="admission") | {
                "operation_id": op
            }
        result: dict[str, Any] = {}
        try:
            self._audit(op, scope, {"phase": "preflight", "capability": "read"})
            with suppress(PermissionError):
                result = self._verify(scope, "read", paths, expected) | {
                    "worker_execution": "not_started",
                    "changed": [],
                }
            if not result:
                result = self._worker(scope, "read", paths, op, expected)
                if result["status"] == "verified":
                    result.update(self._verify(scope, "read", paths, expected))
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
            (intent,) = self.manager.store.pending_intents(scope.key)
            owner, worker = intent.data["workers"].get(op, (None, None))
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
                or worker_released(runtime, scope.key, op, owner, worker)
            ):
                result.update(
                    status="blocked",
                    phase="requires_reconciliation",
                    error_code=result.get("error_code") or "workspace_worker_outcome_unknown",
                )
        self._audit(op, scope, {"capability": "read", **result})
        if result["phase"] == "requires_reconciliation":
            return result
        terminal = {
            "verified": "verified",
            "partial": "partial",
            "failed": "failed",
            "blocked": "failed",
        }[result["status"]]
        self.manager.store.finish_maintenance(
            scope.key,
            scope.binding,
            op,
            attempt=receipt.attempt,
            status=cast(Literal["verified", "partial", "failed"], terminal),
            error=result.get("error_code"),
            resources_settled=True,
        )
        return result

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
            with self.manager._pinned(scope), index.locked():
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
                except PermissionError as exc:
                    # Windows sharing violations can surface as PermissionError.
                    # Only an access denial justifies requesting additional rights.
                    if getattr(exc, "winerror", None) not in (None, 5):
                        raise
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
            else:
                self.manager.store.validate_running_cleanup(scope.key, scope.binding, receipt)
                outcome = {"status": "verified", "phase": "complete"}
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
        summary = {k: outcome[k] for k in ("status", "phase", "error_code") if k in outcome}
        summary["changed_count"] = changed
        # The coordinator must retain its original running fence for an unknown
        # worker. This narrower record never completes or replays a deletion.
        self._atomic_record(ticket, {**claim, **summary, "stages": stages})
        return summary
