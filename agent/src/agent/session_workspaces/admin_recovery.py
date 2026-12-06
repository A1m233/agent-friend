"""Explicit administrator confirmation for a previously failed count operation."""

from __future__ import annotations

import ctypes
import json
import logging
import re
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

import portalocker

from . import admin_journal
from .coordination import MaintenanceResult, WorkspaceConflict, workspace_owner
from .manager import WorkspaceScope, WorkspaceUnavailable, workspace_name
from .types import RootBinding

if TYPE_CHECKING:
    from .recovery import WorkspaceRecoveryService

log = logging.getLogger(__name__)

_ADMIN_PROGRESS = {
    "awaiting_elevation": "admin_awaiting_elevation",
    "awaiting_confirmation": "admin_awaiting_confirmation",
    "before_change": "admin_applying",
    "changed": "admin_applying",
}


def _packaged_root() -> Path | None:
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return None
    try:
        from agent_friend_build_identity import (
            BUILD_IDENTITY_JSON,
            INSTALL_PROFILE_JSON,
        )

        identity = json.loads(BUILD_IDENTITY_JSON)
        profile = json.loads(INSTALL_PROFILE_JSON)
        name = profile["dataNamespace"]
        if (
            identity["profileId"] != profile["profileId"]
            or profile["profileId"] not in {"production", "installer-smoke"}
            or not isinstance(name, str)
            or not re.fullmatch("[A-Za-z0-9_-]{1,96}", name)
        ):
            return None
        # CSIDL_APPDATA: token-bound roaming known folder, independent of AF profile overrides.
        folder = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x1A, None, 0, folder) != 0:
            return None
        return Path(folder.value) / name
    except (ImportError, KeyError, TypeError, ValueError, OSError):
        return None


