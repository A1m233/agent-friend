"""Durable model-transcript rollout embedded in one session JSONL stream."""

from __future__ import annotations

import copy
import json
import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from time import perf_counter
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

from llm_providers import ProviderRequestWitness

from ..messages import Message
from .cache_epoch import CacheEnvelopeState, PreparedCacheEpoch, SessionCacheEpoch
from .errors import (
    SessionCorruptError,
    SessionError,
    SessionPersistError,
    SessionWriterConflictError,
)
from .events import ROLLOUT_EVENT_TYPES, Event
from .model_context import (
    CalendarState,
    ModelContextSnapshot,
    SessionModelContext,
)
from .model_history import (
    HistoryRecoveryError,
    HistoryRelation,
    SessionModelHistory,
    message_source_uuids,
    model_relevant_event_uuids,
)
from .mutations import serialized_session
from .query import CancelCheck, check_cancel
from .rollout_changes import Changes, changes_between
from .rollout_encoding import IdentityPrefix, RolloutEncoder, fingerprint
from .rollout_integrity import (
    ROLLOUT_SCHEMA_VERSION,
    CommitBindings,
    commit_binding,
    context_digest,
    item_binding,
    session_identity,
    valid_context_binding,
)
from .rollout_items import ReplayItem, RolloutItems, SpilledItem
from .session import Session
from .store import SessionStore, append_session_events

if TYPE_CHECKING:
    from .execution_cache.digests import SourceHasher

RolloutBoundary = Literal[
    "legacy_migration",
    "user_input_accepted",
    "provider_input_accepted",
    "assistant_completed",
    "assistant_interrupted",
    "tool_call_received",
    "tool_result_completed",
    "model_output_rejected",
    "manual_checkpoint",
]

# Measured from the end of the last accepted independent commit. The bytes
# spent writing that complete window must never trigger another rollover.
CHECKPOINT_BYTES = 32 * 1024 * 1024
CHECKPOINT_ROWS = 8_192

_SENSITIVE_KEY_PARTS = (
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "authorization",
    "cookie",
    "credential",
    "client_secret",
    "password",
    "host_permission_credential",
)


_ENCODER = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _canonical(value: object) -> str:
    return _ENCODER.encode(value)


def _digest(label: str, value: object) -> str:
    payload = _canonical(value).encode("utf-8")
    return sha256(f"agent-friend:{label}:v1\0".encode() + payload).hexdigest()


def _is_sensitive_key(key: object) -> bool:
    normalized = str(key).strip().casefold().replace("-", "_")
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def _sanitize_value(value: Any) -> tuple[Any, int]:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        redacted = 0
        for raw_key, raw_value in value.items():
            key = str(raw_key)
            if _is_sensitive_key(key):
                redacted += 1
                continue
            sanitized, nested = _sanitize_value(raw_value)
            result[key] = sanitized
            redacted += nested
        return result, redacted
    if isinstance(value, (list, tuple)):
        result_items: list[Any] = []
        redacted = 0
        for item in value:
            sanitized, nested = _sanitize_value(item)
            result_items.append(sanitized)
            redacted += nested
        return result_items, redacted
    if value is None or isinstance(value, (str, int, float, bool)):
        return value, 0
    return str(value), 0


def serialize_message(message: Message) -> tuple[dict[str, Any], int]:
    """Serialize one adopted Message while filtering credential-shaped metadata keys."""

    raw = message.to_dict()
    # The model keeps immutable tool images. Match the journal's JSON arrays
    # in memory too, so a verified reread compares equal to the original commit.
    if "images" in raw:
        raw["images"] = list(raw["images"])
    sanitized_meta, redacted = _sanitize_value(raw.get("meta", {}))
    raw["meta"] = sanitized_meta
    return raw, redacted


def deserialize_message(value: object) -> Message:
    if not isinstance(value, dict):
        raise ValueError("rollout message must be an object")
    role = value.get("role")
    content = value.get("content")
    timestamp = value.get("timestamp")
    if role not in {"system", "user", "assistant", "tool"}:
        raise ValueError(f"unsupported rollout message role: {role!r}")
    if not isinstance(content, str) or not isinstance(timestamp, str):
        raise ValueError("rollout message content/timestamp invalid")
    return Message.from_dict(cast(dict[str, Any], value))


def serialize_model_context(context: SessionModelContext | ModelContextSnapshot) -> dict[str, Any]:
    snapshot = context.snapshot if isinstance(context, SessionModelContext) else context
    calendar = snapshot.calendar
    return {
        "initialized": sorted(snapshot.initialized),
        "calendar": (
            {
                "local_date": calendar.local_date.isoformat(),
                "timezone": calendar.timezone,
            }
            if calendar is not None
            else None
        ),
        "surface": snapshot.surface,
        "channel": snapshot.channel,
        "approval_mode": snapshot.approval_mode,
        "approval_version": snapshot.approval_version,
        "runtime_capabilities": snapshot.runtime_capabilities,
        "capability_catalog": snapshot.capability_catalog,
        "skill_bindings": snapshot.skill_bindings,
    }


def deserialize_model_context(value: object) -> SessionModelContext:
    if not isinstance(value, dict):
        return SessionModelContext()
    raw_calendar = value.get("calendar")
    calendar = None
    if isinstance(raw_calendar, dict):
        raw_date = raw_calendar.get("local_date")
        timezone = raw_calendar.get("timezone")
        if isinstance(raw_date, str) and isinstance(timezone, str):
            from datetime import date

            calendar = CalendarState(date.fromisoformat(raw_date), timezone)
    initialized = value.get("initialized", [])
    allowed = {
        "calendar",
        "surface",
        "channel",
        "permission",
        "runtime_capabilities",
        "capability_catalog",
        "skill_bindings",
    }
    return SessionModelContext(
        ModelContextSnapshot(
            initialized=cast(
                Any,
                frozenset(
                    item for item in initialized if isinstance(item, str) and item in allowed
                ),
            ),
            calendar=calendar,
            surface=value.get("surface") if isinstance(value.get("surface"), str) else None,
            channel=value.get("channel") if isinstance(value.get("channel"), str) else None,
            approval_mode=(
                value.get("approval_mode") if isinstance(value.get("approval_mode"), str) else None
            ),
            approval_version=(
                value.get("approval_version")
                if isinstance(value.get("approval_version"), int)
                else None
            ),
            runtime_capabilities=(
                value.get("runtime_capabilities")
                if isinstance(value.get("runtime_capabilities"), str)
                else None
            ),
            capability_catalog=(
                value.get("capability_catalog")
                if isinstance(value.get("capability_catalog"), str)
                else None
            ),
            skill_bindings=value.get("skill_bindings")
            if isinstance(value.get("skill_bindings"), str)
            else None,
        )
    )


