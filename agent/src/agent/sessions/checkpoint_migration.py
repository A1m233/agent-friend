"""Move a bound session off its legacy snapshot without trusting the new index alone."""

from __future__ import annotations

import logging
import stat
from dataclasses import replace
from pathlib import Path

from .business_index.cancellation import sticky_cancellation
from .cold_history import encode_event
from .query import CancelCheck, check_cancel
from .rollout import RolloutCommitState, RolloutRestoreResult, SessionRolloutRecorder
from .session import Session
from .store import JsonlSessionStore, NotifyingSessionStore, SessionStore, SessionWriterLease

logger = logging.getLogger(__name__)


def _generation(path: Path) -> dict[Path, tuple[int, int, int, int, int]]:
    """Capture only this session's files, never follow a redirected cache folder."""
    files = {}
    if not path.parent.is_dir() or path.parent.is_symlink() or path.parent.is_junction():
        return {}
    for candidate in (path.with_suffix(".tmp"), path.with_suffix(".tail"), path):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or candidate.is_symlink():
            return {}
        files[candidate] = (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )
    return files


def _equivalent(
    session: Session,
    restored: RolloutRestoreResult,
    commit: RolloutCommitState,
    reread: Session,
    cancel_check: CancelCheck,
) -> bool:
    """Compare the committed window and its reconciliation with all business facts."""
    current = reread.restored_rollout
    if (
        current is None
        or current.runtime_blocked
        or current.commit != commit
        or reread.session_id != session.session_id
        or reread.created_at != session.created_at
        or reread.load_diagnostics != session.load_diagnostics
        or reread.has_unresolved_tool_transactions()
        or len(reread.events) != len(session.events)
    ):
        return False
    # A legacy baseline changes the disposition and the history's provenance.
    # A degraded restore legitimately allocates a fresh cache epoch on every read.
    if restored.migration_required:
        if (
            current.disposition != "legacy_migrated"
            or current.exact_continuation_candidate
            or current.history.items != restored.history.items
            or current.history.active_event_uuids != restored.history.active_event_uuids
            or current.model_context != restored.model_context
            or current.cache_epoch != restored.cache_epoch
        ):
            return False
    else:
        parent = restored.commit
        if parent is None:
            return False
        # A rebased entry changes its physical identity and boundary only.
        # v1 had no per-item provenance, which v3 encodes as empty origins.
        if commit.commit_id != parent.commit_id and commit != replace(
            parent,
            schema_version=commit.schema_version,
            segment_id=commit.segment_id,
            commit_id=commit.commit_id,
            boundary="manual_checkpoint",
            item_sources=parent.item_sources or tuple(() for _ in parent.messages),
        ):
            return False
        epoch = current.cache_epoch
        if not restored.exact_continuation_candidate:
            epoch = replace(epoch, epoch_id=restored.cache_epoch.epoch_id)
        if replace(current, commit=restored.commit, cache_epoch=epoch) != restored:
            return False
    for left, right in zip(session.events, reread.events, strict=True):
        check_cancel(cancel_check)
        # Identical locators already describe the same immutable bytes. An older
        # snapshot may instead contain the actual value, in which case compare it.
        if encode_event(left) != encode_event(right) and left != right:
            return False
    return True


def migrate_on_bind(
    store: SessionStore,
    recorder: SessionRolloutRecorder,
    restored: RolloutRestoreResult,
    lease: SessionWriterLease,
    cancel_check: CancelCheck,
) -> None:
    """Called once per cold runtime, after reconciliation and under its writer lease."""
    while isinstance(store, NotifyingSessionStore):
        store = store.inner
    session = recorder.session
    sid = session.session_id
    validate = getattr(lease, "validate", None)
    commit = recorder.latest_commit
    if (
        not isinstance(store, JsonlSessionStore)
        or not callable(validate)
        or commit is None
        or (not commit.exact_eligible and not commit.exact_ineligibility_reason)
        or session.load_diagnostics.parse_error_count
        or restored.runtime_blocked
        or restored.reason == "verified_delivery_gap"
        or recorder.starts_after_corruption
    ):
        return
    # Capture the old generation *before* writing anything. Never retire a
    # newly replaced cache on behalf of a previous reader.
    path = store.legacy_execution_path(sid)
    try:
        files = _generation(path)
    except OSError:
        files = {}
    needs_checkpoint = not restored.migration_required and store.checkpoint_growth(sid) is None
    if not needs_checkpoint and not files:
        return
    if session.has_unresolved_tool_transactions():
        return
    check_cancel(cancel_check)
    validate()
    if needs_checkpoint:
        # Preserve the actual parent even when later deliveries have already
        # been reconciled into the runtime's history. A failed append must
        # propagate, so the next owner verifies the journal before continuing.
        commit = recorder.commit_recovery_checkpoint(commit)

    # This verification is only paid for sessions with obsolete files. A crash
    # anywhere before deletion leaves a valid journal and a retryable cleanup.
    if not files:
        return
    cancel_check = sticky_cancellation(cancel_check)
    try:
        version = store.reader.version(sid)
        store.confirm_journal_version(sid, version)
        # An old snapshot can predate every business index. Ensure the
        # independently loaded projection covers exactly the verified bytes.
        if store._history_version(sid, cancel_check) != version:
            return
        reread = store.read_checkpoint(sid, cancel_check=cancel_check)
        if (
            reread is None
            or reread.loaded_source_version != version
            or not _equivalent(session, restored, commit, reread, cancel_check)
        ):
            return
        check_cancel(cancel_check)
        with store.maintenance_guard(sid):
            validate()
            if store.reader.version(sid) != version or _generation(path) != files:
                return
            # Do not call ExecutionSnapshotCache.delete: the current writer
            # still owns source and receipt proofs that it would invalidate.
            for candidate in files:
                candidate.unlink()
    except Exception:
        check_cancel(cancel_check)
        # A cleanup failure must not invalidate a previously confirmed commit.
        # A lost lease still fails the binding's mandatory final validation.
        logger.warning("deferred legacy snapshot cleanup", exc_info=True)
