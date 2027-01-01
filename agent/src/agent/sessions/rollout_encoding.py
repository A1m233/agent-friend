"""Storage encoding shared by logical rollout v1, v2 and v3."""

from __future__ import annotations

import copy
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .errors import SessionCorruptError
from .events import Event

if TYPE_CHECKING:
    from .execution_cache.digests import SourceHasher
    from .rollout import RolloutCommitState


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")


def fingerprint(value: object) -> str:
    return sha256(_canonical_bytes(value)).hexdigest()


class IdentityPrefix:
    """A verified logical ID sequence and its JSON hash before the closing bracket."""

    def __init__(self, ids: Sequence[str] = (), *, previous: IdentityPrefix | None = None) -> None:
        self.ids = tuple(ids)
        self.keep = 0
        if previous and self.ids[: len(previous.ids)] == previous.ids:
            self.keep = len(previous.ids)
            self._prefix: SourceHasher = previous._prefix.copy()
        else:
            self._prefix = sha256(b"[")
        suffix = self.ids[self.keep :]
        if suffix:
            if self.keep:
                self._prefix.update(b",")
            self._prefix.update(_canonical_bytes(suffix)[1:-1])
        complete = self._prefix.copy()
        complete.update(b"]")
        self.digest = complete.hexdigest()


_WITNESS_ITEMS = ("transcript_item_digests", "transcript_item_roles", "transcript_item_domains")


@dataclass(frozen=True)
class _Witness:
    """One verified dictionary, never a replacement for a commit's own request evidence."""

    rollout_id: str
    segment_id: str
    commit_id: str
    columns: tuple[IdentityPrefix, ...]

    @classmethod
    def from_commit(cls, commit: RolloutCommitState) -> _Witness | None:
        if commit.schema_version != 3 or commit.final_wire_witness is None:
            return None
        witness = commit.final_wire_witness
        if len({len(getattr(witness, key)) for key in _WITNESS_ITEMS}) != 1:
            raise SessionCorruptError("inconsistent restored rollout witness columns")
        return cls(
            commit.rollout_id,
            commit.segment_id,
            commit.commit_id,
            tuple(IdentityPrefix(getattr(witness, key)) for key in _WITNESS_ITEMS),
        )

    def bounds(self, base: _Witness | None) -> tuple[int, int]:
        if base is None:
            return 0, 0
        if all(column.keep == base.size for column in self.columns):
            return base.size, 0
        # Local edits may change just one role or domain. Reuse complete rows only.
        limit = min(base.size, self.size)
        pairs = tuple(zip(self.columns, base.columns, strict=True))
        left = right = 0
        while left < limit and all(a.ids[left] == b.ids[left] for a, b in pairs):
            left += 1
        while right < limit - left and all(
            a.ids[-1 - right] == b.ids[-1 - right] for a, b in pairs
        ):
            right += 1
        return left, right

    @property
    def size(self) -> int:
        return len(self.columns[0].ids)

    def digest(
        self,
        payload: dict[str, Any],
        value: dict[str, Any],
        base: _Witness | None,
        left: int,
        right: int,
    ) -> str:
        # Bind the actual dictionary owner as well as the immediate parent.
        metadata = value.copy()
        for key, column in zip(_WITNESS_ITEMS, self.columns, strict=True):
            metadata[key] = column.digest
        return fingerprint(
            (
                payload.get("session_identity"),
                self.rollout_id,
                self.segment_id,
                self.commit_id,
                payload.get("base_commit_id"),
                base.commit_id if base and (left or right) else None,
                left,
                right,
                metadata,
            )
        )