def _manifest_from_parts(
    *,
    epoch_id: str,
    generation: int,
    reason: str,
    envelope: CacheEnvelopeState | None,
    history_generation: int,
    compaction_id: str | None,
    schema_version: int = ROLLOUT_SCHEMA_VERSION,
) -> dict[str, Any]:
    redacted_fields = 0
    manifest: dict[str, Any] = {
        "version": schema_version,
        "cache_epoch_id": epoch_id,
        "generation": generation,
        "reason": reason,
        "transcript_schema_version": schema_version,
        "history_generation": history_generation,
        "compaction_id": compaction_id,
        "envelope": None,
        "redacted_fields": 0,
    }
    if envelope is not None:
        canonical_fields: dict[str, str] = {}
        for key, raw in {
            "tools": envelope.tools,
            "settings": envelope.settings,
            "model_route": envelope.model_route,
        }.items():
            try:
                parsed = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                canonical_fields[key] = raw
                continue
            sanitized, count = _sanitize_value(parsed)
            redacted_fields += count
            canonical_fields[key] = _canonical(sanitized)
        manifest["envelope"] = {
            "persona_id": envelope.persona_id,
            "system_prompt": envelope.system_prompt,
            **canonical_fields,
        }
    manifest["redacted_fields"] = redacted_fields
    manifest["fingerprint"] = _digest("epoch-manifest", manifest)
    return manifest


def serialize_epoch(
    epoch: SessionCacheEpoch,
    *,
    history_generation: int,
    compaction_id: str | None,
    schema_version: int = ROLLOUT_SCHEMA_VERSION,
) -> dict[str, Any]:
    return _manifest_from_parts(
        epoch_id=epoch.epoch_id,
        generation=epoch.generation,
        reason=epoch.reason,
        envelope=epoch.envelope,
        history_generation=history_generation,
        compaction_id=compaction_id,
        schema_version=schema_version,
    )


def serialize_prepared_epoch(
    prepared: PreparedCacheEpoch,
    *,
    history_generation: int,
    compaction_id: str | None,
) -> dict[str, Any]:
    return _manifest_from_parts(
        epoch_id=prepared.epoch_id,
        generation=prepared.update.generation,
        reason=prepared.update.reason,
        envelope=prepared.envelope,
        history_generation=history_generation,
        compaction_id=compaction_id,
    )


def _replay_manifest_snapshot(value: object) -> dict[str, Any] | None:
    """Copy both mutable levels, including the fingerprint, for one replay comparison.

    Only plain scalars whose equality implies identical canonical JSON can be reused.
    In particular, True, 1 and 1.0 compare equal but have distinct v1 digests.
    """
    if type(value) is not dict:
        return None
    snapshot = value.copy()
    for key, item in snapshot.items():
        if type(key) is not str:
            return None
        if key == "envelope" and type(item) is dict:
            envelope = item.copy()
            if any(
                type(k) is not str or (v is not None and type(v) is not str)
                for k, v in envelope.items()
            ):
                return None
            snapshot[key] = envelope
        elif item is not None and type(item) is not str and type(item) is not int:
            return None
    return snapshot


def deserialize_epoch(value: object) -> SessionCacheEpoch:
    if not isinstance(value, dict) or value.get("version") not in (1, 2, ROLLOUT_SCHEMA_VERSION):
        raise ValueError("unsupported epoch manifest")
    fingerprint = value.get("fingerprint")
    unsigned = dict(value)
    unsigned.pop("fingerprint", None)
    if not isinstance(fingerprint, str) or fingerprint != _digest("epoch-manifest", unsigned):
        raise ValueError("epoch manifest fingerprint mismatch")
    epoch_id = value.get("cache_epoch_id")
    generation = value.get("generation")
    reason = value.get("reason")
    if (
        not isinstance(epoch_id, str)
        or not isinstance(generation, int)
        or not isinstance(reason, str)
    ):
        raise ValueError("epoch manifest identity invalid")
    raw_envelope = value.get("envelope")
    envelope = None
    if raw_envelope is not None:
        if not isinstance(raw_envelope, dict):
            raise ValueError("epoch envelope invalid")
        required = ("system_prompt", "tools", "settings", "model_route")
        if any(not isinstance(raw_envelope.get(key), str) for key in required):
            raise ValueError("epoch envelope fields invalid")
        persona_id = raw_envelope.get("persona_id")
        envelope = CacheEnvelopeState(
            persona_id=persona_id if isinstance(persona_id, str) else None,
            system_prompt=raw_envelope["system_prompt"],
            tools=raw_envelope["tools"],
            settings=raw_envelope["settings"],
            model_route=raw_envelope["model_route"],
        )
    return SessionCacheEpoch(
        generation=generation,
        reason=reason,
        envelope=envelope,
        epoch_id=epoch_id,
    )


def serialize_witness(witness: ProviderRequestWitness | None) -> dict[str, Any] | None:
    if witness is None:
        return None
    return {
        "version": witness.version,
        "provider_id": witness.provider_id,
        "transport": witness.transport,
        "transform_identity": witness.transform_identity,
        "transcript_field": witness.transcript_field,
        "transcript_item_digests": list(witness.transcript_item_digests),
        "transcript_item_roles": list(witness.transcript_item_roles),
        "transcript_item_domains": list(witness.transcript_item_domains),
        "envelope_digest": witness.envelope_digest,
        "request_digest": witness.request_digest,
        "request_bytes": witness.request_bytes,
        "contributor_mapping_precision": witness.contributor_mapping_precision,
    }


def deserialize_witness(value: object) -> ProviderRequestWitness | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("final-wire witness invalid")
    list_fields = (
        "transcript_item_digests",
        "transcript_item_roles",
        "transcript_item_domains",
    )
    if any(
        not isinstance(value.get(key), list)
        or any(not isinstance(item, str) for item in value[key])
        for key in list_fields
    ):
        raise ValueError("final-wire witness item fields invalid")
    return ProviderRequestWitness(
        provider_id=str(value.get("provider_id", "")),
        transport=str(value.get("transport", "")),
        transform_identity=str(value.get("transform_identity", "")),
        transcript_field=(
            value.get("transcript_field")
            if isinstance(value.get("transcript_field"), str)
            else None
        ),
        transcript_item_digests=tuple(value["transcript_item_digests"]),
        transcript_item_roles=tuple(value["transcript_item_roles"]),
        transcript_item_domains=tuple(value["transcript_item_domains"]),
        envelope_digest=(
            value.get("envelope_digest") if isinstance(value.get("envelope_digest"), str) else None
        ),
        request_digest=str(value.get("request_digest", "")),
        request_bytes=int(value.get("request_bytes", 0)),
        contributor_mapping_precision=str(value.get("contributor_mapping_precision", "generic")),
        version=int(value.get("version", 1)),
    )


@dataclass(frozen=True)
class RolloutCommitState:
    rollout_id: str
    segment_id: str
    commit_id: str
    messages: tuple[Message, ...]
    serialized_messages: tuple[dict[str, Any], ...]
    active_event_uuids: tuple[str, ...]
    history_generation: int
    provider_request_count: int
    model_context: SessionModelContext
    cache_epoch: SessionCacheEpoch
    boundary: str
    turn_terminal: bool
    final_wire_witness: ProviderRequestWitness | None
    cache_diagnostics: dict[str, Any] | None
    exact_eligible: bool
    exact_ineligibility_reason: str | None
    schema_version: int = 1
    usage_reset_through_event_uuid: str | None = None
    item_sources: tuple[tuple[str, ...], ...] | None = None


@dataclass(frozen=True)
class RolloutRestoreResult:
    disposition: str
    reason: str
    history: SessionModelHistory
    model_context: SessionModelContext
    cache_epoch: SessionCacheEpoch
    commit: RolloutCommitState | None = None
    exact_continuation_candidate: bool = False
    migration_required: bool = False
    runtime_blocked: bool = False


