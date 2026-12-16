"""Session workspace identity, bounded admission and authorized materialization."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import portalocker

from ..paths import workspace_state_dir
from .coordination import (
    MAX_INTENT_BYTES,
    CleanupObservation,
    DatabaseIdentity,
    Receipt,
    ResourceState,
    StateFailure,
    WorkspaceConflict,
    WorkspaceStore,
    workspace_owner,
)
from .types import AccessFailure, FailureKind, RootBinding, relative_location

_NAME = re.compile("session-[0-9a-f]{64}")
log = logging.getLogger(__name__)


def workspace_name(session_id: str) -> str:
    if not session_id:
        raise ValueError("empty session id")
    return "session-" + hashlib.sha256(session_id.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class WorkspacePlan:
    path: Path
    nearest_existing_parent: Path
    parent_binding: RootBinding
    existing_binding: RootBinding | None


@dataclass(frozen=True)
class WorkspaceScope:
    key: str
    path: Path
    binding: RootBinding


class WorkspaceUnavailable(RuntimeError):
    def __init__(self, failure: AccessFailure) -> None:
        self.failure = failure
        # Retain the published error code for unavailable roots on older clients.
        self.code = (
            "session_workspace_unsafe_path"
            if failure.kind == "unsafe_path"
            else "session_workspace_usage_unavailable"
        )
        super().__init__(self.code)


@dataclass(frozen=True)
class _Directory:
    binding: RootBinding
    fd: int | None = None


def _pin_windows(path: Path, expected: RootBinding | None) -> Iterator[_Directory]:
    # The Windows module must not be imported on other platforms.
    from .native import NativeWorkspaceError, pin_root

    with ExitStack() as stack:
        try:
            handle = stack.enter_context(pin_root(path, expected=expected))
        except NativeWorkspaceError as exc:
            if exc.code == "workspace_object_changed":
                raise WorkspaceConflict("workspace_root_changed") from exc
            raise WorkspaceUnavailable(AccessFailure("unsafe_path", ".")) from exc
        yield _Directory(handle.binding)


@contextmanager
def _pin_directory(path: Path, expected: RootBinding | None = None) -> Iterator[_Directory]:
    if os.name == "nt":
        yield from _pin_windows(path, expected)
        return
    # Traverse relative to open directory descriptors so a changed parent cannot
    # redirect creation through a symlink. Windows pins the whole chain natively.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW  # type: ignore[attr-defined]
    with ExitStack() as stack:
        fd = os.open(path.anchor, flags)
        stack.callback(os.close, fd)
        for part in path.parts[1:]:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        info = os.fstat(fd)
        binding = RootBinding(info.st_dev, info.st_ino.to_bytes(16, "little").hex())
        if expected is not None and binding != expected:
            raise WorkspaceConflict("workspace_root_changed")
        yield _Directory(binding, fd)
        if not os.path.samestat(path.lstat(), info):
            raise WorkspaceConflict("workspace_root_changed")


@contextmanager
def _binding_errors() -> Iterator[None]:
    """A failed lookup cannot prove the root identity or authorize a repair."""
    try:
        yield
    except OSError as exc:
        kind: FailureKind
        if isinstance(exc, PermissionError):
            kind = "access_denied"
        elif isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            kind = "changed"
        elif exc.errno == errno.ELOOP:
            kind = "unsafe_path"
        else:
            kind = "io_error"
        failure = AccessFailure(kind, None, getattr(exc, "winerror", None), exc.errno)
        raise WorkspaceUnavailable(failure) from exc


def _missing(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


class WorkspaceManager:
    def __init__(self, workspaces_root: Path, state_root: Path | None = None) -> None:
        self.workspaces_root = workspaces_root.absolute()
        state = (state_root or workspace_state_dir(self.workspaces_root.parent)).absolute()
        self.state_directory = state
        if ".." in self.workspaces_root.parts:
            raise ValueError("workspace root must be canonical")
        self._store: WorkspaceStore | None = None
        self._state_error: WorkspaceConflict | None = None
        self._open_lock = threading.Lock()
        self._on_reopen: list[Callable[[WorkspaceStore], Callable[[], None]]] = []
        try:
            if (
                ".." in state.parts
                or self.workspaces_root.is_relative_to(state)
                or state.is_relative_to(self.workspaces_root)
            ):
                raise ValueError("workspace storage and private state must be separate")
            self._store = WorkspaceStore(state)
        except (OSError, ValueError, WorkspaceConflict) as exc:
            # The application can still serve chat and verified attachment
            # reads. Every mutation must obtain the typed store below.
            self._record_failure(exc)

    def _record_failure(self, error: Exception, source: DatabaseIdentity | None = None) -> None:
        # Retain only the cause and source identity. Saving exception tracebacks
        # across repeated failed opens would also retain each previous attempt.
        if isinstance(error, WorkspaceConflict):
            problem = WorkspaceConflict(
                error.code,
                state_reason=error.state_reason or "unavailable",
                database_identity=source or error.database_identity,
            )
        else:
            denied = isinstance(error, PermissionError)
            problem = WorkspaceConflict(
                "workspace_state_unavailable",
                state_reason="access_denied" if denied else "unavailable",
            )
        self._state_error = problem
        log.warning("workspace state unavailable reason=%s", problem.state_reason)

    @property
    def state_failure(self) -> StateFailure | None:
        error = self._state_error
        return error.state_reason if error is not None else None

    def attach_recovery(self, prepare: Callable[[WorkspaceStore], Callable[[], None]]) -> None:
        """Validate outstanding reservations before publication, start observers afterwards."""
        with self._open_lock:
            if self._store is None:
                if self.state_failure == "busy":
                    self._on_reopen.append(prepare)
                return
            try:
                activate = prepare(self._store)
            except WorkspaceConflict as exc:
                if exc.state_reason != "busy":
                    raise
                # The database opened but another writer interrupted ownership
                # reconciliation. Apply the same retry gate as a busy open.
                self._on_reopen.append(prepare)
                self._record_failure(exc, self._store.database_identity)
                self._store = None
                return
        activate()

    def _retry_busy(self, error: WorkspaceConflict) -> None:
        # Only the first caller for this failed attempt probes the original source.
        # Concurrent callers share its result, including another SQLITE_BUSY.
        if error.database_identity is None or not self._open_lock.acquire(timeout=5):
            return
        try:
            if self._state_error is not error:
                return
            try:
                store = WorkspaceStore(self.state_directory, reopen=error.database_identity)
                observers = [prepare(store) for prepare in self._on_reopen]
            except (OSError, ValueError, WorkspaceConflict) as exc:
                self._record_failure(exc, error.database_identity)
                return
            self._on_reopen.clear()
            self._store = store
            self._state_error = None
        finally:
            self._open_lock.release()
        log.info("workspace state reopened after busy")
        for activate in observers:
            activate()

    @property
    def state_available(self) -> bool:
        return self._store is not None

    @property
    def store(self) -> WorkspaceStore:
        error = self._state_error
        if error is not None and error.state_reason == "busy":
            self._retry_busy(error)
        store = self._store
        if store is None:
            raise WorkspaceConflict(
                "workspace_state_unavailable", state_reason=self.state_failure
            ) from self._state_error
        return store

    def _validate_path(self, key: str, path: Path) -> None:
        if not _NAME.fullmatch(key) or path != self.workspaces_root / key:
            raise WorkspaceConflict("workspace_scope_mismatch")

    def _validate_plan(self, plan: WorkspacePlan) -> None:
        self._validate_path(plan.path.name, plan.path)
        if (
            plan.nearest_existing_parent not in plan.path.parents
            or ".." in plan.nearest_existing_parent.parts
            or (
                plan.existing_binding is not None
                and plan.nearest_existing_parent != plan.path.parent
            )
        ):
            raise WorkspaceConflict("workspace_scope_mismatch")

    def plan(self, session_id: str) -> WorkspacePlan:
        path = self.workspaces_root / workspace_name(session_id)
        with _binding_errors():
            parent = next(p for p in path.parents if not _missing(p))
            with _pin_directory(parent) as anchor:
                if _missing(path):
                    return WorkspacePlan(path, parent, anchor.binding, None)
                with _pin_directory(path) as root:
                    return WorkspacePlan(path, parent, anchor.binding, root.binding)

    @contextmanager
    def _pinned(self, scope: WorkspaceScope) -> Iterator[None]:
        self._validate_path(scope.key, scope.path)
        with ExitStack() as pins:
            # Only a failure to acquire a pin belongs to workspace binding.
            # The caller owns any I/O errors from the body of its operation.
            with _binding_errors():
                pins.enter_context(_pin_directory(scope.path, scope.binding))
            yield

    def ensure(self, plan: WorkspacePlan) -> WorkspaceScope:
        """Materialize only after authorization. A competing creation requires a fresh plan."""
        self._validate_plan(plan)
        path = plan.path
        if plan.existing_binding is not None:
            scope = WorkspaceScope(path.name, path, plan.existing_binding)
            with (
                _binding_errors(),
                _pin_directory(plan.nearest_existing_parent, plan.parent_binding),
                self._pinned(scope),
            ):
                self.store.snapshot(scope.key, scope.binding)
                return scope
        with _binding_errors(), ExitStack() as pins:
            current = plan.nearest_existing_parent
            directory = pins.enter_context(_pin_directory(current, plan.parent_binding))
            with self.store.inspection(path.name, None):
                for part in path.relative_to(current).parts:
                    current = current / part
                    try:
                        if directory.fd is None:
                            current.mkdir()
                        else:
                            os.mkdir(part, mode=0o700, dir_fd=directory.fd)
                    except FileExistsError as exc:
                        raise WorkspaceConflict("workspace_root_changed") from exc
                    directory = pins.enter_context(_pin_directory(current))
            # Keep the newly created object pinned until its identity is durable.
            with self.store.materialization(path.name, directory.binding):
                pass
            return WorkspaceScope(path.name, path, directory.binding)

    @contextmanager
    def bound_scope(self, session_id: str) -> Iterator[WorkspaceScope]:
        """Pin an existing root for the duration of the caller's operation."""
        path = self.workspaces_root / workspace_name(session_id)
        with _pin_directory(path) as obj:
            scope = WorkspaceScope(path.name, path, obj.binding)
            self.store.snapshot(scope.key, scope.binding)
            yield scope

    @contextmanager
    def verified_read_scope(self, plan: WorkspacePlan) -> Iterator[None]:
        """Bind an existing root for content independently verified by its consumer.

        This does not confer permission to write, repair or register a command.
        """
        self._validate_plan(plan)
        if plan.existing_binding is None:
            raise WorkspaceConflict("workspace_root_missing")
        with (
            _pin_directory(plan.nearest_existing_parent, plan.parent_binding),
            _pin_directory(plan.path, plan.existing_binding),
        ):
            yield

    def scope_for_path(self, path: Path) -> WorkspaceScope | None:
        """Map the actual target of an explicit working directory or additional root."""
        if not path.is_absolute() or ".." in path.parts:
            raise WorkspaceConflict("workspace_noncanonical_path")
        if self.workspaces_root.is_relative_to(path):
            raise WorkspaceConflict("workspace_scope_ambiguous")
        if not path.is_relative_to(self.workspaces_root):
            # Do not accept an outside alias as evidence that an otherwise
            # unregistered command cannot write to a managed root.
            actual = path.resolve(strict=False)
            if actual.is_relative_to(self.workspaces_root) or self.workspaces_root.is_relative_to(
                actual
            ):
                raise WorkspaceConflict("workspace_scope_ambiguous")
            return None
        key, *tail = path.relative_to(self.workspaces_root).parts
        if os.name == "nt":
            key = key.lower()
        if not _NAME.fullmatch(key):
            return None
        root = self.workspaces_root / key
        with _binding_errors(), _pin_directory(root) as obj:
            current = root
            if tail:
                relative_location("/".join(tail))
            for part in tail:
                current = current / part
                try:
                    info = current.lstat()
                except FileNotFoundError:
                    break
                if (
                    stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or (
                        not stat.S_ISDIR(info.st_mode)
                        and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
                    )
                ):
                    raise WorkspaceConflict("workspace_scope_ambiguous")
            self.store.snapshot(key, obj.binding)
            return WorkspaceScope(key, root, obj.binding)

    def preflight(self, target: WorkspacePlan | WorkspaceScope) -> None:
        """Check the approved object and conflicting maintenance without reading its children."""
        if isinstance(target, WorkspacePlan):
            self._validate_plan(target)
            with (
                _binding_errors(),
                _pin_directory(target.nearest_existing_parent, target.parent_binding),
            ):
                if target.existing_binding is None:
                    with self.store.inspection(target.path.name, None):
                        if not _missing(target.path):
                            raise WorkspaceConflict("workspace_root_changed")
                    return
                self.preflight(
                    WorkspaceScope(target.path.name, target.path, target.existing_binding)
                )
            return
        with self._pinned(target), self.store.inspection(target.key, target.binding):
            pass

    def use(
        self,
        scope: WorkspaceScope,
        operation_id: str,
        domain: str,
        relative_roots: Iterable[str],
        *,
        runtime_instance_id: str | None = None,
    ) -> None:
        with self._pinned(scope):
            self.store.begin_use(
                scope.key,
                scope.binding,
                operation_id,
                domain=domain,
                roots=relative_roots,
                runtime_instance_id=runtime_instance_id,
            )

    def finish_use(
        self, scope: WorkspaceScope, operation_id: str, resource_state: ResourceState
    ) -> None:
        # Close against the *registered* identity even if the object was lost.
        self._validate_path(scope.key, scope.path)
        self.store.finish_use(scope.key, scope.binding, operation_id, resource_state=resource_state)

    @contextmanager
    def materialization(self, scope: WorkspaceScope) -> Iterator[None]:
        """Serialize publication on the bound root. The publisher verifies its own target."""
        with self._pinned(scope), self.store.materialization(scope.key, scope.binding):
            yield

    def begin_cleanup(self, scope: WorkspaceScope, operation_id: str) -> Receipt:
        with self._pinned(scope):
            return self.store.begin_maintenance(
                scope.key, scope.binding, operation_id, kind="cleanup"
            )

    @contextmanager
    def deleting_session(
        self,
        session_id: str,
        *,
        session_exists: Callable[[], bool],
        grant_for_cleanup: Callable[[WorkspaceScope, Receipt], Mapping[str, object]] | None = None,
    ) -> Iterator[None]:
        """Fence new writes before the caller removes the logical session.

        A durable running receipt needs reconciliation after a crash. No read
        or restart of this class replays a deletion.
        """
        plan = self.plan(session_id)
        key = plan.path.name
        owner = workspace_owner(self.store.directory, key)
        try:
            owner.acquire()
        except portalocker.LockException as exc:
            raise WorkspaceConflict("workspace_maintenance_in_progress") from exc
        try:
            with self._deleting_session(session_id, plan, session_exists, grant_for_cleanup):
                yield
        finally:
            owner.release()

    @contextmanager
    def _deleting_session(
        self,
        session_id: str,
        plan: WorkspacePlan,
        session_exists: Callable[[], bool],
        grant_for_cleanup: Callable[[WorkspaceScope, Receipt], Mapping[str, object]] | None,
    ) -> Iterator[None]:
        key = plan.path.name
        operation = f"delete:{key}"
        intent = {
            "session_id": session_id,
            "binding": asdict(plan.existing_binding) if plan.existing_binding else None,
            "parent": asdict(plan.parent_binding),
            "anchor_depth": len(plan.path.relative_to(plan.nearest_existing_parent).parts),
            "phase": "logical",
            "workers": {},
        }

        def still_present() -> bool:
            try:
                return session_exists()
            except Exception:
                return False

        if plan.existing_binding is None:

            def confirm_absent() -> None:
                with _pin_directory(plan.nearest_existing_parent, plan.parent_binding):
                    if not _missing(plan.path):
                        raise WorkspaceConflict("workspace_root_changed")

            self.store.begin_absent_cleanup(key, operation, confirm_absent, intent=intent)
            try:
                # The durable reservation now excludes all governed writers,
                # including an unscoped host that could have finished during the first inspection.
                confirm_absent()
                yield
            except Exception:
                self.store.finish_absent_cleanup(
                    key,
                    operation,
                    outcome="logical_delete_failed"
                    if still_present()
                    else "logical_delete_unconfirmed",
                )
                raise
            try:
                self.store.update_intent(key, operation, 1, phase="logical_complete")
                confirm_absent()
            except (OSError, ValueError, WorkspaceConflict, WorkspaceUnavailable):
                self.store.finish_absent_cleanup(key, operation, outcome="unverified")
            else:
                self.store.finish_absent_cleanup(key, operation, outcome="absent")
            return
        scope = WorkspaceScope(key, plan.path, plan.existing_binding)
        with self._pinned(scope):
            receipt = self.store.begin_maintenance(
                key, scope.binding, operation, kind="cleanup", intent=("cleanup", intent)
            )
            try:
                yield
            except Exception:
                present = still_present()
                self.store.finish_maintenance(
                    key,
                    scope.binding,
                    operation,
                    attempt=receipt.attempt,
                    status="cancelled" if present else "failed",
                    error="session_delete_failed" if present else "session_delete_unconfirmed",
                    cleanup=CleanupObservation("logical_delete_failed" if present else "failed", 0),
                )
                raise
        # Holding a no-delete handle to the root here would block Windows
        # disposition. The cleaner acquires its own bound parent and DELETE handle.
        self.store.update_intent(key, operation, receipt.attempt, phase="physical", removed_count=0)
        observed, error = self._observe_removal(scope)
        if (
            grant_for_cleanup is not None
            and os.name == "nt"
            and observed.outcome in {"partial", "failed"}
            and error == "workspace_cleanup_access_denied"
            and observed.native_error == 5
            and not observed.pending
        ):
            observed = replace(observed, grant_status="requested", first_native_error=5)
            self.store.note_cleanup_grant(
                key, scope.binding, receipt, error=error, cleanup=observed
            )
            self.store.update_intent(
                key,
                operation,
                receipt.attempt,
                phase="grant",
                pending=None,
                removed_count=observed.removed_count,
            )
            try:
                grant = grant_for_cleanup(scope, receipt)
            except Exception:
                # A worker may already have started. Retain the running receipt even across restart.
                grant = {}
            status = grant.get("status")
            code = grant.get("error_code")
            grant_error = (
                code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,96}", code) else None
            )
            if (
                grant.get("phase") == "requires_reconciliation"
                or grant.get("worker_execution") == "unknown"
                or status not in ("verified", "failed", "partial", "blocked")
            ):
                self.store.note_cleanup_grant(
                    key,
                    scope.binding,
                    receipt,
                    error=error,
                    cleanup=replace(
                        observed,
                        grant_status="unverified",
                        grant_error=grant_error or "workspace_cleanup_grant_outcome_unknown",
                    ),
                )
                return
            if status == "verified":
                self.store.validate_running_cleanup(key, scope.binding, receipt)
                self.store.update_intent(
                    key,
                    operation,
                    receipt.attempt,
                    phase="physical",
                    pending=None,
                    removed_count=observed.removed_count,
                )
                retried, error = self._observe_removal(scope)
                count = (
                    observed.removed_count + retried.removed_count
                    if observed.removed_count is not None and retried.removed_count is not None
                    else None
                )
                observed = replace(
                    retried,
                    outcome="partial"
                    if observed.outcome == "partial" and retried.outcome == "failed"
                    else retried.outcome,
                    removed_count=count,
                    grant_status="verified",
                    first_native_error=5,
                )
            else:
                observed = replace(observed, grant_status="rejected", grant_error=grant_error)
        if observed.outcome in {"absent", "complete"}:
            self.store.finish_maintenance(
                key,
                scope.binding,
                operation,
                attempt=receipt.attempt,
                status="verified",
                cleanup=observed,
            )
        else:
            self.store.finish_maintenance(
                key,
                scope.binding,
                operation,
                attempt=receipt.attempt,
                status="partial" if observed.outcome == "partial" else "failed",
                error=error or "workspace_cleanup_unconfirmed",
                cleanup=observed,
            )

    def _remove_workspace(self, scope: WorkspaceScope) -> tuple[CleanupObservation, str | None]:
        if os.name == "nt":
            from .safe_cleanup import remove_workspace

            intents = self.store.pending_intents(scope.key)

            if (
                len(intents) != 1
                or intents[0].kind != "cleanup"
                or intents[0].operation_id != f"delete:{scope.key}"
                or intents[0].data["phase"] != "physical"
                or intents[0].data["binding"] != asdict(scope.binding)
                or intents[0].data.get("pending") is not None
            ):
                raise WorkspaceConflict("workspace_cleanup_unverified")
            current = intents[0]
            base = current.data.get("removed_count")

            def record_pending(pending: dict[str, object], removed: int) -> bool:
                count = base + removed if base is not None else None
                # Use the same JSON representation as the store, including
                # the retained owner/worker facts and escaped Unicode names.
                data = dict(current.data, removed_count=count, pending=pending)
                if len(json.dumps(data)) > MAX_INTENT_BYTES:
                    return False
                self.store.update_intent(
                    scope.key,
                    current.operation_id,
                    current.attempt,
                    removed_count=count,
                    pending=pending,
                )
                return True

            result = remove_workspace(
                scope.path,
                scope.binding,
                expected_parent=RootBinding(**current.data["parent"]),
                record_pending=record_pending,
            )
            return CleanupObservation(
                result.status,
                result.removed_count,
                result.failure.winerror if result.failure else None,
                result.pending is not None,
            ), result.failure.code if result.failure else None

        # Retain the POSIX descriptor-based rmtree boundary. The exclusive
        # workspace receipt fences governed writers; POSIX does not promise
        # Windows file-disposition semantics for a non-cooperating external writer.
        if not shutil.rmtree.avoids_symlink_attacks:
            return CleanupObservation("failed", 0), "workspace_cleanup_unsupported"
        started = False
        try:
            with _pin_directory(scope.path.parent) as parent:
                assert parent.fd is not None
                with _pin_directory(scope.path, scope.binding):
                    pass
                started = True
                shutil.rmtree(scope.key, dir_fd=parent.fd)
                if not _missing(scope.path):
                    return CleanupObservation(
                        "partial", None, pending=True
                    ), "workspace_object_changed"
        except FileNotFoundError as exc:
            if not started:
                return CleanupObservation("absent", 0), None
            return CleanupObservation("partial", None, exc.errno, True), "workspace_object_changed"
        except OSError as exc:
            return CleanupObservation(
                "partial" if started else "failed",
                None if started else 0,
                exc.errno,
            ), "workspace_cleanup_access_denied" if isinstance(
                exc, PermissionError
            ) else "workspace_cleanup_io_error"
        return CleanupObservation("complete", None), None

    def _observe_removal(self, scope: WorkspaceScope) -> tuple[CleanupObservation, str | None]:
        try:
            return self._remove_workspace(scope)
        except (OSError, ValueError, RuntimeError) as exc:
            return CleanupObservation(
                "failed", None, getattr(exc, "winerror", None), True
            ), "workspace_cleanup_unconfirmed"
