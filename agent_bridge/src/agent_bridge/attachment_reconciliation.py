"""Rebuild canonical attachment reachability from committed source records."""

from __future__ import annotations

import logging
import sqlite3
import time
from threading import Event

from agent.attachments.reference_index import retained_assets
from agent.paths import session_delivery_db_path, session_requests_db_path
from agent.scheduled_tasks.store import ScheduledTaskStore
from agent.session_delivery.store import SessionDeliveryStore
from agent.session_requests.store import SessionRequestStore
from agent.sessions.reading import session_reader

from .assembly import BridgeRuntime
from .settings import BridgeSettings

logger = logging.getLogger(__name__)


def migration_attachment_ids(settings: BridgeSettings) -> list[str] | None:
    """Local (non-transferred) ledgers must not lose their original blobs."""
    root = settings.sessions_dir.parent
    ledgers = (
        (
            settings.scheduled_tasks_db or root / "scheduled-tasks" / "scheduled-tasks.db",
            ScheduledTaskStore.attachment_sources,
        ),
        (
            settings.session_requests_db or session_requests_db_path(root),
            SessionRequestStore.attachment_sources,
        ),
        (session_delivery_db_path(root), SessionDeliveryStore.attachment_sources),
    )
    try:
        return sorted(set().union(*(retained_assets(path, sources) for path, sources in ledgers)))
    except (ValueError, OSError, sqlite3.Error):
        # The owner can still back up the current data. Replacement requires a
        # known inventory and therefore fails closed on a null or missing field.
        logger.warning("local attachment inventory unavailable", exc_info=True)
        return None


def reconcile_attachments(
    runtime: BridgeRuntime, stopping: Event | None = None
) -> dict[str, int] | None:
    store = runtime.attachment_store
    if store is None:
        return None

    def check() -> None:
        if stopping is not None and stopping.is_set():
            raise InterruptedError("attachment reconciliation stopped")

    try:
        with store.reference_guard:
            check()
            now = time.time()
            candidates = store.gc_candidates(now=now) if stopping is not None else None
            if candidates == set():
                return store.reconcile(
                    set(), now=now, eligible_asset_ids=candidates, cancel_check=check
                )
            token, marked = store.publications.snapshot()
        # Follow publication order without holding the attachment lock while
        # reading business ledgers. A request may finish as soon as the execution
        # has placed that asset in the session journal.
        if runtime.scheduled_task_store is not None:
            marked.update(runtime.scheduled_task_store.referenced_assets(candidates, check=check))
        if runtime.session_request_service is not None:
            marked.update(
                runtime.session_request_service.store.referenced_assets(candidates, check=check)
            )
        if runtime.session_delivery is not None:
            marked.update(runtime.session_delivery.store.referenced_assets(candidates, check=check))
        marked.update(session_reader(runtime.persistent_store).raw_asset_marks(candidates, check))
        with store.reference_guard, store.publications.sweep(token):
            check()
            # Freeze the sweep deadline to the candidate lookup's instant. An asset
            # that aged across the grace threshold during the mark has not been checked.
            result = (
                store.reconcile(marked, now=now, eligible_asset_ids=candidates, cancel_check=check)
                if candidates is not None
                else store.reconcile(marked)
            )
            logger.info(
                "attachment reconciliation complete marked=%d result=%s", len(marked), result
            )
            return result
    except InterruptedError:
        return None
    except Exception:
        logger.exception("attachment reconciliation failed")
        return None
