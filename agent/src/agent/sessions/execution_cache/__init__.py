"""Disposable execution snapshots tied to an exact, fully hashed original source."""

from __future__ import annotations

import json
import logging
import math
import os
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from threading import RLock
from time import perf_counter, thread_time
from typing import TYPE_CHECKING, Any, cast

from ..business_index.cancellation import sticky_cancellation
from ..errors import SessionCorruptError
from ..query import CancelCheck, check_cancel
from ..session import Session
from ..store_types import SourceVersion
from .codec import RECOVERY_SEMANTICS_VERSION, SNAPSHOT_SCHEMA_VERSION, decode_state, encode_state
from .digests import SnapshotPrefix, SourceDigestTracker, SourceHasher
from .receipts import ReceiptSuffixes
from .suffix import TerminalSuffix, replay_suffix

if TYPE_CHECKING:
    from ..rollout import RolloutCommitState

logger = logging.getLogger(__name__)

# Snapshot files may be discarded, whereas a failed read of the authoritative
# journal must still surface. Only the snapshot reader also catches OSError.
_INVALID_STATE = (
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RecursionError,
    SessionCorruptError,
)
_INVALID_SNAPSHOT = (OSError, *_INVALID_STATE)


@dataclass(frozen=True)
class ExecutionCacheObservation:
    status: str
    verification_ms: float = 0.0
    source_bytes: int = 0
    snapshot_bytes: int = 0
    maintenance_ms: float = 0.0
    lease_verification_ms: float = 0.0
    lease_source_bytes: int = 0
    lease_verified: bool | None = None
    maintenance_cpu_ms: float = 0.0
    state_capture_ms: float = 0.0
    state_capture_cpu_ms: float = 0.0
    serialization_ms: float = 0.0
    serialization_cpu_ms: float = 0.0
    guard_wait_ms: float = 0.0
    guard_wait_cpu_ms: float = 0.0
    write_flush_ms: float = 0.0
    write_flush_cpu_ms: float = 0.0
    atomic_publish_ms: float = 0.0
    atomic_publish_cpu_ms: float = 0.0
    suffix_bytes: int = 0
    suffix_rows: int = 0