def _no_rollout_baseline(session: Session) -> RolloutRestoreResult:
    """Initialize only before the first rollout, preserving a verified legacy cut."""
    history = SessionModelHistory.from_business_session(session)
    if session.latest_compaction() is not None:
        from ..context.summarizing import fold_with_prior
        from ..context.turns import safe_compaction_boundaries

        prior = session.model_summary(history.items).prior_summary
        if prior is None:
            return _degraded_restore(session, None, "unverified_legacy_checkpoint")
        if not prior.materialized:
            cut = next(
                (
                    i
                    for i, item in enumerate(history.items, 1)
                    if item.uuid == prior.covered_through_uuid
                ),
                None,
            )
            try:
                if cut is None or cut not in safe_compaction_boundaries(history.items):
                    return _degraded_restore(session, None, "unverified_legacy_checkpoint")
                # The named item may exist today but have been applied *after*
                # the checkpoint. Its receipt position cannot prove coverage.
                with session._application_history() as applied:
                    end = applied.model_positions.get(prior.checkpoint_id)
                    covered = message_source_uuids(history.items[cut - 1], applied)
                    if (
                        end is None
                        or not covered
                        or any(applied.model_positions[uid] >= end for uid in covered)
                    ):
                        return _degraded_restore(session, None, "unverified_legacy_checkpoint")
            except HistoryRecoveryError:
                return _degraded_restore(session, None, "unverified_legacy_checkpoint")
            except ValueError:
                return _degraded_restore(session, None, "unverified_response")
            folded = fold_with_prior(history.items, prior)
            if session.model_summary(folded).status != "materialized":
                return _degraded_restore(session, None, "unverified_legacy_checkpoint")
            history = SessionModelHistory.from_persisted(
                folded,
                active_event_uuids=history.active_event_uuids,
                generation=0,
                provider_request_count=0,
                reason="legacy_migration",
            )
    migration = bool(history.items)
    reason = "legacy_migration" if migration else "session_start"
    history.last_reason = reason
    return RolloutRestoreResult(
        disposition="legacy_migration_pending" if migration else "fresh",
        reason=reason,
        history=history,
        model_context=SessionModelContext(),
        cache_epoch=SessionCacheEpoch(reason=reason),
        migration_required=migration,
    )


def _degraded_restore(
    session: Session,
    committed: RolloutCommitState | None,
    reason: str,
) -> RolloutRestoreResult:
    if committed is None:
        return RolloutRestoreResult(
            disposition=reason,
            reason=reason,
            history=SessionModelHistory(last_reason=reason),
            model_context=SessionModelContext(),
            cache_epoch=SessionCacheEpoch(reason=reason),
            runtime_blocked=True,
        )
    committed = replace(
        committed, serialized_messages=tuple(copy.deepcopy(committed.serialized_messages))
    )
    history = SessionModelHistory.from_persisted(
        committed.messages,
        active_event_uuids=committed.active_event_uuids,
        generation=committed.history_generation,
        provider_request_count=committed.provider_request_count,
        reason=reason,
    )
    epoch = copy.deepcopy(committed.cache_epoch)
    epoch.advance(reason)
    return RolloutRestoreResult(
        disposition=reason,
        reason=reason,
        history=history,
        model_context=committed.model_context,
        cache_epoch=epoch,
        commit=committed,
        runtime_blocked=True,
    )


def restore_rollout(
    session: Session,
    *,
    cancel_check: CancelCheck = None,
    events: Iterable[Event] | None = None,
    reconcile: bool = True,
    initial_commit: RolloutCommitState | None = None,
    checkpoint_parent: tuple[str, str, int] | None = None,
) -> RolloutRestoreResult:
    """Replay the journal or a window starting at a verified parent boundary.

    A checkpoint parent is only a previously verified identity, not a transcript.
    The reader must establish that identity independently of the segment marker.
    """
    if checkpoint_parent is not None and initial_commit is not None:
        raise ValueError("ambiguous replay start")
    with RolloutItems() as items:
        return _restore_rollout(
            session,
            items,
            cancel_check=cancel_check,
            events=events,
            reconcile=reconcile,
            initial_commit=initial_commit,
            checkpoint_parent=checkpoint_parent,
        )


def _transcript_hashes(
    messages: tuple[dict[str, Any], ...],
    previous: tuple[SourceHasher, ...] = (),
    start: int = 0,
    canonical: dict[int, bytes] | None = None,
    cancel_check: CancelCheck = None,
) -> tuple[SourceHasher, ...]:
    """Retain the v1 canonical digest at each boundary of the live window only."""

    def encoded(index: int) -> bytes:
        raw = canonical.get(index) if canonical else None
        return raw if raw is not None else _canonical(messages[index]).encode("utf-8")

    return _hash_window(len(messages), encoded, previous, start, cancel_check)


def _hash_window(
    size: int,
    encoded: Callable[[int], bytes],
    previous: tuple[SourceHasher, ...],
    start: int,
    cancel_check: CancelCheck,
) -> tuple[SourceHasher, ...]:
    if start == size == len(previous):
        return previous
    states = list(previous[:start])
    for index in range(start, size):
        check_cancel(cancel_check)
        digest: SourceHasher
        if states:
            digest = states[-1].copy()
            digest.update(b",")
        else:
            digest = sha256(b"agent-friend:model-transcript:v1\0[")
        digest.update(encoded(index))
        states.append(digest)
    return tuple(states)


def _transcript_digest(states: tuple[SourceHasher, ...]) -> str:
    digest = states[-1].copy() if states else sha256(b"agent-friend:model-transcript:v1\0[")
    digest.update(b"]")
    return digest.hexdigest()


