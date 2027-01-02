"""Per-session, disposable SQLite business history with bounded page reads."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any

import portalocker
from portalocker.exceptions import LockException

from ..cold_history import needs_row_digest
from ..errors import HistoryRecoveryError, SessionCorruptError, SessionError
from ..events import ROLLOUT_EVENT_TYPES, Event
from ..message_access import MessagePage, read_message_page
from ..query import CancelCheck, SessionHistoryPage, SessionQuerySnapshot, check_cancel
from ..query_observation import (
    observe_query_maintenance_deferred,
    observe_query_maintenance_failure,
)
from ..read_views.checkpoint import PageCheckpoint
from ..read_views.display import display_event
from ..read_views.journal import HistoryWindow
from ..session import Session
from ..steering import platform_message_keys
from ..store_types import SessionLoadDiagnostics, SessionReadState, SourceVersion, version_of
from . import admission, build, chat_tail, execution, message_visibility, run_records, text_views
from .cancellation import sticky_cancellation
from .pages import page, recovery_body
from .reads import is_index_busy, is_index_corrupt, opening_pragma, read_database, retry_index_read
from .recovery import PAGE_INDEXES, RecoveryCache


def dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


_SCHEMA = 8
_UPGRADABLE_SCHEMAS = (5, 6)
_POINT_SCHEMA = 7
# Existing display and maintenance queries need only the unchanged row layout.
_READABLE_SCHEMAS = (*_UPGRADABLE_SCHEMAS, _POINT_SCHEMA, _SCHEMA)
# Readers may wait briefly for an existing builder. A long export or maintenance
# writer must not hold input admission until the maintenance lock timeout.
_BOOTSTRAP_LOCK_TIMEOUT = 0.25
_RUN_LOOKUP = (
    "CREATE INDEX IF NOT EXISTS run_all_order ON events(json_extract(body,'$.meta.run_id'),position) "
    "WHERE json_extract(body,'$.meta.run_id') IS NOT NULL"
)
_INPUT_LOOKUPS = (
    "CREATE INDEX IF NOT EXISTS human_input_order ON events(active,position,json_extract(body,'$.ts')) "
    f"WHERE {text_views.ACTIVE_HUMAN_INPUT}",
    "CREATE INDEX IF NOT EXISTS run_kind_order ON events(active,json_extract(body,'$.meta.run_id'),kind,position) "
    "WHERE active=1 AND json_extract(body,'$.meta.run_id') IS NOT NULL",
)
_REQUIRED_TABLES = {
    "state",
    "events",
    "inactive",
    "text_views",
    "journal_positions",
    "asset_refs",
    "attachment_refs",
}
_CHAT_BODIES = "CREATE TABLE IF NOT EXISTS chat_bodies (uuid TEXT PRIMARY KEY, body TEXT NOT NULL)"
# Only the new steering records populate these tables. Existing indexes can
# gain them without rescanning legacy journals.
_STEERING_TABLES = (
    "CREATE TABLE IF NOT EXISTS input_sources (source_key TEXT PRIMARY KEY, uuid TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS applied_inputs (message_id TEXT NOT NULL, checkpoint_id TEXT NOT NULL, PRIMARY KEY(message_id,checkpoint_id))",
    "CREATE TABLE IF NOT EXISTS assistant_replies (message_id TEXT NOT NULL, position INTEGER NOT NULL, uuid TEXT NOT NULL, PRIMARY KEY(message_id,position))",
)
_DDL = (
    "CREATE TABLE state (id INTEGER PRIMARY KEY CHECK(id=1), version TEXT NOT NULL, "
    "count INTEGER NOT NULL, diagnostics TEXT NOT NULL, epoch TEXT NOT NULL, metadata TEXT NOT NULL)",
    "CREATE TABLE events (position INTEGER PRIMARY KEY, uuid TEXT UNIQUE NOT NULL, "
    "kind TEXT NOT NULL, body TEXT NOT NULL, active INTEGER NOT NULL, recovery TEXT)",
    "CREATE INDEX active_order ON events(active,position)",
    "CREATE INDEX turn_order ON events(active,kind,position)",
    "CREATE INDEX kind_order ON events(kind,position)",
    "CREATE INDEX run_order ON events(active,json_extract(body,'$.meta.run_id'),position)",
    _RUN_LOOKUP,
    *_INPUT_LOOKUPS,
    *PAGE_INDEXES,
    "CREATE INDEX evidence_lookup ON events(json_extract(body,'$.payload.evidence_ref'),active)",
    "CREATE INDEX tool_lookup ON events(json_extract(body,'$.payload.event_tool_call_id'),active)",
    "CREATE INDEX provider_tool_lookup ON events(json_extract(body,'$.payload.tool_call_id'),active)",
    "CREATE INDEX attachment_order ON events(active,position) WHERE "
    "json_array_length(body,'$.payload.attachments')>0",
    "CREATE TABLE inactive (uuid TEXT PRIMARY KEY)",
    "CREATE TABLE attachment_refs (file_ref TEXT PRIMARY KEY, uuid TEXT NOT NULL, ordinal INTEGER NOT NULL, asset_id TEXT, body TEXT NOT NULL, position INTEGER NOT NULL, category TEXT)",
    "CREATE INDEX attachment_asset ON attachment_refs(asset_id,uuid)",
    "CREATE INDEX attachment_event ON attachment_refs(uuid,ordinal)",
    "CREATE INDEX attachment_page ON attachment_refs(position,ordinal)",
    "CREATE INDEX attachment_image_page ON attachment_refs(category,position,ordinal)",
    "CREATE TABLE asset_refs (asset_id TEXT NOT NULL, uuid TEXT NOT NULL, PRIMARY KEY(asset_id,uuid))",
    "CREATE TABLE journal_positions (uuid TEXT PRIMARY KEY, position INTEGER UNIQUE NOT NULL, kind TEXT NOT NULL)",
    *text_views.DDL,
)


def _upgrade_indexes(db: sqlite3.Connection, *, message_pages: bool) -> bool:
    # Compatible schemas already contain the source facts in their event rows.
    try:
        for statement in (_RUN_LOOKUP, *_INPUT_LOOKUPS, *(PAGE_INDEXES if message_pages else ())):
            db.execute(statement)
    except sqlite3.OperationalError as exc:
        # JSON expression indexes cannot be built over a damaged event body.
        # Confirm damage before falling back to the journal reconstruction.
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:
            raise
        if (
            db.execute(
                "SELECT 1 FROM events WHERE NOT json_valid(body) OR (recovery IS NOT NULL AND NOT json_valid(recovery)) LIMIT 1"
            ).fetchone()
            is None
        ):
            raise
        return False
    if message_pages:
        message_visibility.upgrade(db)
    return True


class BusinessIndex:
    def __init__(
        self,
        base_dir: Path,
        *,
        path_for_session: Callable[[str], Path | None] | None = None,
    ) -> None:
        self.root = base_dir / ".business"
        self._path_for_session = path_for_session
        self._page_recovery = RecoveryCache()

    def path(self, session_id: str) -> Path:
        return self.root / (sha256(session_id.encode("utf-8")).hexdigest() + ".sqlite3")

    def has_execution(
        self, session_id: str, version: SourceVersion, cancel_check: CancelCheck = None
    ) -> bool:
        path = self.path(session_id)
        if not path.exists():
            return False
        with read_database(path, cancel_check) as db:
            info = execution.progress(db, version)
            return bool(
                info
                and info.complete
                and db.execute("SELECT 1 FROM state WHERE version=?", (dump(version),)).fetchone()
                and execution.intact(db, info)
            )

    def can_attach_locations(
        self, session_id: str, version: SourceVersion, cancel_check: CancelCheck
    ) -> bool:
        if not self.matches(session_id, version, cancel_check):
            return False
        with read_database(self.path(session_id), cancel_check) as db:
            return execution.intact(db, execution.progress(db, version))

    def execution_projection(self, session_id: str, version: SourceVersion) -> execution.Projection:
        path = self._path_for_session(session_id) if self._path_for_session else None
        return execution.Projection(path, version)

    def attach_existing(
        self, session: Session, version: SourceVersion, path: Path, cancel_check: CancelCheck = None
    ) -> bool:
        """Verify the legacy reader before use, even if index maintenance is unavailable."""
        sid = session.session_id
        check = sticky_cancellation(cancel_check)
        check_cancel(check)
        if session.loaded_source_version != version or session.load_diagnostics.parse_error_count:
            raise HistoryRecoveryError("source_conflict")
        try:
            verified = execution.verify_legacy(session, version, path, check)
        except (OSError, KeyError, TypeError, ValueError, IndexError) as exc:
            check_cancel(check)
            raise HistoryRecoveryError("source_conflict") from exc
        if not self.path(sid).exists():
            return False

        def check_source() -> None:
            try:
                if version_of(path.stat()) != version:
                    raise HistoryRecoveryError("source_conflict")
            except OSError as exc:
                raise HistoryRecoveryError("source_conflict") from exc

        try:
            with self.database(sid, check, timeout=0) as db:
                check_source()
                if not db.execute(
                    "SELECT 1 FROM state WHERE version=?", (dump(version),)
                ).fetchone():
                    return False
                info = execution.progress(db, version)
                execution.attach(db, session, version, path, info, check, verified)
                check_source()
                return True
        except HistoryRecoveryError:
            raise
        except (
            OSError,
            sqlite3.Error,
            LockException,
            KeyError,
            TypeError,
            ValueError,
            SessionError,
        ):
            check_cancel(check)
            return False

    def publish_locations(
        self,
        session_id: str,
        version: SourceVersion,
        stage: sqlite3.Connection,
        tracker: execution.Projection,
        is_current: Callable[[], bool],
        cancel_check: CancelCheck,
    ) -> bool:
        """Attach locators to an existing verified business version on first upgrade."""
        with self.database(session_id, cancel_check, timeout=0) as db:
            if (
                not is_current()
                or not db.execute(
                    "SELECT 1 FROM state WHERE version=?", (dump(version),)
                ).fetchone()
                or not execution.intact(db, tracker.state)
            ):
                return False
            execution.reset(db)
            for row in stage.execute("SELECT * FROM cold_fields"):
                check_cancel(cancel_check)
                db.execute("INSERT INTO cold_fields VALUES (?,?,?)", row)
            for row in stage.execute("SELECT * FROM run_records"):
                check_cancel(cancel_check)
                db.execute(run_records.INSERT, row)
            path = self._path_for_session(session_id) if self._path_for_session else None
            tracker.publish(db, path, version)
            if not is_current():
                db.rollback()
                return False
            return True

    def read_execution(
        self,
        session_id: str,
        version: SourceVersion,
        cancel_check: CancelCheck = None,
        *,
        source_path: Path | None = None,
    ) -> Session | None:
        path = self.path(session_id)
        if not path.exists():
            return None
        if source_path is None and self._path_for_session:
            source_path = self._path_for_session(session_id)
            if source_path is None:
                return None
        with read_database(path, cancel_check) as db:
            schema = opening_pragma(db, "PRAGMA user_version", cancel_check).fetchone()[0]
            if schema not in _READABLE_SCHEMAS:
                return None
            return execution.read(db, session_id, version, source_path, cancel_check)

    def segment_location(
        self, session_id: str, version: SourceVersion, cancel_check: CancelCheck = None
    ) -> execution.SegmentLocation | None:
        path = self.path(session_id)
        if not path.exists():
            return None
        with read_database(path, cancel_check) as db:
            info = execution.progress(db, version)
            return info.location(version[2]) if info else None

    def latest_segment(
        self, session_id: str, version: SourceVersion, cancel_check: CancelCheck = None
    ) -> int | None:
        info = self.segment_location(session_id, version, cancel_check)
        return info.offset if info else None

    def catch_up(
        self,
        session_id: str,
        version: SourceVersion,
        source_path: Path,
        cancel_check: CancelCheck = None,
    ) -> bool:
        path = self.path(session_id)
        if not path.exists():
            return False
        check = sticky_cancellation(cancel_check)
        try:
            with read_database(path, check) as db:
                if db.execute("PRAGMA user_version").fetchone()[0] not in (_POINT_SCHEMA, _SCHEMA):
                    return False
                row = db.execute("SELECT version,diagnostics FROM state WHERE id=1").fetchone()
                if row is None or json.loads(row["diagnostics"])["parse_error_count"]:
                    return False
                before: SourceVersion = tuple(json.loads(row["version"]))
                if before == version:
                    return version_of(source_path.stat()) == version
                info = execution.progress(db, before)
            if info is None:
                return False
            changes = execution.read_gap(source_path, before, version, info, check)
            if changes is None:
                return False
            events, encoded = changes

            def current() -> bool:
                check_cancel(check)
                return version_of(source_path.stat()) == version

            self.advance(session_id, before, version, events, current, encoded, recovered_gap=True)
            return current() and self.matches(session_id, version, check)
        except (
            OSError,
            sqlite3.Error,
            LockException,
            KeyError,
            TypeError,
            ValueError,
            SessionError,
        ):
            check_cancel(check)
            return False

    @contextmanager
    def _locked(
        self,
        path: Path,
        cancel_check: CancelCheck,
        *,
        timeout: float = 60,
    ) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        lock = portalocker.Lock(
            path,
            "a+b",
            timeout=0,
            flags=portalocker.LOCK_EX | portalocker.LOCK_NB,
        )
        deadline = monotonic() + timeout
        while True:
            check_cancel(cancel_check)
            try:
                lock.acquire()
                break
            except LockException:
                if monotonic() >= deadline:
                    raise
                lock.timeout = min(0.05, max(0, deadline - monotonic()))
                lock.check_interval = 0.01
        try:
            check_cancel(cancel_check)
            yield
        finally:
            lock.release()

    def building(
        self,
        session_id: str,
        cancel_check: CancelCheck = None,
        *,
        timeout: float = _BOOTSTRAP_LOCK_TIMEOUT,
    ) -> Any:
        return self._locked(
            self.path(session_id).with_suffix(".building.lock"),
            cancel_check,
            timeout=timeout,
        )

    @contextmanager
    def database(
        self,
        session_id: str,
        cancel_check: CancelCheck = None,
        *,
        timeout: float = 60,
        message_page_version: SourceVersion | None = None,
    ) -> Iterator[sqlite3.Connection]:
        path = self.path(session_id)
        cancelled: list[BaseException] = []

        def progress() -> int:
            try:
                check_cancel(cancel_check)
            except BaseException as exc:
                cancelled.append(exc)
                return 1
            return 0

        with self._locked(path.with_suffix(".lock"), cancel_check, timeout=timeout):
            try:
                with closing(sqlite3.connect(path, timeout=0)) as db:
                    db.row_factory = sqlite3.Row
                    db.set_progress_handler(progress, 1000)
                    opening_pragma(db, "PRAGMA journal_mode=WAL", cancel_check)
                    db.execute("BEGIN")
                    with db:
                        version = db.execute("PRAGMA user_version").fetchone()[0]
                        tables = {
                            row[0]
                            for row in db.execute(
                                "SELECT name FROM sqlite_master WHERE type='table'"
                            )
                        }
                        needs_pages = message_page_version is not None
                        if needs_pages and (
                            "state" not in tables
                            or not db.execute(
                                "SELECT 1 FROM state WHERE version=?", (dump(message_page_version),)
                            ).fetchone()
                        ):
                            raise ValueError("history_changed")
                        if (
                            version in _UPGRADABLE_SCHEMAS
                            or (version == _POINT_SCHEMA and needs_pages)
                        ) and tables >= _REQUIRED_TABLES:
                            if _upgrade_indexes(db, message_pages=needs_pages):
                                version = _SCHEMA if needs_pages else _POINT_SCHEMA
                                db.execute(f"PRAGMA user_version={version}")
                            elif needs_pages:
                                raise SessionCorruptError(
                                    "Cannot upgrade a damaged business projection"
                                )
                        if (
                            version not in (_POINT_SCHEMA, _SCHEMA)
                            or not tables >= _REQUIRED_TABLES
                        ):
                            for table in (
                                "state",
                                "events",
                                "inactive",
                                "runs",
                                "attachment_refs",
                                "asset_refs",
                                "text_views",
                                "journal_positions",
                            ):
                                db.execute(f"DROP TABLE IF EXISTS {table}")
                            for statement in _DDL:
                                db.execute(statement)
                            db.execute(f"PRAGMA user_version={_SCHEMA}")
                        db.execute(_CHAT_BODIES)
                        for ddl in _STEERING_TABLES:
                            db.execute(ddl)
                        execution.ensure_tables(db)
                        yield db
                        check_cancel(cancel_check)
            except sqlite3.Error as exc:
                if cancelled:
                    raise cancelled[0] from None
                if is_index_corrupt(exc):
                    self._remove(path)
                raise

    @staticmethod
    def _remove(path: Path) -> None:
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(str(path) + suffix).unlink(missing_ok=True)

    def delete(self, session_id: str) -> None:
        path = self.path(session_id)
        if path.exists():
            with self._locked(path.with_suffix(".lock"), None):
                self._remove(path)

    def matches(
        self,
        session_id: str,
        version: SourceVersion,
        cancel_check: CancelCheck = None,
        *,
        upgrade: bool = False,
        inputs_only: bool = False,
    ) -> bool:
        path = self.path(session_id)
        if not path.exists():
            return False
        check_cancel(cancel_check)

        # Warm readers use the committed WAL snapshot without waiting behind
        # a full export or derived-index writer's sidecar lock.
        def probe() -> tuple[int, bool]:
            with read_database(path, cancel_check) as db:
                schema = int(db.execute("PRAGMA user_version").fetchone()[0])
                if schema not in (_POINT_SCHEMA, _SCHEMA) and not (
                    schema in _UPGRADABLE_SCHEMAS and upgrade
                ):
                    return schema, False
                tables = {
                    row[0]
                    for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
                if not tables >= _REQUIRED_TABLES:
                    return schema, False
                row = db.execute("SELECT version FROM state WHERE id=1").fetchone()
                current = row is not None and row["version"] == dump(version)
                if inputs_only and not current and schema in (_POINT_SCHEMA, _SCHEMA):
                    current = admission.matches(db, version)
                return schema, current

        schema, current = retry_index_read(probe, cancel_check)
        if current and schema in _UPGRADABLE_SCHEMAS:
            with self.database(session_id, cancel_check, timeout=_BOOTSTRAP_LOCK_TIMEOUT) as db:
                return (
                    db.execute("SELECT 1 FROM state WHERE version=?", (dump(version),)).fetchone()
                    is not None
                )
        return current

    def rewrite_changes_config(
        self, session_id: str, before: SourceVersion, events: list[Event]
    ) -> bool:
        """Conservative invalidation using only the rewritten IDs' indexed kinds."""
        ids = [
            uid
            for event in events
            if event.type == "turn_rewrite"
            for uid in event.payload.get("inactive_event_uuids", [])
            if isinstance(uid, str)
        ]
        if not ids:
            return False
        changed_ids = set(ids)
        if any(event.uuid in changed_ids and event.type in build.CONFIG_KINDS for event in events):
            return True
        path = self.path(session_id)
        if not path.exists():
            return True
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                db.execute("BEGIN")
                if not db.execute(
                    "SELECT 1 FROM state WHERE version=?", (dump(before),)
                ).fetchone():
                    return True
                for start in range(0, len(ids), 500):
                    batch = ids[start : start + 500]
                    rows = db.execute(
                        f"SELECT kind FROM events WHERE uuid IN ({','.join('?' for _ in batch)})",
                        batch,
                    )
                    if any(kind in build.CONFIG_KINDS for (kind,) in rows):
                        return True
        except (sqlite3.Error, OSError):
            return True
        return False

    @staticmethod
    def _snapshot(
        db: sqlite3.Connection, row: sqlite3.Row, cancel_check: CancelCheck
    ) -> SessionQuerySnapshot:
        def records() -> Iterator[tuple[int, Event]]:
            for item in db.execute("SELECT position,body FROM events ORDER BY position"):
                check_cancel(cancel_check)
                yield item["position"], Event.from_jsonl(item["body"])

        snapshot = SessionQuerySnapshot.build(
            records(),
            raw_event_count=row["count"],
            diagnostics=SessionLoadDiagnostics(**json.loads(row["diagnostics"])),
            source_version=tuple(json.loads(row["version"])),
            cancel_check=cancel_check,
        )
        return replace(snapshot, projection_epoch=row["epoch"])

    def read(
        self,
        session_id: str,
        version: SourceVersion,
        cancel_check: CancelCheck = None,
    ) -> SessionQuerySnapshot | None:
        if not self.path(session_id).exists():
            return None
        with self.database(session_id, cancel_check) as db:
            row = db.execute("SELECT * FROM state WHERE id=1").fetchone()
            if row is None or row["version"] != dump(version):
                return None
            return self._snapshot(db, row, cancel_check)

    def read_existing(
        self, session_id: str, version: SourceVersion, cancel_check: CancelCheck
    ) -> Session | None:
        """Return an owned business session without migrating or building a database."""
        path = self.path(session_id)
        if not path.exists():
            return None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone()[0] not in _READABLE_SCHEMAS:
                return None
            state = db.execute(
                "SELECT diagnostics FROM state WHERE version=?", (dump(version),)
            ).fetchone()
            if state is None:
                return None
            events = []
            for (body,) in db.execute("SELECT body FROM events ORDER BY position"):
                check_cancel(cancel_check)
                events.append(Event.from_jsonl(body))
            session = Session.from_events(events)
            session.load_diagnostics = SessionLoadDiagnostics(**json.loads(state[0]))
            session.loaded_source_version = version
            return session

    def assistant_messages_by_id(
        self, session_id: str, version: SourceVersion, message_ids: set[str]
    ) -> dict[str, Event] | None:
        """A matching index is authoritative even when none of the IDs are active."""
        path = self.path(session_id)
        if not path.exists():
            return None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone()[0] not in _READABLE_SCHEMAS:
                return None
            if not db.execute("SELECT 1 FROM state WHERE version=?", (dump(version),)).fetchone():
                return None
            placeholders = ",".join("?" for _ in message_ids)
            rows = db.execute(
                "SELECT uuid, CASE WHEN active=1 AND kind='assistant_message' THEN body END "
                f"FROM events WHERE uuid IN ({placeholders})",
                tuple(message_ids),
            )
            return {uid: Event.from_jsonl(body) for uid, body in rows if body is not None}

    @staticmethod
    def _metadata(snapshot: SessionQuerySnapshot) -> dict[str, Any]:
        return {
            "session_id": snapshot.session_id,
            "title": snapshot.initial_title,
            "persona": snapshot.current_persona,
            "model": snapshot.current_model,
            "reasoningPreset": snapshot.current_model_config.reasoning_preset,
            "history_epoch": snapshot.history_epoch,
        }

    def publish(
        self,
        snapshot: SessionQuerySnapshot,
        is_current: Callable[[], bool],
        cancel_check: CancelCheck = None,
    ) -> bool:
        if snapshot.source_version is None:
            return False
        with self.database(snapshot.session_id, cancel_check) as db:
            if not is_current():
                return False
            admission.clear(db)
            execution.reset(db)
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='chat_tail_state'").fetchone():
                db.execute("DELETE FROM chat_tail_state")
                db.execute("DELETE FROM chat_tail_rows")
            for table in (
                "state",
                "events",
                "inactive",
                "chat_bodies",
                "attachment_refs",
                "asset_refs",
                "text_views",
                "journal_positions",
                "input_sources",
                "applied_inputs",
                "assistant_replies",
            ):
                db.execute(f"DELETE FROM {table}")
            inactive = {
                str(uuid)
                for event in snapshot.events
                if event.type == "turn_rewrite"
                for uuid in event.payload.get("inactive_event_uuids", [])
                if isinstance(uuid, str)
            }
            db.executemany("INSERT INTO inactive VALUES (?)", [(uuid,) for uuid in inactive])
            with_pages = db.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA
            for event in snapshot.events:
                check_cancel(cancel_check)
                self._insert(db, snapshot.raw_event_indices[event.uuid], event, with_pages)
            db.execute(
                "INSERT INTO state VALUES (1,?,?,?,?,?)",
                (
                    dump(snapshot.source_version),
                    snapshot.raw_event_count,
                    dump(asdict(snapshot.load_diagnostics)),
                    snapshot.projection_epoch,
                    dump(self._metadata(snapshot)),
                ),
            )
            if not is_current():
                db.rollback()
                return False
            return True

    def prime_receipts(
        self,
        session_id: str,
        events: Generator[Event],
        state: SessionReadState,
        is_current: Callable[[], bool],
        cancel_check: CancelCheck,
    ) -> Generator[Event]:
        """Observe validated physical rows before execution filters abandoned candidates.

        No shared lock spans parsing. The source remains responsible for journal
        errors; unavailable derived storage must not invalidate execution.
        """
        check = sticky_cancellation(cancel_check)
        with closing(events), ExitStack() as resources:
            builder = None
            for event in events:
                try:
                    if builder is None:
                        version = state.source_version
                        if version is not None and not self.matches(
                            session_id, version, check, inputs_only=True
                        ):
                            staged = resources.enter_context(closing(sqlite3.connect("")))
                            builder = admission.ReceiptStage(staged)
                    if builder is not None:
                        builder.add(event, state)
                except (
                    sqlite3.Error,
                    OSError,
                    LockException,
                    KeyError,
                    TypeError,
                    ValueError,
                ) as exc:
                    check_cancel(check)
                    observe_query_maintenance_failure(session_id, exc)
                    resources.close()
                    builder = None
                yield event
                if builder is None:
                    yield from events
                    return
            if builder is None or state.source_version is None:
                return
            check_cancel(check)
            try:
                builder.finish(session_id, state)
                with self.building(session_id, check, timeout=0):
                    if not is_current():
                        return
                    with self.database(session_id, check, timeout=0) as db:
                        if (
                            not is_current()
                            or db.execute(
                                "SELECT 1 FROM state WHERE version=?", (dump(state.source_version),)
                            ).fetchone()
                            or admission.matches(db, state.source_version)
                        ):
                            return
                        admission.publish(db, builder.db)
                        if not is_current():
                            db.rollback()
            except LockException:
                check_cancel(check)
                observe_query_maintenance_deferred(session_id, projection_kind="business")
            except (sqlite3.Error, OSError, SessionError, KeyError, TypeError, ValueError) as exc:
                check_cancel(check)
                observe_query_maintenance_failure(session_id, exc)

    def rebuild_receipts(
        self,
        session_id: str,
        events: Iterable[Event],
        state: SessionReadState,
        is_current: Callable[[], bool],
        cancel_check: CancelCheck,
    ) -> bool:
        # SQLite's private temporary database bounds heap use. No shared
        # database writer is held while parsing and verifying the journal.
        with closing(sqlite3.connect("")) as staged:
            admission.stage(staged, session_id, events, state)
            if not is_current():
                return False
            with self.database(session_id, cancel_check, timeout=_BOOTSTRAP_LOCK_TIMEOUT) as db:
                admission.publish(db, staged)
                if not is_current():
                    db.rollback()
                    return False
                return True

    def rebuild_stream(
        self,
        session_id: str,
        version: SourceVersion,
        events: Iterable[Event],
        state: SessionReadState,
        is_current: Callable[[], bool],
        cancel_check: CancelCheck = None,
        *,
        timeout: float = _BOOTSTRAP_LOCK_TIMEOUT,
    ) -> bool:
        with self.database(session_id, cancel_check, timeout=timeout) as db:
            admission.clear(db)
            execution.reset(db)
            path = self._path_for_session(session_id) if self._path_for_session else None
            tracker = execution.Projection(path, version)
            created = isinstance(events, list) and not state.record_size
            last: bytes | None = None
            offset = 0

            def insert(conn: sqlite3.Connection, pos: int, event: Event, pages: bool) -> None:
                nonlocal last, offset
                self._insert(conn, pos, event, pages)
                if created:
                    # Windows excludes all other readers while create holds its
                    # writer lease. Obtain edges from the just-written events.
                    last = event.to_jsonl().encode("utf-8") + b"\n"
                    if not pos:
                        tracker.state.initial_header(last)
                    digest = (
                        sha256(last).hexdigest()
                        if needs_row_digest(event.type, len(last))
                        else None
                    )
                    tracker.add(conn, pos, event, offset, len(last), digest)
                    offset += len(last)
                    return
                tracker.add(
                    conn, pos, event, state.record_offset, state.record_size, state.record_sha256
                )

            published = build.rebuild(
                db,
                events,
                state,
                version,
                insert,
                is_current,
                cancel_check,
                with_pages=db.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA,
            )
            if published and state.source_version:
                tracker.publish(db, path, state.source_version, last)
                if not is_current():
                    db.rollback()
                    return False
            return published

    @staticmethod
    def _insert(
        db: sqlite3.Connection, position: int, event: Event, with_pages: bool = True
    ) -> None:
        db.execute(
            "INSERT INTO journal_positions VALUES (?,?,?)", (event.uuid, position, event.type)
        )
        if event.type in ROLLOUT_EVENT_TYPES:
            return
        active = event.type != "turn_rewrite" and not bool(
            db.execute("SELECT 1 FROM inactive WHERE uuid=?", (event.uuid,)).fetchone()
        )
        db.execute(
            "INSERT INTO events VALUES (?,?,?,?,?,?)",
            (position, event.uuid, event.type, event.to_jsonl(), int(active), recovery_body(event)),
        )
        db.execute(
            "INSERT OR REPLACE INTO chat_bodies VALUES (?,?)",
            (event.uuid, display_event(event).to_jsonl()),
        )
        text_views.insert(db, event, position if active else None, with_pages=with_pages)
        if event.type == "user_input_received":
            db.executemany(
                "INSERT INTO input_sources VALUES (?,?)",
                ((key, event.uuid) for key in platform_message_keys(event)),
            )
        elif event.type == "input_applied":
            db.executemany(
                "INSERT INTO applied_inputs VALUES (?,?)",
                ((uid, event.uuid) for uid in event.payload["message_ids"]),
            )
        elif event.type == "assistant_message" and (
            owner := event.meta.get("reply_to_user_message_id")
        ):
            db.execute(
                "INSERT INTO assistant_replies VALUES (?,?,?)", (owner, position, event.uuid)
            )
        for key in ("attachments", "images"):
            for ref in event.payload.get(key, []) or []:
                if isinstance(ref, dict) and isinstance(ref.get("asset_id"), str):
                    db.execute(
                        "INSERT OR IGNORE INTO asset_refs VALUES (?,?)",
                        (ref["asset_id"], event.uuid),
                    )
        if event.type in {"user_message", "user_input_received", "assistant_message"}:
            for ordinal, ref in enumerate(event.payload.get("attachments", []) or []):
                file_ref = "file-" + sha256(f"{event.uuid}:{ordinal}".encode()).hexdigest()
                asset_id = ref.get("asset_id") if isinstance(ref, dict) else None
                db.execute(
                    "INSERT INTO attachment_refs VALUES (?,?,?,?,?,?,?)",
                    (
                        file_ref,
                        event.uuid,
                        ordinal,
                        asset_id,
                        dump(ref),
                        position,
                        ref.get("kind") if isinstance(ref, dict) else None,
                    ),
                )

    def advance(
        self,
        session_id: str,
        before: SourceVersion,
        after: SourceVersion,
        events: list[Event],
        is_current: Callable[[], bool],
        encoded: list[bytes] | None = None,
        *,
        recovered_gap: bool = False,
    ) -> None:
        if not self.path(session_id).exists():
            return
        with self.database(session_id, timeout=0) as db:
            if not is_current():
                return
            if encoded is not None:

                def positioned() -> Iterator[tuple[int, Event]]:
                    offset = before[2]
                    for event, data in zip(events, encoded, strict=True):
                        yield offset, event
                        offset += len(data)

                chat_tail.advance(db, before, after, positioned())
            row = db.execute("SELECT * FROM state WHERE id=1").fetchone()
            if row is None or row["version"] != dump(before) or not is_current():
                if encoded is not None and is_current():
                    admission.advance(db, before, after, events, encoded)
                    if not is_current():
                        db.rollback()
                return
            if json.loads(row["diagnostics"])["parse_error_count"]:
                return
            with_pages = db.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA
            path = self._path_for_session(session_id) if self._path_for_session else None
            progress = execution.progress(db, before)
            if progress is None:
                execution.reset(db)
            tracker = execution.Projection(path, after, progress)
            if progress is None:
                tracker.state.complete = False
                # A receipt can be the first post-upgrade append. Count legacy
                # rows on read, outside this foreground write transaction.
                tracker.state.business_rows = None
            offset = before[2]
            for position, event in enumerate(events, start=row["count"]):
                build.apply_rewrite(db, event, with_pages=with_pages)
                self._insert(db, position, event, with_pages)
                if encoded:
                    data = encoded[position - row["count"]]
                    digest = (
                        sha256(data).hexdigest()
                        if needs_row_digest(event.type, len(data))
                        else None
                    )
                    tracker.add(db, position, event, offset, len(data), digest)
                    offset += len(data)
            if encoded and offset == after[2]:
                tracker.publish(db, path, after, encoded[-1])
            db.execute(
                "UPDATE state SET version=?,count=? WHERE id=1",
                (dump(after), row["count"] + len(events)),
            )
            # A contiguous gap can repair the index without a full read, but we
            # did not observe its writer. Invalidate pre-gap pagination cursors
            # exactly as an independent rebuild would.
            if recovered_gap or any(
                event.type in (*build.CONFIG_KINDS, "turn_rewrite") for event in events
            ):
                epoch = build.projection_epoch(after) if recovered_gap else row["epoch"]
                db.execute(
                    "UPDATE state SET epoch=?,metadata=? WHERE id=1",
                    (epoch, dump(build.metadata(db, epoch))),
                )
            if not is_current():
                db.rollback()

    def page(self, session_id: str, version: SourceVersion, **kwargs: Any) -> SessionHistoryPage:
        with read_database(self.path(session_id), kwargs.get("cancel_check")) as db:
            return page(
                db,
                version,
                recovery_cache=self._page_recovery,
                legacy_indexes=db.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA,
                **kwargs,
            )

    def page_nowait(
        self, session_id: str, version: SourceVersion, **kwargs: Any
    ) -> SessionHistoryPage | None:
        """Read a compatible snapshot only; never create, migrate or take a file lock."""
        path = self.path(session_id)
        if not path.exists():
            return None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            schema = db.execute("PRAGMA user_version").fetchone()[0]
            if schema not in _READABLE_SCHEMAS:
                return None
            state = db.execute("SELECT version FROM state WHERE id=1").fetchone()
            if state is None or state["version"] != dump(version):
                return None
            missing: dict[str, str] = {}
            # A display page must not trigger an index upgrade to cache its rows.
            result = page(
                db,
                version,
                display=True,
                missing=missing if schema == _SCHEMA else None,
                legacy_indexes=schema != _SCHEMA,
                recovery_cache=self._page_recovery,
                **kwargs,
            )
        if missing:
            # Older compatible business index: fill only the rows just requested.
            try:
                with self.database(session_id, kwargs.get("cancel_check"), timeout=0) as db:
                    if db.execute(
                        "SELECT 1 FROM state WHERE version=?", (dump(version),)
                    ).fetchone():
                        db.executemany(
                            "INSERT OR REPLACE INTO chat_bodies VALUES (?,?)", missing.items()
                        )
            except (sqlite3.Error, OSError, LockException):
                pass
        return result

    def message_page(self, session_id: str, version: SourceVersion, **kwargs: Any) -> MessagePage:
        path = self.path(session_id)
        check = kwargs.get("cancel_check")
        with read_database(path, check) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA:
                return read_message_page(db, version, **kwargs)
        # Only an actual message-page read needs this optional projection.
        # Ordinary input receipt, editing, and display can keep using v7. If
        # another writer owns the index, use the complete existing snapshot.
        try:
            with self.database(session_id, check, timeout=0, message_page_version=version):
                pass  # Publish the upgrade before reading/counting the requested page.
        except LockException:
            check_cancel(check)
        except sqlite3.Error as exc:
            check_cancel(check)
            if not is_index_busy(exc):
                raise
        with read_database(path, check) as db:
            legacy = db.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA
            return read_message_page(db, version, legacy=legacy, **kwargs)

    def tail_nowait(
        self, session_id: str, version: SourceVersion, **kwargs: Any
    ) -> HistoryWindow | PageCheckpoint | None:
        path = self.path(session_id)
        if not path.exists():
            return None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            return chat_tail.read(
                db, session_id, version, recovery_cache=self._page_recovery, **kwargs
            )

    def remember_tail(
        self,
        window: HistoryWindow,
        before: str | None,
        is_current: Callable[[], bool],
        check: CancelCheck,
    ) -> None:
        # The old database may have an unknown business schema. Add only the
        # independent display tables, without migrating or replacing that schema.
        path = self.path(window.session_id)
        with (
            self._locked(path.with_suffix(".lock"), check, timeout=0),
            closing(sqlite3.connect(path, timeout=0)) as db,
            db,
        ):
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            if is_current():
                chat_tail.cache(db, window, before, check)
                if not is_current():
                    db.rollback()
