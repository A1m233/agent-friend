"""Read the continuation of the current task from either page representation."""

import sqlite3
from collections import OrderedDict
from collections.abc import Callable
from threading import Lock

from ...errors import AgentError
from ..continuation import ContinuationTarget, continuation_target
from ..events import Event
from ..query import CancelCheck, check_cancel
from ..store_types import SourceVersion

_TURNS = "kind IN ('user_message','user_input_received','system_trigger')"
_CONTROL = "kind IN ('run_started','run_terminal','run_error')"
# starts_execution checks a receipt marker with "is True" and treats an
# unmarked legacy user message or trigger as an execution unless deferred.
# Preserve Python truthiness, including old JSON values outside the bool schema.
_DEFERRED_TYPE = "json_type(recovery,'$.meta.deferred_delivery')"
_DEFERRED = "json_extract(recovery,'$.meta.deferred_delivery')"
_NOT_DEFERRED = (
    f"CASE {_DEFERRED_TYPE} WHEN 'array' THEN {_DEFERRED}='[]' WHEN 'object' THEN {_DEFERRED}='{{}}' "
    f"WHEN 'text' THEN {_DEFERRED}='' ELSE COALESCE({_DEFERRED},0)=0 END"
)
_MARKER = "json_type(recovery,'$.meta.input_starts_run')"
EXECUTION_START = (
    f"((kind IN ('user_message','user_input_received') AND {_MARKER}='true') "
    f"OR ((kind='system_trigger' OR (kind='user_message' AND {_MARKER} IS NULL)) AND ({_NOT_DEFERRED})))"
)
PAGE_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS page_turn_start ON events(active,position) WHERE active=1 AND {_TURNS}",
    f"CREATE INDEX IF NOT EXISTS page_execution_start ON events(active,position) WHERE active=1 AND {EXECUTION_START}",
    f"CREATE INDEX IF NOT EXISTS page_run_state ON events(active,position) WHERE active=1 AND {_CONTROL}",
    "CREATE INDEX IF NOT EXISTS page_recovery ON events(active,position) WHERE active=1 AND recovery IS NOT NULL",
)
TAIL_INDEXES = (
    f"CREATE INDEX IF NOT EXISTS chat_tail_execution_start ON chat_tail_rows(generation,pos) WHERE {EXECUTION_START}",
    f"CREATE INDEX IF NOT EXISTS chat_tail_control ON chat_tail_rows(generation,pos) WHERE {_CONTROL}",
    "CREATE INDEX IF NOT EXISTS chat_tail_recovery ON chat_tail_rows(generation,pos) WHERE recovery IS NOT NULL",
)


class RecoveryCache:
    """Reuse the same version's compact result across older pages of that session."""

    def __init__(self) -> None:
        self._results: OrderedDict[
            tuple[str, str], tuple[SourceVersion, tuple[str, str, str] | None]
        ] = OrderedDict()
        self._lock = Lock()

    def read(
        self,
        key: tuple[str, str],
        version: SourceVersion,
        resolve: Callable[[], ContinuationTarget | None],
    ) -> ContinuationTarget | None:
        with self._lock:
            entry = self._results.get(key)
            if entry is not None and entry[0] == version:
                self._results.move_to_end(key)
                packed = entry[1]
                return (
                    ContinuationTarget(packed[0], packed[1], Event.from_jsonl(packed[2]))
                    if packed
                    else None
                )
        result = resolve()
        packed = (
            (result.source_run_id, result.root_run_id, result.user_event.to_jsonl())
            if result
            else None
        )
        if packed is not None and sum(map(len, packed)) > 64 * 1024:
            return result
        with self._lock:
            self._results[key] = version, packed
            self._results.move_to_end(key)
            if len(self._results) > 128:
                self._results.popitem(last=False)
        return result


def latest_legacy_row(
    db: sqlite3.Connection, kinds: tuple[str, ...], *, minimum: int, predicate: str
) -> sqlite3.Row | None:
    # v5-v7 already index (active,kind,position). Seek each requested kind
    # independently so a display read never has to upgrade the index or scan
    # unrelated kinds to find the latest matching position.
    candidates = (
        db.execute(
            f"SELECT position,kind,recovery FROM events WHERE active=1 AND kind=? AND position>=? "
            f"AND {predicate} ORDER BY position DESC LIMIT 1",
            (kind, minimum),
        ).fetchone()
        for kind in kinds
    )
    return max(
        (row for row in candidates if row is not None),
        key=lambda row: row["position"],
        default=None,
    )


def recover(
    db: sqlite3.Connection,
    *,
    tail_generation: str | None,
    start: int,
    check: CancelCheck,
    legacy_indexes: bool = False,
) -> ContinuationTarget | None:
    args: tuple[int] | tuple[str, int]
    if tail_generation is None:
        source, pos, args = "events WHERE active=1", "position", (start,)
    else:
        source, pos, args = "chat_tail_rows WHERE generation=?", "pos", (tail_generation, start)
    scope = f"{source} AND {pos}>=?"
    # A task with no run status, a running task, or a final completion needs
    # no reconciliation of earlier tool calls. For any other terminal state let
    # continuation_target check the entire current task, including open tools.
    if legacy_indexes:
        latest = latest_legacy_row(
            db, ("run_started", "run_terminal", "run_error"), minimum=start, predicate="1"
        )
    else:
        latest = db.execute(
            f"SELECT recovery FROM {scope} AND {_CONTROL} ORDER BY {pos} DESC LIMIT 1", args
        ).fetchone()
    if latest is None:
        return None
    if latest["recovery"] is not None:
        last = Event.from_jsonl(latest["recovery"])
        if last.type == "run_started" or (
            last.type == "run_terminal" and last.payload.get("status") == "completed"
        ):
            return None
    facts = []
    for row in db.execute(
        f"SELECT recovery FROM {scope} AND recovery IS NOT NULL ORDER BY {pos}", args
    ):
        check_cancel(check)
        facts.append(Event.from_jsonl(row[0]))
    try:
        return continuation_target(facts)
    except AgentError:
        return None