def _restore_rollout(
    session: Session,
    item_events: RolloutItems,
    *,
    cancel_check: CancelCheck,
    events: Iterable[Event] | None,
    reconcile: bool,
    initial_commit: RolloutCommitState | None,
    checkpoint_parent: tuple[str, str, int] | None,
) -> RolloutRestoreResult:
    """Apply only complete, hash-valid rollout commits from the session stream."""

    committed = initial_commit

    proofs = CommitBindings(session_identity(session))
    if committed is not None:
        proofs.committed(committed)
    parent_id = committed.commit_id if committed else None
    if checkpoint_parent is not None:
        parent_id, parent_rollout, parent_version = checkpoint_parent
        if (
            not parent_id
            or not parent_rollout
            or type(parent_version) is not int
            or parent_version not in (1, 2, ROLLOUT_SCHEMA_VERSION)
        ):
            return _degraded_restore(session, None, "corrupt_committed_history")
        proofs.schema_version = parent_version
        proofs.seen_commits.add(parent_id)
    saw_rollout = False
    verified_manifest: dict[str, Any] | None = None
    seed = committed.serialized_messages if committed is not None else ()
    transcript = _transcript_hashes(seed)
    # Old windows can be much larger than the live one. Keep committed
    # metadata and a view of verified rows. Decode spilled bodies only when
    # returning the latest *accepted* commit, including on failure.
    window: tuple[ReplayItem, ...] = (
        tuple((raw, None, msg) for raw, msg in zip(seed, committed.messages, strict=True))
        if committed is not None
        else ()
    )

    def materialized() -> RolloutCommitState | None:
        if committed is None or committed is initial_commit:
            return committed
        serialized = []
        messages = []
        for item in window:
            check_cancel(cancel_check)
            raw, _, msg = item_events.resolve(item)
            serialized.append(raw)
            messages.append(msg)
        return replace(committed, messages=tuple(messages), serialized_messages=tuple(serialized))

    def encoded(index: int) -> bytes:
        item = candidate[index]
        if isinstance(item, SpilledItem):
            return item_events.read(item)
        return item[1] if item[1] is not None else _canonical(item[0]).encode("utf-8")

    item_sources = committed.item_sources if committed is not None else ()
    if item_sources is None:
        if committed and committed.schema_version >= 2:
            return _degraded_restore(session, materialized(), "missing_item_sources")
        item_sources = ((),) * len(seed)
    for event in session.events if events is None else events:
        check_cancel(cancel_check)
        if event.type in {"compaction", "tool_context_edit"}:
            owner = event.meta.get("rollout_commit_id")
            if isinstance(owner, str):
                proofs.contexts.setdefault(owner, []).append(event)
        if event.type not in ROLLOUT_EVENT_TYPES:
            continue
        saw_rollout = True
        if event.type == "rollout_value":
            continue
        version = event.payload.get("schema_version")
        if type(version) is not int or version not in (1, 2, ROLLOUT_SCHEMA_VERSION):
            return _degraded_restore(session, materialized(), "incompatible_rollout_schema")
        if version < proofs.schema_version:
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        if checkpoint_parent is not None and not proofs.valid_checkpoint_row(event):
            return _degraded_restore(session, None, "corrupt_committed_history")
        if event.type == "rollout_segment":
            if version >= 2 and not proofs.segment(
                event, committed, checkpoint_parent=checkpoint_parent
            ):
                return _degraded_restore(session, materialized(), "corrupt_committed_history")
            continue
        if version >= 2 and not proofs.in_segment(event.payload):
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        if version >= 2 and event.type == "rollout_request_prepared":
            prepared_manifest = event.payload.get("epoch_manifest")
            if (
                not isinstance(prepared_manifest, dict)
                or (
                    version >= 3
                    and (
                        not proofs.remember_prepared(event, len(transcript))
                        or any(ref not in item_events for ref in event.payload["item_event_uuids"])
                    )
                )
                or prepared_manifest.get("version") != version
                or prepared_manifest.get("transcript_schema_version") != version
                or event.payload.get("base_commit_id") != parent_id
            ):
                return _degraded_restore(session, materialized(), "corrupt_committed_history")
        if event.type == "model_transcript_item":
            if version >= 2 and event.uuid in item_events:
                return _degraded_restore(session, materialized(), "corrupt_committed_history")
            if version >= 2 and not proofs.remember_item(event):
                continue
            raw_message = event.payload.get("message")
            try:
                message = deserialize_message(raw_message)
            except (KeyError, TypeError, ValueError):
                continue
            canonical_message = _canonical(raw_message).encode("utf-8")
            if (
                event.payload.get("message_sha256")
                != sha256(b"agent-friend:model-message:v1\0" + canonical_message).hexdigest()
            ):
                continue
            item_events.put(
                event.uuid,
                canonical_message,
                cast(dict[str, Any], raw_message),
                message,
                scoped=version >= 2,
            )
            continue
        if event.type != "rollout_commit":
            continue
        payload = event.payload
        base_commit_id = payload.get("base_commit_id")
        if base_commit_id != parent_id:
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        changes = Changes.read(payload, len(transcript))
        if changes is None:
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        refs = payload["item_event_uuids"]
        if any(ref not in item_events for ref in refs):
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        raw_active = payload.get("active_event_uuids", [])
        if not isinstance(raw_active, list) or any(
            not isinstance(item, str) for item in raw_active
        ):
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        if version >= 2 and not proofs.valid_commit(event, changes, raw_active):
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        origins = tuple(proofs.items[ref][3] for ref in refs) if version >= 2 else ((),) * len(refs)
        item_sources = changes.apply(item_sources, origins)
        if (
            version >= 3
            and proofs.active is not None
            and not proofs.active.keep
            and any(uid not in proofs.active_sources for ids in item_sources for uid in ids)
        ):
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        candidate = changes.apply(window, tuple(item_events.select(ref) for ref in refs))
        transcript = _hash_window(
            len(candidate), encoded, transcript, changes.edits[0][0], cancel_check
        )
        if payload.get("transcript_sha256") != _transcript_digest(transcript):
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        if any(
            type(payload.get(key, 0)) is not int or payload.get(key, 0) < 0
            for key in ("history_generation", "provider_request_count")
        ):
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        try:
            manifest = payload.get("epoch_manifest")
            snapshot = _replay_manifest_snapshot(manifest)
            if committed is not None and snapshot is not None and snapshot == verified_manifest:
                epoch = replace(committed.cache_epoch)
            else:
                epoch = deserialize_epoch(snapshot if snapshot is not None else manifest)
                verified_manifest = snapshot
            context = deserialize_model_context(payload.get("model_context"))
            witness = deserialize_witness(payload.get("final_wire_witness"))
        except (TypeError, ValueError):
            return _degraded_restore(session, materialized(), "corrupt_committed_history")
        cache_diagnostics = payload.get("cache_diagnostics")
        committed = RolloutCommitState(
            schema_version=version,
            usage_reset_through_event_uuid=(
                payload.get("usage_reset_through_event_uuid") if version >= 2 else None
            ),
            rollout_id=str(payload.get("rollout_id", "")),
            segment_id=str(payload.get("segment_id", "")),
            commit_id=str(payload.get("commit_id", "")),
            messages=(),
            item_sources=item_sources,
            serialized_messages=(),
            active_event_uuids=(
                proofs.active.ids if proofs.active is not None else tuple(raw_active)
            ),
            history_generation=int(payload.get("history_generation", 0)),
            provider_request_count=int(payload.get("provider_request_count", 0)),
            model_context=context,
            cache_epoch=epoch,
            boundary=str(payload.get("boundary", "unknown")),
            turn_terminal=payload.get("turn_terminal") is True,
            final_wire_witness=witness,
            cache_diagnostics=(
                copy.deepcopy(cache_diagnostics) if isinstance(cache_diagnostics, dict) else None
            ),
            exact_eligible=payload.get("exact_eligible", True) is True,
            exact_ineligibility_reason=(
                payload.get("exact_ineligibility_reason")
                if isinstance(payload.get("exact_ineligibility_reason"), str)
                else None
            ),
        )

        window = candidate
        parent_id = committed.commit_id
        checkpoint_parent = None
        proofs.committed(committed)
        if version >= 2:
            item_events.committed()

    if checkpoint_parent is not None:
        return _degraded_restore(session, None, "corrupt_committed_history")
    if saw_rollout and committed is None:
        # Only a provable first intake may be replayed from an interrupted
        # first segment. A partial migration must never unfold old history.
        active = model_relevant_event_uuids(session)
        if (
            proofs.first_reason not in {"user_input_accepted", "provider_request"}
            or len(active) > 2
            or (
                len(active) == 2
                and (
                    (first := session.raw_event_by_id(active[-1])) is None
                    or first.type not in {"user_message", "user_input_received", "system_trigger"}
                )
            )
        ):
            return _degraded_restore(session, None, "corrupt_committed_history")
    return finish_rollout_restore(
        session, materialized(), cancel_check=cancel_check, reconcile=reconcile
    )


