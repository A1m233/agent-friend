"""Keyed, authoritative session management records, kept apart from the directory."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from ..approvals.models import SessionApprovalMode, SessionApprovalModeState
from .errors import SessionCorruptError, SessionPersistError
from .events import Event
from .management.database import ManagementDatabase, _present, _unique_fields

_CHANGE_LIMIT = 4096
_MODES = ("per_request", "session_auto", "auto_review")
_SCHEMA = """
CREATE TABLE metadata (
    sid TEXT PRIMARY KEY NOT NULL,
    title TEXT,
    archived TEXT,
    mode TEXT NOT NULL CHECK(mode IN ('per_request','session_auto','auto_review')),
    version INTEGER NOT NULL CHECK(version>=0 AND typeof(version)='integer'),
    owner TEXT,
    deleted INTEGER NOT NULL CHECK(deleted IN (0,1)),
    CHECK(mode='per_request' OR (version>0 AND owner IS NOT NULL AND deleted=0))
) WITHOUT ROWID
"""
_SELECT = "SELECT sid,title,archived,mode,version,owner,deleted FROM metadata"
_PUT = "INSERT OR REPLACE INTO metadata VALUES(?,?,?,?,?,?,?)"
type MetadataCursor = tuple[str, int]


@dataclass(frozen=True)
class SessionMetadata:
    """Management settings. Display data alone cannot confer a grant."""

    display_title: str | None = None
    archived_at: datetime | None = None
    approval_mode: SessionApprovalMode = "per_request"
    approval_mode_version: int = 0


def _parse_metadata(value: dict[str, object]) -> SessionMetadata:
    title = value.get("display_title")
    archive = value.get("archived_at")
    mode = value.get("approval_mode", "per_request")
    version = value.get("approval_mode_version", 0)
    if (
        (title is not None and not isinstance(title, str))
        or (archive is not None and not isinstance(archive, str))
        or mode not in _MODES
        or type(version) is not int
        or version < 0
        or (mode != "per_request" and version == 0)
    ):
        raise SessionPersistError("会话管理记录字段无效")
    archived = None
    if archive is not None:
        try:
            archived = datetime.fromisoformat(archive.replace("Z", "+00:00"))
            archived = (
                archived.replace(tzinfo=UTC)
                if archived.tzinfo is None
                else archived.astimezone(UTC)
            )
        except (ValueError, OverflowError) as exc:
            raise SessionPersistError("会话归档时间无效") from exc
    if mode == "auto_review":
        return SessionMetadata(title, archived, "auto_review", version)
    if mode == "session_auto":
        return SessionMetadata(title, archived, "session_auto", version)
    return SessionMetadata(title, archived, "per_request", version)


def _timestamp(value: datetime) -> str:
    normalized = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    return normalized.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class _Owner:
    # A transferred session retains its creation record, but a live card also
    # belongs to one local file. Neither value includes the mutable tail.
    creation: str
    local: str


def _owner(directory: Path, sid: str) -> _Owner:
    """Read only the immutable creation event. Never consult the disposable index."""
    from .store import _candidate_session_paths

    paths = [path for path in _candidate_session_paths(directory, sid) if _present(path)]
    if not paths:
        return _Owner("", "")
    if len(paths) != 1:
        raise SessionPersistError("同一会话存在多个创建身份来源")
    path = paths[0]
    with path.open("rb") as stream:
        try:
            raw = json.loads(stream.readline().decode("utf-8"), object_pairs_hook=_unique_fields)
            head = Event.from_json_object(raw)
            canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (ValueError, TypeError, AttributeError, RecursionError, SessionCorruptError) as exc:
            raise SessionPersistError("无法核实会话创建身份") from exc
        info = os.fstat(stream.fileno())
        if (
            head.type != "session_meta"
            or head.uuid != sid
            or not os.path.samestat(info, path.lstat())
        ):
            raise SessionPersistError("会话创建身份已变化")
        creation = sha256(canonical.encode("utf-8")).hexdigest()
        return _Owner(creation, f"{creation}:{info.st_dev}:{info.st_ino}")


def _put(
    db: sqlite3.Connection,
    sid: str,
    record: SessionMetadata,
    owner: str | None,
    *,
    deleted: bool = False,
) -> None:
    db.execute(
        _PUT,
        (
            sid,
            record.display_title,
            _timestamp(record.archived_at) if record.archived_at else None,
            record.approval_mode,
            record.approval_mode_version,
            owner,
            int(deleted),
        ),
    )


def _track(db: sqlite3.Connection, sid: str) -> None:
    change = db.execute("INSERT INTO metadata_changes(sid) VALUES(?)", (sid,)).lastrowid
    assert change is not None
    if change > _CHANGE_LIMIT:
        db.execute("DELETE FROM metadata_changes WHERE seq<=?", (change - _CHANGE_LIMIT,))


def _cursor(db: sqlite3.Connection | None) -> MetadataCursor:
    if db is None:
        return "", 0
    generation, position = db.execute(
        "SELECT generation,(SELECT coalesce(max(seq),0) FROM metadata_changes) FROM management_source WHERE id=1"
    ).fetchone()
    return generation, position


class SessionMetadataStore:
    """Persistent management state. All updates and authorization reads use the keyed source."""

    def __init__(self, path: Path | str) -> None:
        self._db = ManagementDatabase(Path(path), "metadata", self._initialize)

    @property
    def path(self) -> Path:
        return self._db.path

    @property
    def database_path(self) -> Path:
        return self._db.database_path

    def _initialize(self, db: sqlite3.Connection, old: dict[str, object]) -> None:
        db.execute(_SCHEMA)
        db.execute(
            "CREATE TABLE metadata_changes(seq INTEGER PRIMARY KEY AUTOINCREMENT, sid TEXT NOT NULL)"
        )
        for sid, value in old.items():
            if not sid or not isinstance(value, dict):
                raise SessionPersistError("会话 metadata 旧记录无效")
            record = _parse_metadata(value)
            owner = None
            if record.approval_mode_version:
                owner = _owner(self.path.parent, sid).creation
                if not owner and record.approval_mode != "per_request":
                    # Unverifiable old settings must not authorize a future session.
                    record = replace(
                        record,
                        approval_mode="per_request",
                        approval_mode_version=record.approval_mode_version + 1,
                    )
            _put(db, sid, record, owner)
            _track(db, sid)
        if db.execute("SELECT COUNT(*) FROM metadata").fetchone() != (len(old),):
            raise SessionPersistError("迁移会话管理记录数量不符")

    def _decode(self, row: tuple[object, ...]) -> SessionMetadata:
        sid, title, archive, mode, version, owner, deleted = row
        record = _parse_metadata(
            {
                "display_title": title,
                "archived_at": archive,
                "approval_mode": mode,
                "approval_mode_version": version,
            }
        )
        if deleted:
            return SessionMetadata(approval_mode_version=record.approval_mode_version)
        if record.approval_mode != "per_request" and not isinstance(owner, str):
            raise SessionPersistError("无法确认会话审批权限归属")
        if owner is not None and (
            not isinstance(sid, str) or owner != _owner(self.path.parent, sid).creation
        ):
            return replace(
                record,
                approval_mode="per_request",
                approval_mode_version=record.approval_mode_version + 1,
            )
        return record

    def _one(self, db: sqlite3.Connection, sid: str) -> SessionMetadata:
        row = db.execute(f"{_SELECT} WHERE sid=?", (sid,)).fetchone()
        return self._decode(row) if row else SessionMetadata()

    def get(self, session_id: str) -> SessionMetadata:
        with self._db.read() as db:
            return self._one(db, session_id) if db is not None else SessionMetadata()

    def get_many(self, session_ids: Iterable[str]) -> dict[str, SessionMetadata]:
        with self._db.read() as db:
            if db is None:
                return {}
            result = {}
            for sid in dict.fromkeys(session_ids):
                row = db.execute(f"{_SELECT} WHERE sid=? AND deleted=0", (sid,)).fetchone()
                if row:
                    result[sid] = self._decode(row)
            return result

    def load_all(self) -> dict[str, SessionMetadata]:
        with self._db.read() as db:
            if db is None:
                return {}
            return {row[0]: self._decode(row) for row in db.execute(f"{_SELECT} WHERE deleted=0")}

    def display_items(self, session_id: str | None = None) -> dict[str, SessionMetadata]:
        """Read display fields only, without resolving grants or opening any journals.

        Only a full source inventory may omit the key.
        """
        with self._db.read() as db:
            if db is None:
                return {}
            sql = "SELECT sid,title,archived FROM metadata WHERE deleted=0"
            rows = (
                db.execute(sql)
                if session_id is None
                else db.execute(sql + " AND sid=?", (session_id,))
            )
            return {
                sid: _parse_metadata({"display_title": title, "archived_at": archive})
                for sid, title, archive in rows
            }

    @contextmanager
    def read_item(self, session_id: str) -> Iterator[SessionMetadata]:
        # Never leak a UI snapshot to ApprovalBroker.get() on this thread.
        yield self.get(session_id)

    def navigation_metadata(self) -> Callable[[str], SessionMetadata | None]:
        """Compatibility path for an explicitly unbounded, point-in-time enumeration."""
        return self.load_all().get

    def change_cursor(self) -> MetadataCursor:
        with self._db.read() as db:
            return _cursor(db)

    def changes_since(
        self, cursor: MetadataCursor
    ) -> tuple[MetadataCursor, tuple[str, ...] | None]:
        with self._db.read() as db:
            current = _cursor(db)
            if cursor == current:
                return current, ()
            previous, offset = cursor
            if (
                db is None
                or (previous != current[0] and cursor != ("", 0))
                or not max(0, current[1] - _CHANGE_LIMIT) <= offset <= current[1]
            ):
                return current, None
            items = db.execute(
                "SELECT seq,sid FROM metadata_changes WHERE seq>? ORDER BY seq", (offset,)
            )
            changed: dict[str, None] = {}
            for seq, sid in items:
                if seq != offset + 1:
                    return current, None
                changed[sid] = None
                offset = seq
            return current, tuple(changed) if offset == current[1] else None

    def _edit(
        self,
        sid: str,
        fn: Callable[[SessionMetadata], SessionMetadata],
        check: Callable[[], None] | None,
    ) -> SessionMetadata:
        with self.mutation_lock():
            if check is not None:
                check()
            with self._db.write() as db:
                current = self._one(db, sid)
                result = fn(current)
                if result == current:
                    return current
                if result == SessionMetadata():
                    db.execute("DELETE FROM metadata WHERE sid=?", (sid,))
                else:
                    # Display mutations never create or transfer an approval binding.
                    db.execute(
                        "INSERT INTO metadata VALUES(?,?,?,'per_request',0,NULL,0) "
                        "ON CONFLICT(sid) DO UPDATE SET title=excluded.title,archived=excluded.archived,deleted=0",
                        (
                            sid,
                            result.display_title,
                            _timestamp(result.archived_at) if result.archived_at else None,
                        ),
                    )
                _track(db, sid)
                return result

    def set_display_title(
        self, session_id: str, title: str | None, *, check: Callable[[], None] | None = None
    ) -> SessionMetadata:
        return self._edit(session_id, lambda item: replace(item, display_title=title), check)

    def set_archived_at(
        self,
        session_id: str,
        archived_at: datetime | None,
        *,
        check: Callable[[], None] | None = None,
    ) -> SessionMetadata:
        return self._edit(session_id, lambda item: replace(item, archived_at=archived_at), check)

    def approval_identity(self, session_id: str) -> str:
        """Standalone settings use an empty identity, distinct from any creation event."""
        try:
            return _owner(self.path.parent, session_id).local
        except (OSError, OverflowError, UnicodeError) as exc:
            raise SessionPersistError("无法读取会话审批身份") from exc

    def compare_and_set_approval_mode(
        self,
        session_id: str,
        *,
        expected_version: int,
        mode: SessionApprovalMode,
        expected_identity: str | None = None,
    ) -> tuple[SessionApprovalModeState, bool]:
        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("approval mode version must be non-negative")
        if mode not in _MODES:
            raise ValueError(f"invalid approval mode: {mode}")

        applied = mode == "per_request"

        def activate(db: sqlite3.Connection) -> None:
            nonlocal applied
            if self.approval_identity(session_id) != owner.local:
                return
            db.execute("UPDATE metadata SET mode=? WHERE sid=?", (mode, session_id))
            applied = True

        with self._db.write(publish=activate if mode != "per_request" else None) as db:
            owner = _owner(self.path.parent, session_id)
            current = self._one(db, session_id)
            version = current.approval_mode_version
            if (
                version != expected_version
                or current.approval_mode == mode
                or (expected_identity is not None and expected_identity != owner.local)
                or self.approval_identity(session_id) != owner.local
            ):
                return SessionApprovalModeState(current.approval_mode, version), False
            # An interrupted handoff may invalidate old approvals but cannot enable
            # a new privilege. The grant is activated when its marker is durable.
            item = replace(current, approval_mode="per_request", approval_mode_version=version + 1)
            _put(db, session_id, item, owner.creation)
            self._db.rotate_authority(db)
            _track(db, session_id)
        if not applied:
            actual = self.get(session_id)
            return SessionApprovalModeState(
                actual.approval_mode, actual.approval_mode_version
            ), False
        return SessionApprovalModeState(mode, version + 1), True

    def delete(self, session_id: str) -> None:
        self.delete_many([session_id])

    def delete_many(self, session_ids: Iterable[str]) -> None:
        ids = set(session_ids)
        if not ids:
            return
        with self._db.write() as db:
            revoked = False
            for sid in ids:
                row = db.execute(
                    "SELECT version FROM metadata WHERE sid=? AND deleted=0", (sid,)
                ).fetchone()
                if row is None:
                    continue
                # Never recycle an old grant version, even after permanent deletion.
                _put(db, sid, SessionMetadata(approval_mode_version=row[0] + 1), None, deleted=True)
                revoked = True
                _track(db, sid)
            if revoked:
                self._db.rotate_authority(db)

    def mutation_lock(self) -> AbstractContextManager[None]:
        return self._db.mutation_lock()
