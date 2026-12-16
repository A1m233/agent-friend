"""Observe existing administrator receipts without issuing new recovery tickets."""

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
                        # Resource closure permits release of the original
                        # reservation. Even "applied" does not prove host access.
                        update = {
                            "status": "partial",
                            "phase": "admin_complete",
                            "error_code": "workspace_admin_outcome_unknown",
                        }
                    else:
                        update = {
                            "status": status
                            if status in {"cancelled", "partial", "failed"}
                            else "failed",
                            "phase": "admin_complete",
                            "error_code": observed.get("error_code")
                            or "workspace_admin_incomplete",
                        }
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

    def recheck(self) -> None:
        if not self.supported():
            return
        for _, oid in self.manager.store.pending_admin_counts():
            try:
                with self.service._index().record() as state:
                    op = state["operations"].get(oid)
                if op:
                    self.get(op)
            except (OSError, ValueError, KeyError, WorkspaceConflict, WorkspaceUnavailable):
                log.warning("administrator workspace operation observation unavailable")

    def _monitor(self) -> None:
        while not self._stop.wait(1):
            try:
                self.recheck()
                with self._lock:
                    if not self.manager.store.pending_admin_counts():
                        return
            except (OSError, ValueError, KeyError, WorkspaceConflict, WorkspaceUnavailable):
                log.warning("administrator workspace observation unavailable")

    def close(self) -> None:
        self._stop.set()
