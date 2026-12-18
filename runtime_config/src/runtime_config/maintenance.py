"""Data-root admission shared by the desktop supervisor, Bridge and local writers.

The lock files live outside every directory replaced by a migration. They are
never unlinked or truncated. The Rust owner takes data.lock exclusively before
issuing a per-operation capability to its maintenance-only Bridge.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import platformdirs
import portalocker
from portalocker.exceptions import AlreadyLocked, LockException

OWNER_ENV = "AGENT_FRIEND_MAINTENANCE_OWNER"


class DataAccessError(RuntimeError):
    """A competing writer, unresolved import or unverifiable owner blocks access."""


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate journal field")
    return result


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _inspect(path: Path) -> os.stat_result | None:
    """Only actual absence is safe. Reject symlinks and Windows reparse points."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError("unsupported maintenance link")
    return info


def _valid_moves(steps: list[object]) -> bool:
    """Match asset_swap::valid_steps before accepting a terminal v2 journal."""
    previous: tuple[bool, str] | None = None
    for step in steps:
        if not isinstance(step, dict) or not _is_digest(step.get("digest")):
            return False
        name, incoming = step.get("name"), step.get("incoming")
        if not isinstance(name, str) or not isinstance(incoming, bool):
            return False
        key = (incoming, name)
        if previous is not None and previous >= key:
            return False
        previous = key
        if name in (
            "sessions",
            "attachments",
            "memory",
            "personas",
            "notification-sounds",
            ".cli_history",
        ):
            continue
        prefix, slash, child = name.partition("/")
        if (
            prefix != "avatar-models"
            or not slash
            or not child
            or child.lower() == "builtin"
            or child.endswith((" ", "."))
            or any(ch in child for ch in "\\/:\0")
        ):
            return False
    return True


def _settled(operation: Path) -> bool:
    journal = operation / "journal.json"
    info = _inspect(journal)
    if info is None:
        # Uncommitted staging is safe. Original files moved out of place without
        # a journal still require manual recovery (native journal::scan).
        return all(_inspect(operation / name) is None for name in ("old", "recovery-discarded"))
    if not stat.S_ISREG(info.st_mode):
        return False
    raw = journal.read_bytes()
    state = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(state, dict) or state.get("phase") not in ("completed", "rolledBack"):
        return False
    version = state.get("schemaVersion")
    if type(version) is not int:
        return False
    if version == 1:
        return True
    # Mirror the native journal's *terminal* checks. A lone phase without the
    # corresponding commit or rollback cursor cannot admit an ordinary writer.
    steps = state.get("steps")
    review = state.get("review")
    completed = state["phase"] == "completed"
    return (
        version == 2
        and state.keys()
        <= {
            "schemaVersion",
            "phase",
            "operationId",
            "backupId",
            "snapshotId",
            "review",
            "steps",
            "moving",
            "cursor",
            "localStep",
        }
        and state.get("operationId") == operation.name
        and re.fullmatch(r"[0-9]{13}-[0-9a-f]{16}", operation.name) is not None
        and _is_digest(state.get("backupId"))
        and _is_digest(state.get("snapshotId"))
        and (
            review is None
            or (isinstance(review, str) and re.fullmatch(r"[0-9a-f]{16}", review) is not None)
        )
        and state.get("moving") is False
        and state.get("localStep") == ("verified" if completed else "files")
        and isinstance(steps, list)
        and type(state.get("cursor")) is int
        and state["cursor"] == (len(steps) if completed else 0)
        and _valid_moves(steps)
    )


def _require_settled(root: Path) -> None:
    try:
        work = root / "migration"
        if _inspect(work) is None:
            return
        for entry in work.iterdir():
            info = _inspect(entry)
            if info is None or (stat.S_ISDIR(info.st_mode) and not _settled(entry)):
                raise DataAccessError("migration_recovery_required")
    except (OSError, ValueError, RecursionError) as exc:
        raise DataAccessError("migration_recovery_required") from exc


def _shared_lock(directory: Path) -> portalocker.Lock:
    _inspect(directory)
    _inspect(directory / "data.lock")
    return portalocker.Lock(
        directory / "data.lock", "a+b", timeout=0, flags=portalocker.LOCK_SH | portalocker.LOCK_NB
    )


@contextmanager
def data_access(root: Path | None = None) -> Iterator[None]:
    """Hold throughout an ordinary writer's lifetime, including its last flush."""
    if root is None:
        # Standalone credentials CLI cannot import agent. Keep this in sync with
        # agent.paths.user_data_dir, including the isolated-test override.
        override = os.environ.get("AGENT_FRIEND_DATA_DIR")
        root = (
            Path(override).expanduser()
            if override
            else Path(platformdirs.user_data_dir("agent-friend", appauthor=False, roaming=True))
        )
    directory = root / ".maintenance"
    with ExitStack() as stack:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            access = _shared_lock(directory)
            access.acquire()
            stack.callback(access.release)
        except AlreadyLocked as exc:
            raise DataAccessError("data_maintenance_in_progress") from exc
        except (LockException, OSError) as exc:
            raise DataAccessError("data_access_unavailable") from exc
        _require_settled(root)
        yield


def _owner_active(directory: Path, digest: bytes) -> bool:
    # A stale marker can survive a crash. Only an actual sharing violation is
    # proof of the exclusive lease. A missing/inaccessible file proves nothing.
    try:
        try:
            with _shared_lock(directory):
                return False
        except AlreadyLocked:
            marker = directory / "owner.sha256"
            info = _inspect(marker)
            return (
                info is not None
                and stat.S_ISREG(info.st_mode)
                and secrets.compare_digest(marker.read_bytes(), digest)
            )
    except (LockException, OSError):
        return False


@contextmanager
def bridge_access(root: Path, *, migration_only: bool) -> Iterator[Callable[[], bool] | None]:
    """Acquire before assembling stores. Only the original owner may mutate during recovery."""
    token = os.environ.pop(OWNER_ENV, None)
    directory = root / ".maintenance"
    with ExitStack() as stack:
        owner = None
        if token is None:
            stack.enter_context(data_access(root))
        else:
            if not migration_only or not token:
                raise DataAccessError("maintenance_owner_invalid")
            digest = hashlib.sha256(token.encode("utf-8")).hexdigest().encode("ascii")

            def verify_owner() -> bool:
                return _owner_active(directory, digest)

            owner = verify_owner
            if not owner():
                raise DataAccessError("maintenance_owner_invalid")
        try:
            _inspect(directory / "bridge.lock")
            bridge = portalocker.Lock(directory / "bridge.lock", "a+b", timeout=0)
            bridge.acquire()
            stack.callback(bridge.release)
        except AlreadyLocked as exc:
            raise DataAccessError("bridge_already_running") from exc
        except (LockException, OSError) as exc:
            raise DataAccessError("bridge_owner_unavailable") from exc
        if owner is not None and not owner():
            raise DataAccessError("maintenance_owner_invalid")
        yield owner