def _witness_delta(
    payload: dict[str, Any],
    previous: _Witness | None,
    parent: str | None,
    *,
    encode: bool,
) -> _Witness | None:
    """Replace a v3 witness with its physical delta or verify and expand that delta.

    A nonterminal input commit often has no witness. Keep the dictionary through that
    commit only on the same chain, without exposing the preceding request as accepted.
    A terminal with no witness must also be a valid standalone cache replay boundary.
    """
    if payload.get("schema_version") != 3:
        return None
    if previous and (
        not parent
        or payload.get("base_commit_id") != parent
        or payload.get("rollout_id") != previous.rollout_id
        or payload.get("segment_id") != previous.segment_id
    ):
        previous = None
    delta = None
    if "final_wire_witness_delta" not in payload:
        value = payload.get("final_wire_witness")
        if value is None:
            return previous if payload.get("turn_terminal") is False else None
        if not encode and "encoding_version" in payload:
            raise SessionCorruptError("missing rollout witness delta")
    else:
        delta = payload.pop("final_wire_witness_delta")
        if (
            encode
            or "final_wire_witness" in payload
            or not isinstance(delta, dict)
            or set(delta) != {"prefix", "suffix", "value", "sha256"}
        ):
            raise SessionCorruptError("invalid rollout witness delta")
        value = delta["value"]
    if (
        any(
            not isinstance(payload.get(key), str)
            for key in ("rollout_id", "segment_id", "commit_id")
        )
        or not isinstance(value, dict)
        or any(
            not isinstance(value.get(key), list)
            or any(not isinstance(item, str) for item in value[key])
            for key in _WITNESS_ITEMS
        )
        or len({len(value[key]) for key in _WITNESS_ITEMS}) != 1
    ):
        raise SessionCorruptError("invalid rollout witness columns")
    value = value.copy()
    left = right = 0
    if delta is not None:
        left, right = delta["prefix"], delta["suffix"]
        if (
            type(left) is not int
            or type(right) is not int
            or min(left, right) < 0
            or left + right > (previous.size if previous else 0)
        ):
            raise SessionCorruptError("invalid rollout witness bounds or base")
        if previous and (left or right):
            for key, column in zip(_WITNESS_ITEMS, previous.columns, strict=True):
                value[key] = [
                    *column.ids[:left],
                    *value[key],
                    *column.ids[previous.size - right :],
                ]
    witness = _Witness(
        payload["rollout_id"],
        payload["segment_id"],
        payload["commit_id"],
        tuple(
            IdentityPrefix(value[key], previous=previous.columns[i] if previous else None)
            for i, key in enumerate(_WITNESS_ITEMS)
        ),
    )
    if not encode:
        if delta is None:
            return witness  # Logical, unencoded event.
        if witness.digest(payload, value, previous, left, right) != delta["sha256"]:
            raise SessionCorruptError("rollout witness digest mismatch")
        payload["final_wire_witness"] = value
        return witness

    left, right = witness.bounds(previous)
    digest = witness.digest(payload, value, previous, left, right)
    for key in _WITNESS_ITEMS:
        value[key] = value[key][left : witness.size - right]
    del payload["final_wire_witness"]
    payload["final_wire_witness_delta"] = {
        "prefix": left,
        "suffix": right,
        "value": value,
        "sha256": digest,
    }
    return witness


