"""Bounded evidence carried across adjacent pages of the same legacy journal."""

from __future__ import annotations

import json
from dataclasses import dataclass

from ..continuation import ContinuationTarget
from ..errors import SessionCorruptError
from ..events import Event

MAX_BYTES = 64 * 1024
MAX_IDS = 256


def decode_fingerprint(value: object) -> tuple[int, ...] | None:
    if not isinstance(value, str) or len(value) > 512:
        return None
    try:
        parts = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if isinstance(parts, list) and len(parts) == 6 and all(type(x) is int for x in parts):
        return tuple(parts)
    return None


def pending_ids(
    inactive: set[str], applied: set[str]
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    if (
        len(inactive) + len(applied) > MAX_IDS
        or sum(map(len, inactive)) + sum(map(len, applied)) > MAX_BYTES
    ):
        return None
    return tuple(sorted(inactive)), tuple(sorted(applied))


@dataclass(frozen=True)
class PageCheckpoint:
    epoch: str
    floor: int
    fingerprint: tuple[int, ...]
    boundary_id: str
    inactive: tuple[str, ...]
    applied: tuple[str, ...]
    recovery: ContinuationTarget | None

    def encode(self) -> bytes | None:
        target = self.recovery
        if (
            not isinstance(self.boundary_id, str)
            or len(self.boundary_id) > MAX_BYTES
            or (target and len(target.source_run_id) + len(target.root_run_id) > MAX_BYTES)
        ):
            return None
        values = [
            self.boundary_id,
            self.inactive,
            self.applied,
            [target.source_run_id, target.root_run_id, target.user_event.to_jsonl()]
            if target
            else None,
        ]
        raw = json.dumps(values, separators=(",", ":")).encode("ascii")
        return raw if len(raw) <= MAX_BYTES else None

    @classmethod
    def decode(
        cls, epoch: str, floor: int, token: tuple[int, ...], raw: bytes
    ) -> PageCheckpoint | None:
        if len(raw) > MAX_BYTES:
            return None
        try:
            boundary, inactive, applied, target = json.loads(raw)
            if (
                not isinstance(boundary, str)
                or not isinstance(inactive, list)
                or not isinstance(applied, list)
            ):
                return None
            if len(inactive) + len(applied) > MAX_IDS or not all(
                isinstance(uid, str) for uid in (*inactive, *applied)
            ):
                return None
            recovery = None
            if target is not None:
                if (
                    not isinstance(target, list)
                    or len(target) != 3
                    or not all(isinstance(s, str) for s in target)
                ):
                    return None
                recovery = ContinuationTarget(target[0], target[1], Event.from_jsonl(target[2]))
            return cls(epoch, floor, token, boundary, tuple(inactive), tuple(applied), recovery)
        except (ValueError, TypeError, RecursionError, SessionCorruptError):
            return None