def is_exact_rollout_candidate(session: Session, committed: RolloutCommitState) -> bool:
    """Check source/commit eligibility without allocating recovered runtime state."""
    return (
        committed.turn_terminal
        and committed.exact_eligible
        and not session.load_diagnostics.unhandled_tail_corruption
        and committed.active_event_uuids == model_relevant_event_uuids(session)
    )


def finish_rollout_restore(
    session: Session,
    committed: RolloutCommitState | None,
    *,
    cancel_check: CancelCheck = None,
    reconcile: bool = True,
) -> RolloutRestoreResult:
    """Compare verified model state with the current business/reconciliation state."""
    check_cancel(cancel_check)
    if committed is None:
        return _no_rollout_baseline(session)

    committed = replace(
        committed, serialized_messages=tuple(copy.deepcopy(committed.serialized_messages))
    )
    history = SessionModelHistory.from_persisted(
        committed.messages,
        active_event_uuids=committed.active_event_uuids,
        generation=committed.history_generation,
        provider_request_count=committed.provider_request_count,
        reason="rollout_restored",
    )
    repaired = (
        reconcile and committed.schema_version == 1 and history.repair_legacy_reminder(session)
    )
    if not repaired and is_exact_rollout_candidate(session, committed):
        return RolloutRestoreResult(
            disposition="exact",
            reason=committed.cache_epoch.reason,
            history=history,
            model_context=committed.model_context,
            cache_epoch=committed.cache_epoch,
            commit=committed,
            exact_continuation_candidate=True,
        )

    current = model_relevant_event_uuids(session)
    business_history_matches = committed.active_event_uuids == current
    if reconcile and not business_history_matches:
        try:
            history.reconcile(session)
        except HistoryRecoveryError as exc:
            # An orphaned call must first go through the execution owner's
            # reconciliation, after a possible torn tail has been fenced. Leave
            # its suffix outside the model history until that result is known.
            if not (
                session.load_diagnostics.unhandled_tail_corruption
                and exc.reason == "unverified_response"
                and session.has_unresolved_tool_transactions()
            ):
                return _degraded_restore(session, committed, exc.reason)
    tail_is_clean = not session.load_diagnostics.unhandled_tail_corruption
    if (
        committed.exact_ineligibility_reason == "legacy_migration"
        and business_history_matches
        and tail_is_clean
        and not repaired
    ):
        return RolloutRestoreResult(
            disposition="legacy_migrated",
            reason="legacy_migration",
            history=history,
            model_context=committed.model_context,
            cache_epoch=committed.cache_epoch,
            commit=committed,
        )

    if session.load_diagnostics.unhandled_tail_corruption:
        disposition = reason = "truncated_tail"
    elif repaired:
        disposition = "interrupted"
        reason = "verified_delivery_gap"
    elif not committed.turn_terminal:
        disposition = "interrupted"
        reason = "interrupted_turn"
    elif not business_history_matches:
        disposition = "interrupted"
        reason = "business_history_changed"
    elif not committed.exact_eligible:
        disposition = "interrupted"
        reason = committed.exact_ineligibility_reason or "credential_redacted"
    else:
        disposition = "interrupted"
        reason = "business_history_changed"
    epoch = copy.deepcopy(committed.cache_epoch)
    epoch.advance(reason)
    return RolloutRestoreResult(
        disposition=disposition,
        reason=reason,
        history=history,
        model_context=committed.model_context,
        cache_epoch=epoch,
        commit=committed,
    )


@dataclass(frozen=True)
class _PendingSnapshot:
    serialized: tuple[dict[str, Any], ...]
    messages: tuple[Message, ...]
    changes: Changes
    origins: tuple[tuple[str, ...], ...]
    item_event_uuids: list[str]
    segment_id: str
    redacted_fields: int
    candidate_hash: str
    transcript: tuple[SourceHasher, ...]
    item_bindings_sha256: str
    compaction_id: str | None
    independent_window: bool
    prepared_id: str | None = None
    prepared_sha256: str | None = None


def _same_json(left: object, right: object) -> bool:
    """Equality of nested scalars must not make a changed 1/True a prefix hit."""
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same_json(v, right[k]) for k, v in left.items())
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _same_json(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, float):
        return repr(left) == repr(right)
    return left == right


def _same_message(current: Message, saved: Message, redacted: int) -> bool:
    if (
        current.uuid != saved.uuid
        or current.role != saved.role
        or current.content != saved.content
        or current.timestamp != saved.timestamp
        or current.timestamp.isoformat() != saved.timestamp.isoformat()
        or current.attachments != saved.attachments
        or current.references != saved.references
        or current.images != saved.images
    ):
        return False
    if _same_json(current.meta, saved.meta):
        return True
    # JSON round trips turn tuples into lists and the writer filters secrets.
    # Never upgrade exact eligibility when filtering newly added credentials.
    normalized, count = _sanitize_value(current.meta)
    return (not count or bool(redacted)) and _same_json(normalized, saved.meta)


def _origins(
    session: Session, messages: Sequence[Message], compaction_id: str | None
) -> tuple[tuple[str, ...], ...]:
    with session._application_history() as applied:
        # The new compaction is published together with its commit.
        return tuple(
            (compaction_id,)
            if compaction_id
            and item.meta.get("synthetic") == "context_summary"
            and item.meta.get("compaction_id") == compaction_id
            else message_source_uuids(item, applied)
            for item in messages
        )