class AdminCountRecovery:
    def __init__(self, service: WorkspaceRecoveryService) -> None:
        self.service = service
        self.manager = service.manager
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def supported(self) -> bool:
        root = _packaged_root()
        return bool(
            root
            and self.manager.state_available
            and self.manager.state_directory == root / "workspace-state"
            and self.manager.workspaces_root == root / "command-workspaces"
        )

    def _scope(self, op: dict[str, Any]) -> WorkspaceScope:
        key = workspace_name(op["session_id"])
        if op["scope_key"] != key:
            raise WorkspaceConflict("workspace_scope_mismatch")
        return WorkspaceScope(key, self.manager.workspaces_root / key, RootBinding(**op["binding"]))

    def eligible(self, op: dict[str, Any]) -> bool:
        if (
            op.get("count_protocol") != 1
            or op["status"] not in {"failed", "partial"}
            or op.get("admin_request_id")
            or not self.supported()
        ):
            return False
        scope = self._scope(op)
        if not self.manager.store.eligible_admin_count(
            scope.key, scope.binding, op["operation_id"]
        ):
            return False
        failure = self.manager.inspect(scope).failure
        return bool(failure and failure.kind == "access_denied")

    @staticmethod
    def _ticket(op: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
        # Only the count branch has user authority in this workflow. Read and
        # delete would require independent selected-file/deletion authorities.
        return {
            "schema_version": 1,
            "request_id": record["request_id"],
            "operation_id": op["operation_id"],
            "attempt": record["attempt"],
            "session_id": op["session_id"],
            "session_key": op["scope_key"],
            "root_binding": op["binding"],
            "capability": "count",
            "selected": [],
            "expires_at_ms": record["expires_ms"],
        }

    def prepare(self, session: str, oid: str, request_key: str) -> dict[str, Any]:
        if not self.supported():
            raise WorkspaceConflict("workspace_admin_unavailable")
        key = str(UUID(request_key))
        index = self.service._index()
        with index.record() as state:
            op = state["operations"].get(oid)
            if not op or op["session_id"] != session:
                raise WorkspaceConflict("workspace_admin_operation_missing")
        scope = self._scope(op)
        try:
            with index.owner(oid), workspace_owner(self.manager.state_directory, scope.key):
                # Repair and normal reconciliation use the same owner/physical scope.
                with index.record() as state:
                    if oid not in state["operations"]:
                        raise WorkspaceConflict("workspace_admin_operation_missing")
                    op = dict(state["operations"][oid])
                record = self.manager.store.admin_count(scope.key, oid)
                if record is None:
                    with self.manager._pinned(scope):
                        if not self.eligible(op):
                            raise WorkspaceConflict("workspace_admin_ineligible")
                        # Pruning holds this index lock and excludes durable pending
                        # admin rows. Keep the original operation alive across the SQL commit.
                        with index.record() as state:
                            if oid not in state["operations"]:
                                raise WorkspaceConflict("workspace_admin_operation_missing")
                            self.manager.store.begin_maintenance(
                                scope.key,
                                scope.binding,
                                oid,
                                kind="maintenance",
                                admin_count=(
                                    uuid4().hex,
                                    key,
                                    time.time_ns() // 1_000_000 + 90_000,
                                    op["version"] + 1,
                                ),
                            )
                    record = self.manager.store.admin_count(scope.key, oid)
                    assert record is not None
                if record["request_key"] != key:
                    raise WorkspaceConflict("workspace_admin_already_requested")
                self.ensure_monitor()
                if (
                    not record["settled"]
                    and record["projection"]["phase"] == "admin_prepared"
                    and record["expires_ms"] > time.time_ns() // 1_000_000
                ):
                    admin_journal.publish_ticket(
                        self.manager.state_directory, self._ticket(op, record)
                    )
                snapshot = self._publish(op, record["projection"])
            # A lost POST response can be retried after Tauri already consumed
            # this ticket. Return the latest native fact using the ordinary GET path.
            return self.get(op) or snapshot
        except portalocker.LockException as err:
            raise WorkspaceConflict("workspace_admin_busy") from err
        except (OSError, WorkspaceUnavailable, ValueError) as err:
            raise WorkspaceConflict("workspace_admin_unavailable") from err

    def _publish(self, op: dict[str, Any], projection: dict[str, Any]) -> dict[str, Any]:
        with self.service._index().record() as state:
            current = state["operations"][op["operation_id"]]
            if current["version"] <= projection["version"]:
                for field in ("error_code", "usage_status", "admin_recovery_available"):
                    current.pop(field, None)
                current.update(projection)
            from .recovery import _public

            return _public(current)

    def get(self, op: dict[str, Any]) -> dict[str, Any] | None:
        scope = self._scope(op)
        store = self.manager.store
        oid = op["operation_id"]
        record = store.admin_count(scope.key, oid)
        if record is None:
            return None
        if record["settled"] or not self.supported():
            return self._publish(op, record["projection"])
        try:
            with workspace_owner(store.directory, scope.key):
                # Another poll may have observed a claim while we acquired the owner.
                latest = store.admin_count(scope.key, oid)
                if latest is None:
                    return None
                record = latest
                if record["settled"]:
                    return self._publish(op, record["projection"])
                ticket = self._ticket(op, record)
                now = time.time_ns() // 1_000_000
                prepared = record["projection"]["phase"] == "admin_prepared"
                try:
                    observed = admin_journal.observe(
                        store.directory,
                        ticket,
                        expire_unclaimed=prepared and now >= record["expires_ms"],
                    )
                except (OSError, ValueError, KeyError, TypeError, WorkspaceConflict):
                    observed = {"terminal": False, "progress": "unverified"}
                terminal: MaintenanceResult | None = None
                if observed is None:
                    if prepared:
                        return self._publish(op, record["projection"])
                    # A journal seen by an earlier GET cannot become proof of no launch.
                    observed = {"terminal": False, "progress": "unverified"}
                if not observed["terminal"]:
                    uncertain = (
                        observed["progress"] == "unverified" or now > record["expires_ms"] + 180_000
                    )
                    update = (
                        {
                            "status": "blocked",
                            "phase": "admin_reconciliation",
                            "error_code": "workspace_admin_outcome_unknown",
                        }
                        if uncertain
                        else {
                            "status": "running",
                            "phase": _ADMIN_PROGRESS.get(observed["progress"], "admin_running")
                            if now < record["expires_ms"]
                            else "admin_running",
                        }
                    )
                elif observed["broker_closed"] is not True or observed["worker_state"] not in {
                    "closed",
                    "not_created",
                    "ended_by_reboot",
                }:
                    update = {
                        "status": "blocked",
                        "phase": "admin_reconciliation",
                        "error_code": "workspace_admin_resources_unverified",
                    }
                else:
                    status = observed["status"]
                    if status in {"applied", "interrupted", "requires_reconciliation"}:
                        # inspect pins the original root binding and reports changed/inaccessible roots as unknown.
                        measured = self.manager.inspect(scope)
                        update = {
                            "status": "verified"
                            if status == "applied" and measured.status != "unknown"
                            else "partial",
                            "phase": "admin_complete",
                            "usage_status": measured.status,
                        }
                        if status != "applied":
                            update["error_code"] = "workspace_admin_outcome_unknown"
                        elif measured.status == "unknown":
                            update["error_code"] = "workspace_admin_host_verification_failed"
                    else:
                        update = {
                            "status": status
                            if status in {"cancelled", "partial", "failed"}
                            else "partial"
                            if status == "requires_reconciliation"
                            else "failed",
                            "phase": "admin_complete",
                            "error_code": observed.get("error_code")
                            or "workspace_admin_incomplete",
                        }
                        if observed["worker_state"] == "closed":
                            update["usage_status"] = self.manager.inspect(scope).status
                    terminal = cast(MaintenanceResult, update["status"])
                projection = store.note_admin_observation(
                    scope.key, scope.binding, oid, record["attempt"], update, terminal=terminal
                )
                return self._publish(op, projection)
        except portalocker.LockException:
            return self._publish(op, record["projection"])

    def ensure_monitor(self) -> None:
        # The card can disappear after confirmation. A finished/expired request
        # must not keep every unrelated host command fenced until the card reopens.
        with self._lock:
            if self._stop.is_set() or (self._thread and self._thread.is_alive()):
                return
            self._thread = threading.Thread(
                target=self._monitor, daemon=True, name="workspace-admin-observer"
            )
            self._thread.start()

    def _monitor(self) -> None:
        while not self._stop.wait(1):
            try:
                pending = self.manager.store.pending_admin_counts()
                with self._lock:
                    if not pending and not self.manager.store.pending_admin_counts():
                        self._thread = None
                        return
            except (OSError, ValueError, KeyError, WorkspaceConflict, WorkspaceUnavailable):
                log.warning("administrator workspace observation unavailable")
                continue
            for _, oid in pending:
                try:
                    with self.service._index().record() as state:
                        op = state["operations"].get(oid)
                    if op:
                        self.get(op)
                except (OSError, ValueError, KeyError, WorkspaceConflict, WorkspaceUnavailable):
                    log.warning("administrator workspace operation observation unavailable")

    def close(self) -> None:
        self._stop.set()
