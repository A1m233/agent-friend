"""Migrate a global v1 JSON owner to keyed, transactional session records.

The old pathname becomes a small generation marker. Its non-mapping sessions
field makes v1 clients refuse a read-modify-write. The archived source is
never a fallback after publication. No connection outlives a single operation.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import portalocker
from portalocker.exceptions import LockException

from ..edit_journal import _sync_directory
from ..errors import SessionPersistError

_SOURCE = """
CREATE TABLE management_source (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    kind TEXT NOT NULL,
    generation TEXT NOT NULL,
    legacy_digest TEXT,
    published INTEGER NOT NULL CHECK(published IN (0,1)),
    authority TEXT NOT NULL,
    previous TEXT
)
"""


def _marker(generation: str, authority: str) -> bytes:
    data = {"version": 2, "generation": generation, "authority": authority, "sessions": None}
    return (json.dumps(data, sort_keys=True) + "\n").encode()


def _replace(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _digest(raw: bytes | None) -> str | None:
    return None if raw is None else sha256(raw).hexdigest()


def _present(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise SessionPersistError("会话管理文件不是普通文件")
    return True


def _optional(path: Path) -> bytes | None:
    return path.read_bytes() if _present(path) else None


def _unique_fields(items: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(items)
    if len(items) != len(result):
        raise ValueError("duplicate JSON key")
    return result


def _legacy(raw: bytes, kind: str) -> dict[str, object]:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError) as exc:
        raise SessionPersistError(f"会话 {kind} JSON 损坏: {exc}") from exc
    if (
        not isinstance(data, dict)
        or type(data.get("version", 1)) is not int
        or data.get("version", 1) != 1
        or not isinstance(data.get("sessions"), dict)
    ):
        raise SessionPersistError(f"会话 {kind} 版本或结构无效，不能重新导入")
    return dict(data["sessions"])


class ManagementDatabase:
    def __init__(
        self,
        path: Path,
        kind: str,
        initialize: Callable[[sqlite3.Connection, dict[str, object]], None],
    ) -> None:
        self.path = path
        self.kind = kind
        self.database_path = path.with_name(path.name + ".sqlite3")
        self._backup = path.with_name(path.name + ".v1.bak")
        self._lock_path = path.with_name(path.name + ".lock")
        self._initialize = initialize
        self._local = threading.local()

    @contextmanager
    def mutation_lock(self) -> Iterator[None]:
        # A deletion freezes a selection here, then reads the selected keys.
        # The first such read may itself have to finish an interrupted migration.
        if getattr(self._local, "locked", False):
            yield
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with portalocker.Lock(self._lock_path, "a", encoding="utf-8", timeout=10):
                self._local.locked = True
                try:
                    yield
                finally:
                    self._local.locked = False
        except (OSError, LockException, sqlite3.Error) as exc:
            raise SessionPersistError(f"会话 {self.kind} 锁定或写入失败: {exc}") from exc

    def _create(self) -> None:
        if _present(self._backup):
            raise SessionPersistError(f"会话 {self.kind} 管理库缺失，请检查备份")
        raw = _optional(self.path)
        old = {} if raw is None else _legacy(raw, self.kind)
        generation = uuid4().hex
        with NamedTemporaryFile(dir=self.path.parent, suffix=".tmp", delete=False) as handle:
            temp = Path(handle.name)
        try:
            with closing(sqlite3.connect(temp)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(_SOURCE)
                conn.execute(
                    "INSERT INTO management_source VALUES(1,?,?,?,0,?,NULL)",
                    (self.kind, generation, _digest(raw), generation),
                )
                self._initialize(conn, old)
                if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise SessionPersistError(f"会话 {self.kind} 迁移核对失败")
            if _optional(self.path) != raw:
                raise SessionPersistError("迁移期间旧会话数据已改变，请重试")
            temp.replace(self.database_path)
            _sync_directory(self.database_path.parent)
        finally:
            temp.unlink(missing_ok=True)

    def _open(self) -> sqlite3.Connection:
        # Never implicitly create a blank database if the owner was lost.
        uri = self.database_path.resolve().as_uri() + "?mode=rw"
        return sqlite3.connect(uri, uri=True, timeout=10)

    def _source(self, db: sqlite3.Connection) -> tuple[str, str | None, int, str, str | None]:
        row = db.execute(
            "SELECT generation,legacy_digest,published,authority,previous "
            "FROM management_source WHERE id=1 AND kind=?",
            (self.kind,),
        ).fetchone()
        if row is None:
            raise SessionPersistError("会话管理库身份无效")
        generation, digest, published, authority, previous = row
        tokens = (generation, authority) if previous is None else (generation, authority, previous)
        if (
            any(
                not isinstance(item, str) or not re.fullmatch("[a-f0-9]{32}", item)
                for item in tokens
            )
            or published not in (0, 1)
            or (published == 0 and (authority != generation or previous is not None))
            or (previous is not None and self.kind != "metadata")
            or (
                digest is not None
                and (not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest))
            )
        ):
            raise SessionPersistError("会话管理库版本无效")
        return generation, digest, published, authority, previous

    def _finish(
        self,
        *,
        pending: str | None = None,
        publish: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        """Resume only an explicitly pending publication, holding the v1 writer fence."""
        with self.mutation_lock():
            if not _present(self.database_path):
                if pending is not None:
                    raise SessionPersistError("会话审批提交期间管理库缺失")
                self._create()
            with closing(self._open()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                generation, digest, published, authority, previous = self._source(db)
                if pending is not None and (pending != authority or previous is None):
                    raise SessionPersistError("会话审批提交期间管理库已被替换")
                if published == 1 and previous is None:
                    return
                expected = _marker(generation, authority)
                actual = _optional(self.path)
                if published == 0:
                    if actual != expected and _digest(actual) != digest:
                        raise SessionPersistError("会话管理迁移来源已改变")
                    if digest is not None:
                        if not _present(self._backup) and actual is not None and actual != expected:
                            _replace(self._backup, actual)
                        if _digest(_optional(self._backup)) != digest:
                            raise SessionPersistError("会话管理迁移备份校验失败")
                elif previous is None or actual not in (expected, _marker(generation, previous)):
                    raise SessionPersistError("会话审批数据与标记不一致")
                if actual != expected:
                    _replace(self.path, expected)
                # Recovery can finish a revocation, never a half-written grant.
                # Only the original writer has the approval to activate it.
                if publish is not None:
                    publish(db)
                db.execute("UPDATE management_source SET published=1,previous=NULL WHERE id=1")

    def _verified(self, db: sqlite3.Connection) -> bool:
        generation, _, published, authority, previous = self._source(db)
        if published == 0 or previous is not None:
            return False
        expected = _marker(generation, authority)
        with self.path.open("rb") as handle:
            if handle.read(len(expected) + 1) != expected:
                raise SessionPersistError(f"会话 {self.kind} 代次不符，不能使用旧数据")
        return True

    @contextmanager
    def _transaction(self, *, write: bool) -> Iterator[sqlite3.Connection | None]:
        try:
            if not _present(self.database_path):
                if not write and not _present(self.path) and not _present(self._backup):
                    yield None
                    return
                self._finish()
            for _ in range(2):
                with closing(self._open()) as db, db:
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    if self._verified(db):
                        yield db
                        return
                # Release the reader before trying to enter the migration lock.
                self._finish()
            raise SessionPersistError("会话管理库切换中，请重试")
        except (sqlite3.Error, OSError, UnicodeError, OverflowError) as exc:
            raise SessionPersistError(f"会话 {self.kind} 数据访问失败: {exc}") from exc

    def read(self) -> AbstractContextManager[sqlite3.Connection | None]:
        return self._transaction(write=False)

    @contextmanager
    def write(
        self, *, publish: Callable[[sqlite3.Connection], None] | None = None
    ) -> Iterator[sqlite3.Connection]:
        with self.mutation_lock():
            with self._transaction(write=True) as db:
                assert db is not None
                yield db
                pending = db.execute(
                    "SELECT authority FROM management_source WHERE id=1 AND previous IS NOT NULL"
                ).fetchone()
            # Commit the restrictive state before advancing the external fence.
            if pending is not None:
                self._finish(pending=pending[0], publish=publish)

    @staticmethod
    def rotate_authority(db: sqlite3.Connection) -> None:
        db.execute(
            "UPDATE management_source SET previous=authority,authority=? WHERE id=1",
            (uuid4().hex,),
        )
