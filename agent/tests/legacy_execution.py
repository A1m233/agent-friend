"""Generate pre-218 .execution files in isolated tests, never in the product."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from pathlib import Path
from time import perf_counter, thread_time

from agent.sessions.cold_history import ColdHistory
from agent.sessions.execution_cache import (
    ExecutionCacheObservation,
    ExecutionSnapshotCache,
    SourceDigestTracker,
    _encode,
    blocks,
)
from agent.sessions.execution_cache.codec import (
    RECOVERY_SEMANTICS_VERSION,
    SNAPSHOT_SCHEMA_VERSION,
    encode_state,
)
from agent.sessions.execution_cache.digests import SnapshotPrefix
from agent.sessions.execution_cache.revision import Revision
from agent.sessions.query import CancelCheck
from agent.sessions.rollout import RolloutCommitState
from agent.sessions.session import Session
from agent.sessions.store import JsonlSessionStore
from agent.sessions.store_types import SourceVersion

logger = logging.getLogger(__name__)


class LegacySnapshotWriter(ExecutionSnapshotCache):
    """217 writer retained solely to exercise compatibility with legacy files."""

    def __init__(
        self,
        base_dir: Path,
        tracker: SourceDigestTracker,
        *,
        maintenance_guard: Callable[[str], AbstractContextManager[None]],
    ) -> None:
        super().__init__(base_dir, tracker)
        self._maintenance_guard = maintenance_guard

    def publish(
        self,
        session: Session,
        commit: RolloutCommitState | None,
        *,
        source_version: SourceVersion,
        is_current: Callable[[], bool],
        revision: Callable[[], Revision] | None = None,
    ) -> bool:
        """Best effort; never make successful authoritative persistence fail."""
        from agent.sessions.rollout import is_exact_rollout_candidate

        started = perf_counter()
        cpu_started = thread_time()
        session_id = session.session_id
        status = "ineligible"
        size = 0
        suffix_size = 0
        suffix_rows = 0
        phases: dict[str, float] = {}
        try:
            # Retain a verified terminal model state even if later business
            # facts have changed the next request. Never synthesize a terminal.
            restored = session.restored_rollout
            changed = (
                restored is not None
                and restored.commit is commit
                and restored.reason == "business_history_changed"
                and not restored.runtime_blocked
                and session.loaded_source_version == source_version
            )
            if (
                commit is None
                or session.load_diagnostics.parse_error_count
                or session.has_unresolved_tool_transactions()
                or not commit.turn_terminal
                or not commit.exact_eligible
                or not (changed or is_exact_rollout_candidate(session, commit))
            ):
                return False
            source_digest = self._tracker.digest(session_id, source_version)
            prefix = self._tracker.snapshot_prefix(session_id, source_version)
            if (
                source_digest is None and (prefix is None or not prefix.anchor or revision is None)
            ) or not is_current():
                status = "unverified_source"
                return False
            phase_started, phase_cpu = perf_counter(), thread_time()
            if (
                prefix is not None
                and prefix.anchor is not None
                and prefix.covers_growth(source_version)
                and prefix.segment_id == commit.segment_id
                and prefix.schema_version == commit.schema_version
                and self.path(session_id).is_file()
            ):
                suffix_size = source_version[2] - prefix.version[2]
                suffix_rows = prefix.suffix_rows
                delta_digest = self._tracker.suffix_digest(session_id, source_version)
                if delta_digest is None:
                    return False
                state = {
                    "base_sha256": prefix.source_sha256,
                    "base_anchor": prefix.anchor,
                    "base_size": prefix.version[2],
                    "suffix_sha256": delta_digest,
                    "commit_id": commit.commit_id,
                }
                anchor = None
            else:
                state = encode_state(session, commit)
                if changed:
                    state["business_tail"] = True
                anchor = revision().anchor if revision else None
            body = {
                "schema": SNAPSHOT_SCHEMA_VERSION,
                "semantics": RECOVERY_SEMANTICS_VERSION,
                "session_id": session_id,
                "source_version": list(source_version),
                "source_sha256": source_digest,
                "source_anchor": anchor,
                "state": state,
            }
            phases["state_capture_ms"] = (perf_counter() - phase_started) * 1000
            phases["state_capture_cpu_ms"] = (thread_time() - phase_cpu) * 1000
            phase_started, phase_cpu = perf_counter(), thread_time()
            # Large snapshots are serialized into bounded blocks as we write.
            encoded = blocks.encode(body, _encode)
            del body
            phases["serialization_ms"] = (perf_counter() - phase_started) * 1000
            phases["serialization_cpu_ms"] = (thread_time() - phase_cpu) * 1000
            self._root.mkdir(parents=True, exist_ok=True)
            published = self._publish_encoded(
                session_id, encoded, is_current, phases, suffix=bool(suffix_size)
            )
            size = encoded.size
            if published and not suffix_size:
                self._tracker.note_snapshot(
                    session_id,
                    SnapshotPrefix(
                        source_version,
                        source_digest,
                        size,
                        commit.segment_id,
                        commit.schema_version,
                        anchor=anchor,
                    ),
                )
            status = "stored" if published else "source_changed"
            return published
        except Exception:
            status = "write_failed"
            with suppress(Exception):
                logger.warning("execution snapshot maintenance failed", exc_info=True)
            return False
        finally:
            self._observe(
                session_id,
                ExecutionCacheObservation(
                    status,
                    snapshot_bytes=size,
                    maintenance_ms=(perf_counter() - started) * 1000,
                    maintenance_cpu_ms=(thread_time() - cpu_started) * 1000,
                    state_capture_ms=phases.get("state_capture_ms", 0.0),
                    state_capture_cpu_ms=phases.get("state_capture_cpu_ms", 0.0),
                    serialization_ms=phases.get("serialization_ms", 0.0),
                    serialization_cpu_ms=phases.get("serialization_cpu_ms", 0.0),
                    guard_wait_ms=phases.get("guard_wait_ms", 0.0),
                    guard_wait_cpu_ms=phases.get("guard_wait_cpu_ms", 0.0),
                    write_flush_ms=phases.get("write_flush_ms", 0.0),
                    write_flush_cpu_ms=phases.get("write_flush_cpu_ms", 0.0),
                    atomic_publish_ms=phases.get("atomic_publish_ms", 0.0),
                    atomic_publish_cpu_ms=phases.get("atomic_publish_cpu_ms", 0.0),
                    suffix_bytes=suffix_size,
                    suffix_rows=suffix_rows,
                ),
            )

    def _publish_encoded(
        self,
        session_id: str,
        encoded: blocks.Encoded,
        is_current: Callable[[], bool],
        phases: dict[str, float],
        *,
        suffix: bool,
    ) -> bool:
        target = self.path(session_id)
        temporary = target.with_suffix(".tmp")
        tail = target.with_suffix(".tail")
        if suffix:
            target = tail

        @contextmanager
        def guard() -> Iterator[None]:
            wall, cpu = perf_counter(), thread_time()
            with self._maintenance_guard(session_id), self._lock:
                phases["guard_wait_ms"] = (
                    phases.get("guard_wait_ms", 0) + (perf_counter() - wall) * 1000
                )
                phases["guard_wait_cpu_ms"] = (
                    phases.get("guard_wait_cpu_ms", 0) + (thread_time() - cpu) * 1000
                )
                yield

        def cleanup() -> None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                with suppress(Exception):
                    logger.debug("execution snapshot temporary cleanup failed", exc_info=True)

        # Only one .tmp per session. A large, private write can be preempted by
        # delete or another publisher. Recheck ownership under the same guard
        # before *either* replacing or removing that path.
        with ExitStack() as publication:
            streaming = not isinstance(encoded.data, bytes)
            with ExitStack() as start:
                (start if streaming else publication).enter_context(guard())
                temporary.unlink(missing_ok=True)
                stream = temporary.open("xb")
            with stream:
                try:
                    wall, cpu = perf_counter(), thread_time()
                    encoded_ms = phases.setdefault("serialization_ms", 0.0)
                    encoded_cpu = phases.setdefault("serialization_cpu_ms", 0.0)
                    encoded.write(stream, phases)
                    stream.flush()
                    os.fsync(stream.fileno())
                    phases["write_flush_ms"] = (perf_counter() - wall) * 1000 - (
                        phases["serialization_ms"] - encoded_ms
                    )
                    phases["write_flush_cpu_ms"] = (thread_time() - cpu) * 1000 - (
                        phases["serialization_cpu_ms"] - encoded_cpu
                    )
                finally:
                    if streaming:
                        publication.enter_context(guard())
                        if not os.path.samestat(os.fstat(stream.fileno()), temporary.stat()):
                            raise OSError("snapshot staging file was superseded")
                    publication.callback(cleanup)
            phase_started, phase_cpu = perf_counter(), thread_time()
            if not is_current():
                return False
            os.replace(temporary, target)
            if not suffix:
                with suppress(OSError):
                    tail.unlink(missing_ok=True)
            phases["atomic_publish_ms"] = (perf_counter() - phase_started) * 1000
            phases["atomic_publish_cpu_ms"] = (thread_time() - phase_cpu) * 1000
            return True


def create_legacy_snapshot(
    store: JsonlSessionStore, session: Session, commit: RolloutCommitState | None
) -> bool:
    """Reproduce a 217 snapshot and any following .tail against the same journal."""
    sid = session.session_id
    path = store._path(sid)
    version = store._source_version(path)
    store._validate_writer_version(sid, version)
    writer = LegacySnapshotWriter(
        store.base_dir, store._source_digests, maintenance_guard=store.maintenance_guard
    )
    result = writer.publish(
        session,
        commit,
        source_version=version,
        revision=lambda: store._journal_revision(path, version),
        is_current=lambda: store._source_version(path) == version,
    )
    observation = writer.observation(sid)
    assert observation is not None
    store._execution_cache._observe(sid, observation)
    return result


def try_legacy_snapshot(
    store: JsonlSessionStore, sid: str, cancel_check: CancelCheck = None
) -> Session | None:
    """Exercise the compatibility reader without masking a miss with journal recovery."""
    path = store._path(sid)
    version = store._source_version(path)
    return store._execution_cache.try_load(
        sid,
        source_version=version,
        read_source=lambda: store._hash_source(path, cancel_check),
        is_current=lambda: store._source_version(path) == version,
        read_revision=lambda end: store._snapshot_revision(path, cancel_check, end),
        history=ColdHistory(path, version),
        cancel_check=cancel_check,
    )