class RolloutEncoder:
    def __init__(self) -> None:
        self._values: dict[str, str] = {}
        self._active = IdentityPrefix()
        self._commit: str | None = None
        self._witness: _Witness | None = None

    def fork(self) -> RolloutEncoder:
        encoder = RolloutEncoder()
        encoder._values = dict(self._values)
        encoder._active = self._active
        encoder._commit = self._commit
        encoder._witness = self._witness
        return encoder

    def seed(
        self,
        commit_id: str,
        active: tuple[str, ...],
        *,
        restored: RolloutCommitState | None = None,
    ) -> None:
        """After a verified restore, encode the next append relative to its actual parent."""
        if restored and (restored.commit_id != commit_id or restored.active_event_uuids != active):
            raise ValueError("rollout seed does not match restored commit")
        self._witness = _Witness.from_commit(restored) if restored else None
        self._values.clear()
        self._active = IdentityPrefix(active)
        self._commit = commit_id

    def next_identities(self, base: str | None, active: Sequence[str]) -> IdentityPrefix:
        return IdentityPrefix(active, previous=self._active if self._commit == base else None)

    def encode(self, event: Event, *, identities: IdentityPrefix | None = None) -> list[Event]:
        if event.type not in {"rollout_commit", "rollout_request_prepared"}:
            return [event]
        payload = dict(event.payload)
        records: list[Event] = []
        references: dict[str, str] = {}
        manifest = payload.get("epoch_manifest")
        values = {"model_context": payload.get("model_context")}
        if isinstance(manifest, dict):
            values["epoch_envelope"] = manifest.get("envelope")
        for kind, value in values.items():
            digest = fingerprint(value)
            if self._values.get(kind) != digest:
                records.append(
                    Event(
                        type="rollout_value",
                        uuid=str(uuid4()),
                        ts=event.ts,
                        payload={
                            "encoding_version": 1,
                            "kind": kind,
                            "sha256": digest,
                            "value": value,
                        },
                    )
                )
            references[kind] = digest
        payload.pop("model_context", None)
        if isinstance(manifest, dict):
            payload["epoch_manifest"] = {
                key: value for key, value in manifest.items() if key != "envelope"
            }
        payload["storage_refs"] = references
        payload["encoding_version"] = 1
        if event.type == "rollout_commit":
            active = payload.pop("active_event_uuids", [])
            updated = identities or self.next_identities(payload.get("base_commit_id"), active)
            if updated.ids != tuple(active):
                raise ValueError("rollout identity candidate changed")
            self._witness = _witness_delta(payload, self._witness, self._commit, encode=True)
            keep = updated.keep
            # A tail edit invalidates the incremental hash, but the unchanged IDs
            # still need not be written. Keep this separate from IdentityPrefix.keep:
            # replay uses the latter to decide when to revalidate all source IDs.
            if (
                not keep
                and payload.get("schema_version") == 3
                and self._commit
                and payload.get("base_commit_id") == self._commit
            ):
                for old, new in zip(self._active.ids, updated.ids, strict=False):
                    if old != new:
                        break
                    keep += 1
            payload["active_event_delta"] = {
                "prefix": keep,
                "suffix": list(updated.ids[keep:]),
                "sha256": updated.digest,
            }
            self._active = updated
            self._commit = payload.get("commit_id")
        self._values.update(references)
        records.append(replace(event, payload=payload))
        return records


