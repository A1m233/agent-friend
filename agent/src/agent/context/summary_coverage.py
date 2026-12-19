"""Provenance of a summary produced after an explicit input-capacity refusal."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import replace
from hashlib import sha256
from typing import TYPE_CHECKING

from ..messages import Message
from .errors import ContextCompactionUnavailableError
from .protocol import MAX_SUMMARY_REQUESTS, CompactionRecord, PriorSummary, SummaryCoverage
from .turns import is_real_user_message, safe_compaction_boundaries

if TYPE_CHECKING:
    from ..sessions import Event


def checkpoint_prefix_digest(uuids: Iterable[str]) -> str:
    """Bind a boundary to its ordered immutable identities, including prior edits."""
    return sha256(json.dumps(list(uuids), separators=(",", ":")).encode()).hexdigest()


def _mismatch() -> ContextCompactionUnavailableError:
    return ContextCompactionUnavailableError(
        "会话已变化，请按最新内容重新恢复。", reason="source_changed"
    )


def with_summary_coverage(
    record: CompactionRecord,
    prefix: list[Message],
    omitted_turns: tuple[tuple[str, ...], ...],
    prior: PriorSummary | None,
    summary_source: Sequence[Message],
) -> CompactionRecord:
    """Bind the actual transcript, before the effective prefix is folded away."""
    if not omitted_turns and getattr(prior, "checkpoint_version", 1) != 5:
        return record
    sources = tuple(item.uuid for item in summary_source)
    replaced = tuple(item.uuid for item in prefix)
    if not sources or not replaced or record.covered_through_uuid != replaced[-1]:
        raise _mismatch()
    if prior is not None and (
        not getattr(prior, "checkpoint_id", "")
        or not any(
            item.meta.get("synthetic") == "context_summary"
            and item.meta.get("compaction_id") == prior.checkpoint_id
            for item in summary_source
        )
    ):
        raise _mismatch()

    # Only whole leading user turns may be skipped. Catalog and other temporary
    # items not rendered by the transcript do not count as omitted turns.
    if omitted_turns:
        starts = [i for i, item in enumerate(prefix) if is_real_user_message(item)]
        starts.append(len(prefix))
        boundaries = set(safe_compaction_boundaries(prefix))
        if len(omitted_turns) >= min(len(starts), MAX_SUMMARY_REQUESTS):
            raise _mismatch()
        for index, turn in enumerate(omitted_turns):
            start, end = starts[index : index + 2]
            if (
                (start and start not in boundaries)
                or end not in boundaries
                or turn != replaced[start:end]
            ):
                raise _mismatch()
    omitted = {uid for turn in omitted_turns for uid in turn}
    selected = set(sources)
    if (
        len(set(replaced)) != len(replaced)
        or selected.intersection(omitted)
        or tuple(uid for uid in replaced if uid in selected) != sources
        or record.source_user_event_uuid in omitted
    ):
        raise _mismatch()
    return replace(
        record,
        checkpoint_version=5,
        summary_source_from_uuid=sources[0],
        omitted_before_count=len(omitted_turns),
        coverage=SummaryCoverage(
            replaced, sources, omitted_turns, prior.checkpoint_id if prior else ""
        ),
    )


def _business_digest(rows: tuple[tuple[str, ...], ...], positions: dict[str, int]) -> str:
    """Bind the source identities to actual adoption order, not physical receipt order."""
    ids = {uid for row in rows for uid in row}
    if not ids <= positions.keys():
        return ""
    return checkpoint_prefix_digest(sorted(ids, key=positions.__getitem__))


def _identities(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, (tuple, list)) or any(
        not isinstance(uid, str) or not uid for uid in raw
    ):
        return ()
    return tuple(raw)


def _decode_coverage(
    comp: Event, parent: Event | None, positions: dict[str, int]
) -> SummaryCoverage | None:
    """Validate a single link even when its old model items have been folded away."""
    payload = comp.payload
    raw = payload.get("coverage")
    if not isinstance(raw, dict):
        return None
    replaced = _identities(raw.get("replaced_uuids"))
    sources = _identities(raw.get("summary_source_uuids"))
    turns = raw.get("omitted_turns")
    rows = raw.get("source_event_uuids")
    if (
        not replaced
        or not sources
        or not isinstance(turns, (tuple, list))
        or not isinstance(rows, (tuple, list))
        or len(rows) != len(replaced)
        or any(not isinstance(row, (tuple, list)) or (row and not _identities(row)) for row in rows)
    ):
        return None
    origins = tuple(tuple(row) for row in rows)
    omitted = tuple(_identities(turn) for turn in turns)
    parent_id = parent.uuid if parent is not None else ""
    inherited = parent is not None and parent.payload.get("checkpoint_version") == 5
    if (
        raw.get("parent_checkpoint_id") != parent_id
        or not (omitted or inherited)
        or len(omitted) >= MAX_SUMMARY_REQUESTS
        or len(omitted) != payload.get("omitted_before_count")
        or any(len(turn) < 2 for turn in omitted)
        or len(set(replaced)) != len(replaced)
        or replaced[-1] != payload.get("covered_through_uuid")
        or checkpoint_prefix_digest(replaced) != payload.get("model_prefix_sha256")
        or payload.get("retained_from_uuid") in replaced
        or payload.get("summary_message_uuid") in replaced
        or payload.get("summary_source_from_uuid") != sources[0]
    ):
        return None

    # A previously unmaterialized summary can be the transcript's first
    # source even though the parent commit still contains its original items.
    actual = sources
    active = replaced
    if parent is not None:
        summary_id = parent.payload.get("summary_message_uuid")
        if summary_id and summary_id not in sources:
            return None
        if sources[0] not in replaced:
            covered = parent.payload.get("covered_through_uuid")
            if (
                (summary_id and summary_id != sources[0])
                or not isinstance(covered, str)
                or covered not in replaced
            ):
                return None
            end = replaced.index(covered) + 1
            if summary_id and checkpoint_prefix_digest(replaced[:end]) != parent.payload.get(
                "model_prefix_sha256"
            ):
                return None
            active = replaced[end:]
            actual = sources[1:]
    source_ids = set(actual)
    if tuple(uid for uid in active if uid in source_ids) != actual:
        return None
    if omitted:
        skipped = tuple(uid for turn in omitted for uid in turn)
        if (
            source_ids.intersection(skipped)
            or payload.get("source_user_event_uuid") in skipped
            or skipped[0] not in active
        ):
            return None
        start = active.index(skipped[0])
        if active[start : start + len(skipped)] != skipped:
            return None
        mapped = dict(zip(replaced, origins, strict=True))
        if any(not mapped[turn[0]] for turn in omitted):
            return None
    digest = _business_digest(origins, positions)
    if not digest or raw.get("business_source_sha256") != digest:
        return None
    return SummaryCoverage(replaced, sources, omitted, parent_id, origins, digest)


def _applied(events: Iterable[Event]) -> Iterable[Event]:
    # Imported here to avoid loading the session package while context initializes.
    from ..sessions.errors import SessionCorruptError
    from ..sessions.steering import iter_application_events

    try:
        yield from iter_application_events(events, {})
    except (SessionCorruptError, KeyError) as exc:
        raise _mismatch() from exc


def bind_coverage(
    record: CompactionRecord,
    prefix: list[Message],
    events: list[Event],
    prior: PriorSummary | None,
) -> CompactionRecord:
    """The earliest skipped user turn bounds memory, including on later compressions."""
    from ..sessions.active_history import AppliedHistory
    from ..sessions.errors import SessionCorruptError
    from ..sessions.history_sources import message_source_uuids

    coverage = record.coverage
    if coverage is None or coverage.parent_checkpoint_id != (prior.checkpoint_id if prior else ""):
        raise _mismatch()
    replaced = tuple(item.uuid for item in prefix)
    if prior is None or prior.materialized:
        if replaced != coverage.replaced_uuids:
            raise _mismatch()
    else:
        if prior.covered_through_uuid not in replaced:
            raise _mismatch()
        suffix = replaced[replaced.index(prior.covered_through_uuid) + 1 :]
        if not suffix or coverage.replaced_uuids[-len(suffix) :] != suffix:
            raise _mismatch()
    applied = AppliedHistory()
    try:
        applied.extend(events)
        origins = tuple(message_source_uuids(item, applied) for item in prefix)
    except (SessionCorruptError, KeyError) as exc:
        raise _mismatch() from exc
    mapped = dict(zip(replaced, origins, strict=True))
    if any(not mapped[turn[0]] for turn in coverage.omitted_turns):
        raise _mismatch()
    omitted = {source for turn in coverage.omitted_turns for uid in turn for source in mapped[uid]}
    if record.source_user_event_uuid in omitted:
        raise _mismatch()
    coverage = replace(
        coverage,
        replaced_uuids=replaced,
        source_event_uuids=origins,
        business_source_sha256=_business_digest(origins, applied.model_positions),
    )
    # No user turn before the gap can be newly claimed. Retain only a verified
    # earlier boundary, never the end of a later, disjoint summarized range.
    covered = prior.business_covered_through_uuid if prior is not None else ""
    business_digest = ""
    if covered:
        end = next(index for index, event in enumerate(events) if event.uuid == covered)
        if omitted.intersection(event.uuid for event in events[: end + 1]):
            raise _mismatch()
        business_digest = checkpoint_prefix_digest(event.uuid for event in events[: end + 1])
    return replace(
        record,
        coverage=coverage,
        model_prefix_sha256=checkpoint_prefix_digest(replaced),
        business_covered_through_uuid=covered,
        business_prefix_sha256=business_digest,
    )


def verified_coverage(events: list[Event], comp: Event) -> SummaryCoverage | None:
    """Check every link back to the first omission in one pass over the active branch."""
    positions: dict[str, int] = {}
    parent: Event | None = None
    for index, event in enumerate(_applied(events)):
        if event.type != "compaction":
            positions[event.uuid] = index
            continue
        if event.payload.get("checkpoint_version") == 5:
            coverage = _decode_coverage(event, parent, positions)
            if coverage is None:
                return None
            # Neither a syntactically valid later digest nor re-summarizing a
            # parent may advance the memory marker across an omitted interval.
            expected = ""
            if parent is not None:
                expected = parent.payload.get("business_covered_through_uuid", "")
                if parent.payload.get("checkpoint_version", 1) in (1, 2):
                    expected = parent.payload.get("covered_through_uuid", "")
            if event.payload.get("business_covered_through_uuid") != expected:
                return None
            if event.uuid == comp.uuid:
                return coverage
        parent = event
        positions[event.uuid] = index
    return None
