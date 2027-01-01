"""Disposable execution snapshots bound to a local journal revision."""

from __future__ import annotations

import json
import logging
import math
import os
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from threading import RLock
from time import perf_counter, thread_time
from typing import TYPE_CHECKING, Any, cast

from ..business_index.cancellation import sticky_cancellation
from ..cold_history import ColdHistory
from ..errors import SessionCorruptError
from ..query import CancelCheck, check_cancel
from ..session import Session
from ..store_types import SourceVersion
from . import blocks
from .codec import RECOVERY_SEMANTICS_VERSION, SNAPSHOT_SCHEMA_VERSION, decode_state, encode_state
from .digests import SnapshotPrefix, SourceDigestTracker, SourceHasher
from .receipts import ReceiptSuffixes
from .revision import Revision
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
        or header.get("semantics") not in (2, 3, RECOVERY_SEMANTICS_VERSION)
        or header.get("session_id") != session_id
        or (
            header.get("source_anchor") is not None
            and (
                header.get("semantics") != RECOVERY_SEMANTICS_VERSION
                or not isinstance(header["source_anchor"], str)
                or len(header["source_anchor"]) != 64
            )
        )
        or (
            not isinstance(header.get("source_sha256"), str)
            and (
                header.get("semantics") != RECOVERY_SEMANTICS_VERSION
                or header.get("source_sha256") is not None
            )
        )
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
    ) -> TerminalSuffix | None:
        # A newer journal can contain business facts *after* the last published
        # terminal. Verify the terminal's range before looking at those facts.
        try:
            stream = self.path(session_id).with_suffix(".tail").open("rb")
        except FileNotFoundError:
            return None
        with stream:
            encoded = stream.read(4097)
        if len(encoded) > 4096:
            raise ValueError("oversized snapshot suffix proof")
        terminal, start = _header(encoded, session_id)
        proof = _verified_state(encoded, start, cancel_check)
        end = terminal["source_version"]
        base = header["source_version"]
        if (
            not isinstance(proof, dict)
            or end[:2] != base[:2]
            or not base[2] < end[2] <= version[2]
            or (end[2] == version[2] and end != list(version))
            or proof.get("base_sha256") != header.get("source_sha256")
            or proof.get("base_anchor") != header.get("source_anchor")
            or proof.get("base_size") != base[2]
            or not isinstance(proof.get("suffix_sha256"), str)
            or not isinstance(proof.get("commit_id"), str)
        ):
            raise ValueError("snapshot suffix metadata mismatch")
        return TerminalSuffix(end[2] - base[2], proof["suffix_sha256"], proof["commit_id"])

    def try_load(
        self,
        session_id: str,
        *,
        source_version: SourceVersion,
        read_source: Callable[[], tuple[SourceVersion, SourceHasher]],
        is_current: Callable[[], bool],
        cancel_check: CancelCheck = None,
        read_revision: Callable[
            [int], AbstractContextManager[tuple[Revision, Revision, Iterator[bytes]]]
        ]
        | None = None,
        history: ColdHistory | None = None,
    ) -> Session | None:
        cancel_check = sticky_cancellation(cancel_check)
        check_cancel(cancel_check)
        terminal = None
        receipt = None
        try:
            header, snapshot_bytes, load_state = _snapshot_header(
                self.path(session_id), session_id, cancel_check
            )
            base_version = cast(SourceVersion, tuple(header["source_version"]))
            anchor = header.get("source_anchor")
            if not anchor and not header.get("source_sha256"):
                raise ValueError("missing snapshot source proof")
            suffix_size = source_version[2] - base_version[2]
            if base_version != source_version:
                if (
                    not anchor
                    or read_revision is None
                    or base_version[:2] != source_version[:2]
                    or suffix_size <= 0
                    or header["semantics"] != RECOVERY_SEMANTICS_VERSION
                ):
                    raise ValueError("snapshot source mismatch")
                receipt = self.receipts.get(session_id, source_version)
                completed = receipt.before if receipt is not None else source_version
                if base_version != completed:
                    terminal = self._terminal_suffix(session_id, header, completed, cancel_check)
            state = load_state()
            del load_state
            check_cancel(cancel_check)
            session = decode_state(state, session_id, history=history)
            del state
            restored = session.restored_rollout
            if restored is None or restored.commit is None:
                raise ValueError("missing snapshot commit")
            prefix = SnapshotPrefix(
                base_version,
                header.get("source_sha256"),
                snapshot_bytes,
                restored.commit.segment_id,
                restored.commit.schema_version,
                anchor=anchor,
            )
            if suffix_size and not prefix.covers_growth(source_version):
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
        full: SourceHasher | None = None
        upgrade: Revision | None = None
        delta = sha256()
        token = ""
        read_bytes = 0
        valid = False
        if anchor and read_revision is not None:
            try:
                with read_revision(base_version[2]) as (base, current, lines):
                    read_bytes = base.bytes_read + suffix_size
                    if suffix_size:
                        read_bytes += current.bytes_read
                    if current.version == source_version and base.anchor == anchor:
                        rows = replay_suffix(
                            session,
                            lines,
                            delta,
                            terminal,
                            receipt,
                            cancel_check,
                            extra=suffix_size
                            - (terminal.size if terminal else 0)
                            - (receipt.size if receipt else 0),
                            history=history,
                            start=base_version[2],
                        )
                        prefix = replace(prefix, suffix_rows=rows)
                        token = current.token
                        valid = True
            except _INVALID_STATE:
                check_cancel(cancel_check)
        else:
            # Unanchored legacy snapshots need a complete byte proof once.
            verified_version, full = read_source()
            token = full.hexdigest()
            read_bytes = source_version[2]
            valid = verified_version == source_version and token == prefix.source_sha256
            if valid and read_revision is not None:
                with read_revision(source_version[2]) as (_, current, _lines):
                    valid = current.version == source_version
                    read_bytes += current.bytes_read
                    upgrade = current
                    token = current.token
        elapsed = (perf_counter() - started) * 1000
        if not valid or not is_current():
            self._tracker.discard(session_id)
            self._observe(
                session_id,
                ExecutionCacheObservation(
                    "source_changed",
                    elapsed,
                    read_bytes,
                    snapshot_bytes,
                ),
            )
            return None
        check_cancel(cancel_check)
        self._tracker.accept(session_id, source_version, full, prefix=prefix, suffix=delta)
        session.loaded_source_version = source_version
        session.execution_snapshot_digest = token
        if upgrade is not None:
            # A compatible legacy cache lacks the bounded verification fields.
            # Upgrade even on a read-only visit so the next process can reuse it.
            self.publish(
                session,
                restored.commit,
                source_version=source_version,
                is_current=is_current,
                revision=lambda: upgrade,
            )
            check_cancel(cancel_check)
        self._observe(
            session_id,
            ExecutionCacheObservation(
                "hit",
                elapsed,
                read_bytes,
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
        revision: Callable[[], Revision] | None = None,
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

    def delete(self, session_id: str) -> None:
        """Caller holds the same authoritative maintenance guard used by publish."""
        self.receipts.discard(session_id)
        self._tracker.discard(session_id)
        self.path(session_id).unlink(missing_ok=True)
        self.path(session_id).with_suffix(".tail").unlink(missing_ok=True)
        self.path(session_id).with_suffix(".tmp").unlink(missing_ok=True)
        with self._lock:
            self._observations.pop(session_id, None)


def _snapshot_header(
    path: Path, session_id: str, cancel_check: CancelCheck
) -> tuple[dict[str, Any], int, Callable[[], object]]:
    raw, size, read = blocks.open_snapshot(path, _finite_float, cancel_check)
    header, offset = _header(raw, session_id)
    return header, size, read or (lambda: _verified_state(raw, offset, cancel_check))


__all__ = [
    "ExecutionCacheObservation",
    "ExecutionSnapshotCache",
    "SourceDigestTracker",
    "SourceHasher",
]