@dataclass
class SessionRolloutRecorder:
    """Append-only recorder sharing the product session JSONL and writer lease."""

    store: SessionStore
    session: Session
    restored: RolloutCommitState | None = None
    recovery_reason: str = "session_start"
    starts_after_corruption: bool = False
    rollout_id: str = field(init=False)
    segment_id: str = field(init=False)
    commit_id: str | None = field(init=False)
    latest_commit: RolloutCommitState | None = field(default=None, init=False, repr=False)
    latest_commit_capture_ms: float = field(default=0.0, init=False, repr=False)
    usage_reset_through_event_uuid: str | None = field(default=None, init=False)
    _committed_serialized: tuple[dict[str, Any], ...] = field(init=False, repr=False)
    _committed_messages: tuple[Message, ...] = field(init=False, repr=False)
    _transcript: tuple[SourceHasher, ...] = field(init=False, repr=False)
    _committed_sources: tuple[tuple[str, ...], ...] = field(init=False, repr=False)
    _redacted: int = field(default=0, init=False, repr=False)
    _pending: _PendingSnapshot | None = field(default=None, init=False, repr=False)
    _pending_witness: ProviderRequestWitness | None = field(default=None, init=False, repr=False)
    _pending_cache_diagnostics: dict[str, Any] | None = field(default=None, init=False, repr=False)
    _encoder: RolloutEncoder = field(default_factory=RolloutEncoder, init=False, repr=False)

    def __post_init__(self) -> None:
        self.latest_commit = self.restored
        self.rollout_id = self.restored.rollout_id if self.restored is not None else str(uuid4())
        # A verified older commit can be the parent, never the segment for new records.
        self.segment_id = ""
        self.commit_id = self.restored.commit_id if self.restored is not None else None
        self._committed_serialized = (
            copy.deepcopy(self.restored.serialized_messages) if self.restored is not None else ()
        )
        self._committed_messages = tuple(
            deserialize_message(raw) for raw in self._committed_serialized
        )
        self._transcript = _transcript_hashes(self._committed_serialized)
        self._committed_sources = ((),) * len(self._committed_messages)
        if self.restored is not None:
            if self.restored.schema_version == ROLLOUT_SCHEMA_VERSION:
                self.segment_id = self.restored.segment_id
            if self.restored.item_sources is not None:
                self._committed_sources = self.restored.item_sources
            elif self.restored.schema_version >= 2:
                raise ValueError("missing verified item sources")
            self._redacted = int(self.restored.exact_ineligibility_reason == "credential_redacted")
            self._encoder.seed(
                self.restored.commit_id, self.restored.active_event_uuids, restored=self.restored
            )
            self.usage_reset_through_event_uuid = self.restored.usage_reset_through_event_uuid
        # The seed is no longer needed once its current state has been adopted.
        self.restored = None
        if self.starts_after_corruption:
            segment = self._segment_event(self.recovery_reason, starts_after_corruption=True)
            self._append([segment])
            self.segment_id = segment.uuid

    def _append(
        self,
        events: list[Event],
        *,
        cancel_check: CancelCheck = None,
        identities: IdentityPrefix | None = None,
        reset_dictionary: bool = False,
    ) -> None:
        # Reset *before* preparing the first request in the new segment. Even
        # a logical rewrite could otherwise refer to values from the old one.
        encoder = RolloutEncoder() if reset_dictionary else self._encoder.fork()
        encoded = [
            record for event in events for record in encoder.encode(event, identities=identities)
        ]
        check_cancel(cancel_check)
        with serialized_session(self.session.session_id):
            advanced = None
            try:
                # A recovery fence extends the verified journal but contributes
                # no business facts. Preserve this projection for the tool
                # reconciler only with proof of that exact durable extension.
                before = self.session.loaded_source_version
                append = getattr(self.store, "append_prepared_event", None)
                if (
                    before is not None
                    and self.session.journal_reader is not None
                    and len(encoded) == 1
                    and encoded[0].type == "rollout_segment"
                    and encoded[0].payload.get("starts_after_corruption") is True
                    and callable(append)
                ):
                    advanced = append(self.session.session_id, encoded[0], before)
                else:
                    append_session_events(self.store, self.session.session_id, encoded)
            except SessionWriterConflictError:
                raise
            except (SessionPersistError, OSError):
                if not self._confirm_append(events):
                    raise
            self._encoder = encoder
            for event in events:
                if self.session.journal_reader is None or event.type not in ROLLOUT_EVENT_TYPES:
                    self.session.append(event)
            self.session.loaded_source_version = advanced[0] if advanced is not None else None

    def _confirm_append(self, events: list[Event]) -> bool:
        """A notification can fail after durable append. Never retry a batch blindly."""
        from .input_receipts import confirm_journal_version
        from .reading.maintenance import maintenance_session

        sid = self.session.session_id
        # Edits have their own publication protocol shared with memory. Its
        # owner must decide whether to abort, finish or wait for recovery.
        if events[0].type == "turn_rewrite" or events[-1].type not in {
            "rollout_commit",
            "rollout_request_prepared",
        }:
            return False
        try:
            uncertain = getattr(self.store, "has_unconfirmed_write", None)
            if not callable(uncertain) or uncertain(sid):
                return False  # A poisoned lease requires a new owner and full recovery.
            loaded = maintenance_session(
                self.store, sid, purpose="rollout_write_confirmation", raw=True
            )
            version = loaded.loaded_source_version
            if (
                version is None
                or loaded.created_at != self.session.created_at
                or loaded.load_diagnostics.unhandled_tail_corruption
            ):
                return False
            # Compare the whole logical tail, including source and context rows.
            rows = (e for e in reversed(loaded.events) if e.type != "rollout_value")
            for expected in reversed(events):
                actual = next(rows, None)
                if actual is None or _canonical(actual.to_json_object()) != _canonical(
                    expected.to_json_object()
                ):
                    return False
            restored = restore_rollout(loaded, reconcile=False)
            target = events[-1].uuid if events[-1].type == "rollout_commit" else self.commit_id
            if (
                restored.runtime_blocked
                or (restored.commit.commit_id if restored.commit else None) != target
            ):
                return False
            confirm_journal_version(self.store, sid, version)
            return True
        except (OSError, ValueError, SessionError):
            # Preserve the original append exception if confirmation also failed.
            return False

    def _segment_event(
        self,
        reason: str,
        *,
        starts_after_corruption: bool = False,
        independent_window: bool = False,
    ) -> Event:
        segment_id = str(uuid4())
        return Event(
            type="rollout_segment",
            uuid=segment_id,
            ts=_utc_now(),
            meta={"independent_window": True} if independent_window else {},
            payload={
                "schema_version": ROLLOUT_SCHEMA_VERSION,
                "rollout_id": self.rollout_id,
                "segment_id": segment_id,
                "parent_commit_id": self.commit_id,
                "session_identity": session_identity(self.session),
                "reason": reason,
                "starts_after_corruption": starts_after_corruption,
            },
        )

    def _at_checkpoint_limit(self) -> bool:
        growth = getattr(self.store, "checkpoint_growth", None)
        if not callable(growth):
            return False
        try:
            measured: tuple[int, int] | None = growth(self.session.session_id)
            if measured is None:
                return False
            size, rows = measured
            return size >= CHECKPOINT_BYTES or rows >= CHECKPOINT_ROWS
        except Exception:
            logging.getLogger(__name__).warning("checkpoint budget unavailable", exc_info=True)
            return False

    def _prepare_snapshot(
        self,
        messages: Sequence[Message],
        *,
        reason: str,
        origins: tuple[tuple[str, ...], ...],
        compaction_id: str | None = None,
        force_checkpoint: bool = False,
    ) -> tuple[_PendingSnapshot, list[Event]]:
        # HistoryRelation describes a model/context transition. Only a comparison
        # with the durable parent can say which rows actually need writing.
        changes = changes_between(
            self._committed_messages,
            messages,
            lambda i, j: (
                self._committed_sources[i] == origins[j]
                and _same_message(messages[j], self._committed_messages[i], self._redacted)
            ),
        )
        # Only the logical change can retire old redactions. Re-encoding the
        # same sanitized transcript must never upgrade its eligibility.
        redacted = 0 if changes.relation == "rewrite" else self._redacted
        if changes.relation != "rewrite" and (
            force_checkpoint or compaction_id is not None or self._at_checkpoint_limit()
        ):
            changes = Changes("rewrite", ((0, len(self._committed_messages), len(messages)),))
        serialized: list[dict[str, Any]] = []
        segment_id = self.segment_id
        records: list[Event] = []
        independent = False
        if not segment_id or changes.relation == "rewrite":
            independent = self.commit_id is None or changes.relation == "rewrite"
            segment = self._segment_event(reason, independent_window=independent)
            segment_id = segment.uuid
            records.append(segment)
        item_ids: list[str] = []
        bindings: list[str] = []
        encoded: dict[int, bytes] = {}
        for ordinal in changes.ordinals():
            message = messages[ordinal]
            source_ids = origins[ordinal]
            raw, count = serialize_message(message)
            serialized.append(raw)
            redacted += count
            canonical = _canonical(raw).encode("utf-8")
            encoded[ordinal] = canonical
            event = Event(
                type="model_transcript_item",
                uuid=str(uuid4()),
                ts=_utc_now(),
                payload={
                    "schema_version": ROLLOUT_SCHEMA_VERSION,
                    "rollout_id": self.rollout_id,
                    "segment_id": segment_id,
                    "ordinal": ordinal,
                    "message": copy.deepcopy(raw),
                    "message_sha256": sha256(
                        b"agent-friend:model-message:v1\0" + canonical
                    ).hexdigest(),
                    "source_event_uuids": list(source_ids),
                    "source_kind": "business"
                    if source_ids
                    else ("model" if message.role == "assistant" else "host"),
                },
            )
            records.append(event)
            item_ids.append(event.uuid)
            bindings.append(item_binding(event))
        durable = changes.apply(self._committed_serialized, tuple(serialized))
        transcript = _transcript_hashes(durable, self._transcript, changes.edits[0][0], encoded)
        pending = _PendingSnapshot(
            serialized=durable,
            messages=changes.apply(
                self._committed_messages, tuple(deserialize_message(raw) for raw in serialized)
            ),
            changes=changes,
            origins=origins,
            item_event_uuids=item_ids,
            segment_id=segment_id,
            redacted_fields=redacted,
            candidate_hash=_transcript_digest(transcript),
            transcript=transcript,
            item_bindings_sha256=fingerprint(bindings),
            compaction_id=compaction_id,
            independent_window=independent,
        )
        return pending, records

    def stage_request(
        self,
        *,
        history: tuple[Message, ...],
        model_context: ModelContextSnapshot,
        cache_epoch: PreparedCacheEpoch,
        history_generation: int,
        run_id: str | None,
        relation: HistoryRelation = "baseline",
        compaction_id: str | None = None,
    ) -> None:
        with serialized_session(self.session.session_id):
            pending, item_events = self._prepare_snapshot(
                history,
                reason="provider_request",
                origins=_origins(self.session, history, compaction_id),
                compaction_id=compaction_id,
            )
            compaction = self.session.latest_compaction()
            prepared = Event(
                type="rollout_request_prepared",
                uuid=str(uuid4()),
                ts=_utc_now(),
                payload={
                    "schema_version": ROLLOUT_SCHEMA_VERSION,
                    "rollout_id": self.rollout_id,
                    "segment_id": pending.segment_id,
                    "base_commit_id": self.commit_id,
                    "session_identity": session_identity(self.session),
                    **pending.changes.fields(),
                    "item_event_uuids": list(pending.item_event_uuids),
                    "item_count": len(pending.serialized),
                    "transcript_sha256": pending.candidate_hash,
                    "item_bindings_sha256": pending.item_bindings_sha256,
                    "model_context": serialize_model_context(model_context),
                    "epoch_manifest": serialize_prepared_epoch(
                        cache_epoch,
                        history_generation=history_generation,
                        compaction_id=compaction_id
                        or (compaction.uuid if compaction is not None else None),
                    ),
                    "run_id": run_id,
                    "redacted_fields": pending.redacted_fields,
                },
            )
            prepared.payload["prepared_sha256"] = fingerprint([prepared.uuid, prepared.payload])
            self._append([*item_events, prepared], reset_dictionary=pending.independent_window)
            self._pending = replace(
                pending,
                prepared_id=prepared.uuid,
                prepared_sha256=prepared.payload["prepared_sha256"],
            )
            self._pending_witness = None
            self._pending_cache_diagnostics = None

    def discard_request(self) -> None:
        """Discard an unaccepted attempt without invalidating an accepted witness."""
        with serialized_session(self.session.session_id):
            if self._pending is not None:
                self._pending = None
                self._pending_witness = None
                self._pending_cache_diagnostics = None

    def note_final_wire(
        self,
        witness: ProviderRequestWitness | None,
        cache_diagnostics: dict[str, Any] | None,
    ) -> None:
        with serialized_session(self.session.session_id):
            self._pending_witness = witness
            sanitized, _ = _sanitize_value(cache_diagnostics or {})
            self._pending_cache_diagnostics = cast(dict[str, Any], sanitized)

    def commit(
        self,
        *,
        history: SessionModelHistory,
        model_context: SessionModelContext,
        cache_epoch: SessionCacheEpoch,
        boundary: RolloutBoundary,
        turn_terminal: bool,
        exact_ineligibility_reason: str | None = None,
        context_events: list[Event] | None = None,
        business_events: list[Event] | None = None,
        candidate_session: Session | None = None,
        cancel_check: CancelCheck = None,
        recovery_source_commit_id: str | None = None,
        usage_reset_through_event_uuid: str | None = None,
        force_checkpoint: bool = False,
        _recovery_parent: RolloutCommitState | None = None,
    ) -> None:
        with serialized_session(self.session.session_id):
            if recovery_source_commit_id is not None and boundary != "manual_checkpoint":
                raise ValueError("recovery source requires a manual checkpoint")
            new_commit_id = str(uuid4())
            context_events = [
                replace(
                    event,
                    meta={
                        **event.meta,
                        "rollout_commit_id": new_commit_id,
                        "rollout_parent_commit_id": self.commit_id,
                    },
                )
                for event in context_events or ()
            ]
            active = history.active_event_uuids + tuple(event.uuid for event in context_events)
            session = candidate_session or self.session
            item_events: list[Event] = []
            compaction_id = next(
                (event.uuid for event in context_events if event.type == "compaction"), None
            )
            origins = (
                self._committed_sources
                if _recovery_parent is not None
                else _origins(session, history.items, compaction_id)
            )
            pending = None if business_events and candidate_session is None else self._pending
            if pending is not None and (
                (force_checkpoint and not pending.independent_window)
                or pending.compaction_id != compaction_id
                or len(history.items) != len(pending.messages)
                or pending.origins != origins
                or any(
                    not _same_message(new, old, pending.redacted_fields)
                    for new, old in zip(history.items, pending.messages, strict=True)
                )
            ):
                pending = None
            if pending is None:
                pending, item_events = self._prepare_snapshot(
                    history.items,
                    reason="history_rewrite" if history.last_relation == "rewrite" else boundary,
                    origins=origins,
                    compaction_id=compaction_id,
                    force_checkpoint=force_checkpoint,
                )
            identities = (
                IdentityPrefix(active)
                if pending.independent_window
                else self._encoder.next_identities(self.commit_id, active)
            )
            compaction = next(
                (event for event in reversed(context_events) if event.type == "compaction"),
                session.latest_compaction(),
            )
            epoch_manifest = serialize_epoch(
                cache_epoch,
                history_generation=history.generation,
                compaction_id=compaction.uuid if compaction is not None else None,
            )
            redacted_fields = pending.redacted_fields + int(
                epoch_manifest.get("redacted_fields", 0)
            )
            effective_ineligibility_reason = exact_ineligibility_reason
            if redacted_fields and effective_ineligibility_reason is None:
                effective_ineligibility_reason = "credential_redacted"
            commit = Event(
                type="rollout_commit",
                uuid=new_commit_id,
                ts=_utc_now(),
                meta={"independent_window": True} if pending.independent_window else {},
                payload={
                    "schema_version": ROLLOUT_SCHEMA_VERSION,
                    "rollout_id": self.rollout_id,
                    "segment_id": pending.segment_id,
                    "commit_id": new_commit_id,
                    "base_commit_id": self.commit_id,
                    "session_identity": session_identity(self.session),
                    "recovery_source_commit_id": recovery_source_commit_id,
                    "usage_reset_through_event_uuid": (
                        usage_reset_through_event_uuid or self.usage_reset_through_event_uuid
                    ),
                    "prepared_id": pending.prepared_id,
                    "prepared_sha256": pending.prepared_sha256,
                    **pending.changes.fields(),
                    "item_event_uuids": list(pending.item_event_uuids),
                    "item_count": len(pending.serialized),
                    "transcript_sha256": pending.candidate_hash,
                    # Only full (non-resident) sessions retain an unencoded
                    # logical event. The resident path writes just the delta.
                    "active_event_uuids": (
                        list(active) if self.session.journal_reader is None else active
                    ),
                    "active_event_sha256": identities.digest,
                    "context_event_uuids": [event.uuid for event in context_events],
                    "context_events_sha256": context_digest(context_events),
                    "item_bindings_sha256": pending.item_bindings_sha256,
                    "history_generation": history.generation,
                    "provider_request_count": history.provider_request_count,
                    "boundary": boundary,
                    "turn_terminal": turn_terminal,
                    "model_context": serialize_model_context(model_context),
                    "epoch_manifest": epoch_manifest,
                    "final_wire_witness": serialize_witness(
                        _recovery_parent.final_wire_witness
                        if _recovery_parent is not None
                        else self._pending_witness
                    ),
                    "cache_diagnostics": copy.deepcopy(
                        _recovery_parent.cache_diagnostics
                        if _recovery_parent is not None
                        else self._pending_cache_diagnostics
                    ),
                    "exact_eligible": effective_ineligibility_reason is None,
                    "exact_ineligibility_reason": effective_ineligibility_reason,
                    "redacted_fields": redacted_fields,
                },
            )
            commit.payload["commit_sha256"] = commit_binding(commit.payload)
            self._append(
                [*(business_events or ()), *item_events, *context_events, commit],
                cancel_check=cancel_check,
                identities=identities,
                reset_dictionary=pending.independent_window and pending.prepared_id is None,
            )
            if pending.independent_window:
                # Only a confirmed logical commit can advance the seek hint.
                # Noticing a segment or even a commit in raw bytes is insufficient.
                try:
                    confirm = getattr(self.store, "confirm_checkpoint", None)
                    if callable(confirm):
                        confirm(self.session.session_id, new_commit_id)
                except Exception:
                    logging.getLogger(__name__).warning(
                        "checkpoint publication failed", exc_info=True
                    )
            self.segment_id = pending.segment_id
            self.commit_id = new_commit_id
            self.usage_reset_through_event_uuid = commit.payload["usage_reset_through_event_uuid"]
            self._committed_serialized = pending.serialized
            self._committed_messages = pending.messages
            self._transcript = pending.transcript
            self._committed_sources = pending.origins
            self._redacted = pending.redacted_fields
            # Derive recovery evidence from persisted fields, never from
            # later-mutated runtime state or unredacted messages.
            self.latest_commit = None
            self.latest_commit_capture_ms = 0.0
            if turn_terminal or _recovery_parent is not None:
                capture_started = perf_counter()
                try:
                    self.latest_commit = self._commit_state(commit.payload)
                except Exception:
                    # Capturing a disposable optimization cannot undo a durable
                    # commit or change its successful completion semantics.
                    logging.getLogger(__name__).warning(
                        "rollout commit state capture failed", exc_info=True
                    )
                finally:
                    self.latest_commit_capture_ms = (perf_counter() - capture_started) * 1000
                    logging.getLogger(__name__).debug(
                        "rollout_commit_capture duration_ms=%.3f",
                        self.latest_commit_capture_ms,
                    )
            self._pending = None
            if turn_terminal:
                self._pending_witness = None
                self._pending_cache_diagnostics = None

    def _commit_state(self, payload: dict[str, Any]) -> RolloutCommitState:
        return RolloutCommitState(
            schema_version=payload["schema_version"],
            usage_reset_through_event_uuid=payload["usage_reset_through_event_uuid"],
            rollout_id=payload["rollout_id"],
            segment_id=payload["segment_id"],
            commit_id=payload["commit_id"],
            messages=self._committed_messages,
            serialized_messages=self._committed_serialized,
            item_sources=self._committed_sources,
            active_event_uuids=tuple(payload["active_event_uuids"]),
            history_generation=payload["history_generation"],
            provider_request_count=payload["provider_request_count"],
            model_context=deserialize_model_context(payload["model_context"]),
            cache_epoch=deserialize_epoch(payload["epoch_manifest"]),
            boundary=payload["boundary"],
            turn_terminal=payload["turn_terminal"],
            final_wire_witness=deserialize_witness(payload["final_wire_witness"]),
            cache_diagnostics=copy.deepcopy(payload["cache_diagnostics"]),
            exact_eligible=payload["exact_eligible"],
            exact_ineligibility_reason=payload["exact_ineligibility_reason"],
        )

    def commit_recovery_checkpoint(self, parent: RolloutCommitState) -> RolloutCommitState:
        """Rebase a verified commit without adopting pending inputs or completing the turn."""
        with serialized_session(self.session.session_id):
            if (
                self.latest_commit is not parent
                or self.commit_id != parent.commit_id
                or self._pending is not None
                or self.starts_after_corruption
            ):
                raise ValueError("checkpoint requires the verified direct parent")
            if (
                not parent.rollout_id
                or not parent.commit_id
                or (parent.exact_eligible and parent.exact_ineligibility_reason is not None)
                or (not parent.exact_eligible and not parent.exact_ineligibility_reason)
            ):
                raise SessionCorruptError("旧会话提交身份或续聊资格不完整，已保留原始记录")
            history = SessionModelHistory(
                items=list(self._committed_messages),
                active_event_uuids=parent.active_event_uuids,
                generation=parent.history_generation,
                provider_request_count=parent.provider_request_count,
            )
            self.commit(
                history=history,
                model_context=parent.model_context,
                cache_epoch=parent.cache_epoch,
                boundary="manual_checkpoint",
                turn_terminal=parent.turn_terminal,
                exact_ineligibility_reason=parent.exact_ineligibility_reason,
                recovery_source_commit_id=parent.commit_id,
                force_checkpoint=True,
                _recovery_parent=parent,
            )
            if self.latest_commit is None:
                raise SessionPersistError("recovery checkpoint capture failed")
            return self.latest_commit

    def commit_legacy_migration(
        self,
        *,
        history: SessionModelHistory,
        model_context: SessionModelContext,
        cache_epoch: SessionCacheEpoch,
    ) -> None:
        """Persist the one-time degraded baseline before an old session becomes writable."""

        self.commit(
            history=history,
            model_context=model_context,
            cache_epoch=cache_epoch,
            boundary="legacy_migration",
            turn_terminal=True,
            exact_ineligibility_reason="legacy_migration",
        )


def _utc_now() -> datetime:
    return datetime.now(UTC)


__all__ = [
    "ROLLOUT_SCHEMA_VERSION",
    "RolloutCommitState",
    "RolloutRestoreResult",
    "SessionRolloutRecorder",
    "deserialize_witness",
    "restore_rollout",
    "serialize_message",
    "serialize_witness",
    "valid_context_binding",
]