class RolloutDecoder:
    def __init__(self) -> None:
        self._values: dict[str, tuple[str, Any]] = {}
        self._active: list[str] = []
        self._active_prefix: SourceHasher | None = None
        self._commit: str | None = None
        self._witness: _Witness | None = None

    @classmethod
    def from_commit(cls, commit: RolloutCommitState) -> RolloutDecoder:
        """Resume reference validation at a verified terminal commit."""
        from .rollout import serialize_epoch, serialize_model_context

        decoder = cls()
        decoder._active = list(commit.active_event_uuids)
        decoder._commit = commit.commit_id
        decoder._witness = _Witness.from_commit(commit)
        manifest = serialize_epoch(
            commit.cache_epoch,
            history_generation=commit.history_generation,
            compaction_id=None,
            schema_version=commit.schema_version,
        )
        values = {
            "model_context": serialize_model_context(commit.model_context),
            "epoch_envelope": manifest["envelope"],
        }
        decoder._values = {kind: (fingerprint(value), value) for kind, value in values.items()}
        return decoder

    def _verify_active(self, keep: int, suffix: list[str], expected: object) -> list[str]:
        # Keep the SHA state immediately before the closing ']' of the verified
        # v1 JSON array. Only a complete, nonempty prefix can be extended.
        if keep and keep == len(self._active) and self._active_prefix is not None:
            active = self._active
            prefix = self._active_prefix.copy()
            if suffix:
                prefix.update(b",")
                prefix.update(_canonical_bytes(suffix)[1:-1])
            reusable = True
        else:
            active = self._active[:keep]
            prefix = sha256(_canonical_bytes(active + suffix)[:-1])
            # Old, unencoded records did not enforce a list of immutable strings.
            reusable = all(isinstance(item, str) for item in active)
        complete = prefix.copy()
        complete.update(b"]")
        if complete.hexdigest() != expected:
            raise SessionCorruptError("rollout identity digest mismatch")
        # Commit only after verification. Never expose the list backing the hash.
        active.extend(suffix)
        self._active = active
        self._active_prefix = prefix if reusable else None
        return active.copy()

    def decode(self, event: Event, *, materialize: bool = True) -> Event:
        payload = event.payload
        if event.type == "rollout_value":
            kind, digest = payload.get("kind"), payload.get("sha256")
            if (
                payload.get("encoding_version") != 1
                or kind not in {"model_context", "epoch_envelope"}
                or digest != fingerprint(payload.get("value"))
            ):
                raise SessionCorruptError("invalid rollout value version or digest")
            self._values[str(kind)] = (str(digest), payload.get("value"))
            return event
        if event.type not in {"rollout_commit", "rollout_request_prepared"}:
            return event
        if "final_wire_witness_delta" in payload and (
            event.type != "rollout_commit"
            or payload.get("schema_version") != 3
            or "encoding_version" not in payload
        ):
            raise SessionCorruptError("unexpected rollout witness delta")
        if "encoding_version" in payload:
            if payload["encoding_version"] != 1:
                raise SessionCorruptError("unsupported rollout storage encoding")
            payload = dict(payload)
            references = payload.pop("storage_refs", None)
            if not isinstance(references, dict) or set(references) != {
                "model_context",
                "epoch_envelope",
            }:
                raise SessionCorruptError("missing rollout storage references")
            for kind, digest in references.items():
                current = self._values.get(kind)
                if current is None or current[0] != digest:
                    raise SessionCorruptError("unresolved rollout storage reference")
                # Business readers need the same integrity checks, but discard
                # internal events immediately. Avoid copying large model state.
                value = copy.deepcopy(current[1]) if materialize else current[1]
                if kind == "model_context":
                    payload[kind] = value
                else:
                    manifest = payload.get("epoch_manifest")
                    if not isinstance(manifest, dict):
                        raise SessionCorruptError("missing rollout epoch manifest")
                    payload["epoch_manifest"] = {**manifest, "envelope": value}
            if event.type == "rollout_commit":
                delta = payload.pop("active_event_delta", None)
                if not isinstance(delta, dict):
                    raise SessionCorruptError("missing rollout identity delta")
                keep, suffix = delta.get("prefix"), delta.get("suffix")
                if (
                    type(keep) is not int
                    or keep < 0
                    or keep > len(self._active)
                    or not isinstance(suffix, list)
                    or any(not isinstance(item, str) for item in suffix)
                ):
                    raise SessionCorruptError("invalid rollout identity delta")
                if keep and payload.get("base_commit_id") != self._commit:
                    raise SessionCorruptError("rollout identity delta has a different base")
                witness = _witness_delta(payload, self._witness, self._commit, encode=False)
                payload["active_event_uuids"] = self._verify_active(
                    keep, suffix, delta.get("sha256")
                )
                self._witness = witness
            payload.pop("encoding_version")
            event = replace(event, payload=payload)
        elif event.type == "rollout_commit":
            self._witness = _witness_delta(payload, self._witness, self._commit, encode=False)
            active = payload.get("active_event_uuids", [])
            if isinstance(active, list):
                self._active = active.copy()
            self._active_prefix = None
        if event.type == "rollout_commit":
            self._commit = payload.get("commit_id")
        return event
