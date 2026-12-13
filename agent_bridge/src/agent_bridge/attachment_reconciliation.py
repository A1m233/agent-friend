"""Rebuild canonical attachment reachability from committed source records."""

from __future__ import annotations

import logging
import time
from threading import Event

from agent.sessions.reading import session_reader

from .assembly import BridgeRuntime

logger = logging.getLogger(__name__)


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
            # Follow publication order. A request may finish and release its reference
            # as soon as the execution has placed that asset in the session journal.
            marked: set[str] = set()
            if runtime.scheduled_task_store is not None:
                marked.update(
                    runtime.scheduled_task_store.referenced_assets(candidates, check=check)
                )
            if runtime.session_request_service is not None:
                marked.update(
                    runtime.session_request_service.store.referenced_assets(candidates, check=check)
                )
            if runtime.session_delivery is not None:
                marked.update(
                    runtime.session_delivery.store.referenced_assets(candidates, check=check)
                )
            marked.update(
                session_reader(runtime.persistent_store).raw_asset_marks(candidates, check)
            )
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