def _encode(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


# In the canonical envelope, state is the last body field. The fixed
# framing lets us verify the exact stored bytes without re-encoding the state.
_BODY = b'{"body":'
_STATE = b',"state":'
_DIGEST = b',"sha256":"'
_END = b'"}'
_TRAILER_SIZE = len(_DIGEST) + 2 * sha256().digest_size + len(_END)


def _trailer(body: bytes | memoryview) -> bytes:
    return _DIGEST + sha256(body).hexdigest().encode("ascii") + _END


def _finite_float(token: str) -> float:
    # Preserve the writer's allow_nan=False check, including overflowing exponents.
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("non-finite snapshot number")
    return value


def _header(encoded: bytes, session_id: str) -> tuple[dict[str, Any], int]:
    # Metadata contains only version numbers, session identity and source digest.
    # Never search an unbounded or damaged state for its own start marker.
    boundary = encoded.find(_STATE, len(_BODY), 4096)
    if not encoded.startswith(_BODY + b"{") or boundary < 0:
        raise ValueError("invalid snapshot header")
    header = json.loads(
        encoded[len(_BODY) : boundary] + b"}",
        parse_constant=_finite_float,
        parse_float=_finite_float,
    )
    version = header.get("source_version")
    if (
        header.get("schema") != SNAPSHOT_SCHEMA_VERSION
        or header.get("semantics") not in (2, RECOVERY_SEMANTICS_VERSION)
        or header.get("session_id") != session_id
        or not isinstance(header.get("source_sha256"), str)
        or not isinstance(version, list)
        or len(version) != 5
        or any(type(item) is not int for item in version)
        or version[2] <= 0
    ):
        raise ValueError("snapshot metadata mismatch")
    return header, boundary + len(_STATE)


def _verified_state(encoded: bytes, start: int, cancel_check: CancelCheck) -> object:
    view = memoryview(encoded)
    end = len(view) - _TRAILER_SIZE
    if end <= start or not encoded.endswith(b"}" + _trailer(view[len(_BODY) : end])):
        raise ValueError("snapshot digest mismatch")
    check_cancel(cancel_check)
    # Decode just the verified state. A memoryview avoids copying the large
    # body into a second bytes object before UTF-8 decoding.
    return json.loads(
        str(view[start : end - 1], "utf-8"),
        parse_constant=_finite_float,
        parse_float=_finite_float,
    )


class ExecutionSnapshotCache:
    def __init__(
        self,
        base_dir: Path,
        tracker: SourceDigestTracker,
        *,
        maintenance_guard: Callable[[str], AbstractContextManager[None]],
    ) -> None:
        self._root = base_dir / ".execution"
        self._tracker = tracker
        self.receipts = ReceiptSuffixes()
        self._maintenance_guard = maintenance_guard
        self._lock = RLock()
        self._observations: OrderedDict[str, ExecutionCacheObservation] = OrderedDict()

    def path(self, session_id: str) -> Path:
        return self._root / f"{sha256(session_id.encode('utf-8')).hexdigest()}.json"

    def observation(self, session_id: str) -> ExecutionCacheObservation | None:
        with self._lock:
            return self._observations.get(session_id)

    def note_lease_verification(
        self, session_id: str, elapsed_ms: float, source_bytes: int, matched: bool
    ) -> None:
        previous = self.observation(session_id) or ExecutionCacheObservation("unknown")
        self._observe(
            session_id,
            replace(
                previous,
                lease_verification_ms=elapsed_ms,
                lease_source_bytes=source_bytes,
                lease_verified=matched,
            ),
        )

    def _observe(self, session_id: str, observation: ExecutionCacheObservation) -> None:
        try:
            with self._lock:
                self._observations[session_id] = observation
                self._observations.move_to_end(session_id)
                while len(self._observations) > 512:
                    self._observations.popitem(last=False)
            logger.debug(
                "execution_snapshot %s",
                observation,
                extra={"session_key": sha256(session_id.encode()).hexdigest()[:16]},
            )
        except Exception:
            # An optional log sink must never alter read/write success semantics.
            pass

    def _terminal_suffix(
        self,
        session_id: str,
        header: dict[str, Any],
        version: SourceVersion,
        cancel_check: CancelCheck,
    ) -> TerminalSuffix:
        # This sidecar stores only two source identities and the endpoint.
        # Neither business content nor any rollout messages are duplicated.
        with self.path(session_id).with_suffix(".tail").open("rb") as stream:
            encoded = stream.read(4097)
        if len(encoded) > 4096:
            raise ValueError("oversized snapshot suffix proof")
        terminal, start = _header(encoded, session_id)
        proof = _verified_state(encoded, start, cancel_check)
        if (
            terminal["source_version"] != list(version)
            or not isinstance(proof, dict)
            or proof.get("base_sha256") != header["source_sha256"]
            or not isinstance(proof.get("commit_id"), str)
        ):
            raise ValueError("snapshot suffix metadata mismatch")
        return TerminalSuffix(
            version[2] - header["source_version"][2], terminal["source_sha256"], proof["commit_id"]
        )

    def try_load(
        self,
        session_id: str,
        *,
        source_version: SourceVersion,
        read_source: Callable[[], tuple[SourceVersion, SourceHasher]],
        is_current: Callable[[], bool],
        cancel_check: CancelCheck = None,
        read_with_suffix: Callable[
            [int], AbstractContextManager[tuple[SourceVersion, SourceHasher, Iterator[bytes]]]
        ]
        | None = None,
    ) -> Session | None:
        # A foreground receipt can supersede a preload during any expensive
        # snapshot step. Never interpret a cancellation as cache corruption.
        cancel_check = sticky_cancellation(cancel_check)
        check_cancel(cancel_check)
        receipt = None
        terminal = None
        completed = source_version
        try:
            encoded = self.path(session_id).read_bytes()
            check_cancel(cancel_check)
            header, state_start = _header(encoded, session_id)
            base_version = cast(SourceVersion, tuple(header["source_version"]))
            if base_version != source_version:
                if read_with_suffix is None:
                    raise ValueError("snapshot source mismatch")
                receipt = self.receipts.get(session_id, source_version)
                completed = receipt.before if receipt is not None else source_version
                if base_version != completed:
                    terminal = self._terminal_suffix(session_id, header, completed, cancel_check)
            state = _verified_state(encoded, state_start, cancel_check)
            snapshot_bytes = len(encoded)
            del encoded
            check_cancel(cancel_check)
            session = decode_state(state, session_id)
            del state
            restored = session.restored_rollout
            if restored is None or restored.commit is None:
                raise ValueError("missing snapshot commit")
            prefix = SnapshotPrefix(
                base_version,
                header["source_sha256"],
                snapshot_bytes,
                restored.commit.segment_id,
                restored.commit.schema_version,
            )
            if terminal is not None and not prefix.covers_growth(completed):
                raise ValueError("snapshot suffix exceeds replay bound")
        except FileNotFoundError:
            check_cancel(cancel_check)
            self._tracker.forget_snapshot(session_id)
            self._observe(session_id, ExecutionCacheObservation("absent"))
            return None
        except _INVALID_SNAPSHOT:
            check_cancel(cancel_check)
            self._tracker.forget_snapshot(session_id)
            self._observe(session_id, ExecutionCacheObservation("invalid"))
            return None
        check_cancel(cancel_check)
        started = perf_counter()
        # Always read the entire source for a cold restore, even if mtime and size
        # are unchanged. An early receipt can have invalidated a perfectly good
        # snapshot before speculative preparation finished. In that case hash
        # the original prefix and stream the suffix from the same handle.
        suffix_size = source_version[2] - base_version[2]
        if suffix_size and read_with_suffix is not None:
            with read_with_suffix(suffix_size) as (verified_version, hasher, lines):
                valid = (
                    verified_version == source_version
                    and hasher.hexdigest() == prefix.source_sha256
                )
                if valid:
                    try:
                        rows = replay_suffix(
                            session, lines, hasher, terminal, receipt, cancel_check
                        )
                        prefix = replace(prefix, suffix_rows=rows)
                    except _INVALID_STATE:
                        check_cancel(cancel_check)
                        valid = False
        else:
            verified_version, hasher = read_source()
            valid = (
                verified_version == source_version and hasher.hexdigest() == prefix.source_sha256
            )
        elapsed = (perf_counter() - started) * 1000
        if not valid or not is_current():
            self._tracker.discard(session_id)
            self._observe(
                session_id,
                ExecutionCacheObservation(
                    "source_changed", elapsed, source_version[2], snapshot_bytes
                ),
            )
            return None
        check_cancel(cancel_check)
        self._tracker.accept(session_id, source_version, hasher, prefix=prefix)
        session.loaded_source_version = source_version
        session.execution_snapshot_digest = hasher.hexdigest()
        self._observe(
            session_id,
            ExecutionCacheObservation(
                "hit",
                elapsed,
                source_version[2],
                snapshot_bytes,
                suffix_bytes=suffix_size,
                suffix_rows=prefix.suffix_rows,
            ),
        )
        return session

    def publish(
        self,
        session: Session,
        commit: RolloutCommitState | None,
        *,
        source_version: SourceVersion,
        is_current: Callable[[], bool],
    ) -> bool:
        """Best effort; never make successful authoritative persistence fail."""
        from ..rollout import is_exact_rollout_candidate

        started = perf_counter()
        cpu_started = thread_time()
        session_id = session.session_id
        status = "ineligible"
        size = 0
        suffix_size = 0
        suffix_rows = 0
        phases: dict[str, float] = {}
        try:
            if (
                commit is None
                or session.load_diagnostics.parse_error_count
                or session.has_unresolved_tool_transactions()
                or not is_exact_rollout_candidate(session, commit)
            ):
                return False
            source_digest = self._tracker.digest(session_id, source_version)
            if source_digest is None or not is_current():
                status = "unverified_source"
                return False
            phase_started, phase_cpu = perf_counter(), thread_time()
            prefix = self._tracker.snapshot_prefix(session_id, source_version)
            if (
                prefix is not None
                and prefix.covers_growth(source_version)
                and prefix.segment_id == commit.segment_id
                and prefix.schema_version == commit.schema_version
                and self.path(session_id).is_file()
            ):
                suffix_size = source_version[2] - prefix.version[2]
                suffix_rows = prefix.suffix_rows
                state = {"base_sha256": prefix.source_sha256, "commit_id": commit.commit_id}
            else:
                state = encode_state(session, commit)
            body = {
                "schema": SNAPSHOT_SCHEMA_VERSION,
                "semantics": RECOVERY_SEMANTICS_VERSION,
                "session_id": session_id,
                "source_version": list(source_version),
                "source_sha256": source_digest,
                "state": state,
            }
            phases["state_capture_ms"] = (perf_counter() - phase_started) * 1000
            phases["state_capture_cpu_ms"] = (thread_time() - phase_cpu) * 1000
            phase_started, phase_cpu = perf_counter(), thread_time()
            # The canonical body is also the exact byte slice stored inside the
            # unchanged JSON envelope. Do not encode/sort a large tree twice.
            encoded_body = _encode(body)
            del body
            encoded = (_BODY, encoded_body, _trailer(encoded_body))
            phases["serialization_ms"] = (perf_counter() - phase_started) * 1000
            phases["serialization_cpu_ms"] = (thread_time() - phase_cpu) * 1000
            size = sum(map(len, encoded))
            self._root.mkdir(parents=True, exist_ok=True)
            published = self._publish_encoded(
                session_id, encoded, is_current, phases, suffix=bool(suffix_size)
            )
            if published and not suffix_size:
                self._tracker.note_snapshot(
                    session_id,
                    SnapshotPrefix(
                        source_version,
                        source_digest,
                        size,
                        commit.segment_id,
                        commit.schema_version,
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
        encoded: tuple[bytes, bytes, bytes],
        is_current: Callable[[], bool],
        phases: dict[str, float],
        *,
        suffix: bool,
    ) -> bool:
        # Reuse the authoritative store's cross-process maintenance guard. One
        # fixed temporary per session bounds crash debris and can be replaced
        # safely only while no other publisher or source writer holds the guard.
        target = self.path(session_id)
        temporary = target.with_suffix(".tmp")
        tail = target.with_suffix(".tail")
        if suffix:
            target = tail
        phase_started, phase_cpu = perf_counter(), thread_time()
        with self._maintenance_guard(session_id), self._lock:
            phases["guard_wait_ms"] = (perf_counter() - phase_started) * 1000
            phases["guard_wait_cpu_ms"] = (thread_time() - phase_cpu) * 1000
            try:
                phase_started, phase_cpu = perf_counter(), thread_time()
                temporary.unlink(missing_ok=True)
                with temporary.open("xb") as stream:
                    stream.writelines(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                phases["write_flush_ms"] = (perf_counter() - phase_started) * 1000
                phases["write_flush_cpu_ms"] = (thread_time() - phase_cpu) * 1000
                phase_started, phase_cpu = perf_counter(), thread_time()
                if not is_current():
                    return False
                os.replace(temporary, target)
                if not suffix:
                    # A stale proof can never match the new base digest.
                    with suppress(OSError):
                        tail.unlink(missing_ok=True)
                phases["atomic_publish_ms"] = (perf_counter() - phase_started) * 1000
                phases["atomic_publish_cpu_ms"] = (thread_time() - phase_cpu) * 1000
                return True
            finally:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    with suppress(Exception):
                        logger.debug("execution snapshot temporary cleanup failed", exc_info=True)

    def delete(self, session_id: str) -> None:
        """Caller holds the same authoritative maintenance guard used by publish."""
        self.receipts.discard(session_id)
        self._tracker.discard(session_id)
        self.path(session_id).unlink(missing_ok=True)
        self.path(session_id).with_suffix(".tail").unlink(missing_ok=True)
        self.path(session_id).with_suffix(".tmp").unlink(missing_ok=True)
        with self._lock:
            self._observations.pop(session_id, None)


__all__ = [
    "ExecutionCacheObservation",
    "ExecutionSnapshotCache",
    "SourceDigestTracker",
    "SourceHasher",
]
