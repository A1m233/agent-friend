"""Cold execution fields backed by verified ranges of the original session journal.

Only execution readers create these views. Ordinary loads and exports keep their
existing representation. No descriptor, complete line or decoded body is cached
by a location, including after the first access.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import local
from time import sleep
from typing import Any, BinaryIO
from weakref import ref

from .errors import HistoryRecoveryError, SessionCorruptError
from .events import Event
from .query import _freeze, _ReadOnlyDict
from .store_types import SourceVersion

_MIN_ROW_BYTES = 512
_RUN_MARKERS = frozenset({"run_started", "run_terminal"})
_ROW_DIGEST = re.compile("(?:event:)?[0-9a-f]{64}")
type _UsageKeys = tuple[tuple[str, str], ...]
# User text is an active input to every turn. Skill evidence and legacy
# indirect request provenance both revisit it, including before compaction.
_BODY_KEYS: dict[str, tuple[str, ...]] = {
    "assistant_message": ("content", "content_parts"),
    "tool_call_request": ("args", "arguments_json"),
    "tool_call_result": ("content",),
    "system_trigger": ("system_prompt_addendum",),
    "provider_reasoning_state": ("data",),
}


def needs_row_digest(event_type: str, size: int) -> bool:
    return event_type in _RUN_MARKERS or (size >= _MIN_ROW_BYTES and event_type in _BODY_KEYS)


def _large(value: object) -> bool:
    return (isinstance(value, str) and len(value) >= 512) or (
        isinstance(value, (list, dict)) and bool(value)
    )


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


class AppendProjection(local):
    """Hand off projections across a synchronous store.append → session.append.

    Writers may append on different threads. Keep at most their last batch and
    require the same session *and* object, never a UUID alone. A missed handoff
    just retains the original in-memory event until the next load.
    """

    def __init__(self) -> None:
        self._sid = ""
        self._batch: dict[int, tuple[ref[Event], Event]] = {}

    def record(
        self,
        sid: str,
        history: ColdHistory,
        offset: int,
        events: list[Event],
        encoded: list[bytes],
    ) -> None:
        self._sid = sid
        self._batch.clear()
        for event, line in zip(events, encoded, strict=True):
            size = len(line)
            if (
                event.type in _BODY_KEYS
                and needs_row_digest(event.type, size)
                and not is_projected(event)
                and any(_selection(event))
            ):
                # Take even the inline metadata from the exact bytes committed.
                # Writers are free to reuse their mutable dictionaries.
                durable = Event.from_jsonl(line.decode("utf-8"))
                projected = history.project(durable, offset, size, hashlib.sha256(line).hexdigest())
                if projected is not durable:
                    self._batch[id(event)] = ref(event), projected
            offset += size

    def take(self, sid: str, event: Event) -> Event:
        if self._sid == sid:
            match = self._batch.pop(id(event), None)
            if match is not None and match[0]() is event:
                return match[1]
        return event


def _selection(event: Event) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    payload = tuple(k for k in _BODY_KEYS[event.type] if _large(event.payload.get(k)))
    usage = ("context_usage",) if isinstance(event.meta.get("context_usage"), dict) else ()
    extra = event.meta.get("extra")
    details = (
        tuple(k for k, v in extra.items() if k != "public_evidence" and _large(v))
        if event.type == "tool_call_result" and isinstance(extra, dict)
        else ()
    )
    return payload, usage, details


@dataclass(frozen=True, slots=True)
class ColdHistory:
    """Bind offsets to an already validated journal. Appends preserve earlier ranges."""

    path: Path
    version: SourceVersion
    _usage: dict[_UsageKeys, _UsageKeys] = field(
        default_factory=dict, init=False, compare=False, repr=False
    )

    def _usage_keys(self, keys: _UsageKeys) -> _UsageKeys:
        # Long journals repeat the same model/namespace/calibration identities.
        # Share immutable tuples only within the owning source, never globally.
        if len(self._usage) < 128 and all(len(name) <= 256 for _, name in keys):
            return self._usage.setdefault(keys, keys)
        return self._usage.get(keys, keys)

    def project(self, event: Event, offset: int, size: int, digest: str | None = None) -> Event:
        if (
            event.type not in _BODY_KEYS
            or not needs_row_digest(event.type, size)
            or is_projected(event)
        ):
            return event
        payload_keys, meta_keys, extra_keys = _selection(event)
        if not (payload_keys or meta_keys or extra_keys):
            return event
        if digest is None:
            digest = hashlib.sha256(event.to_jsonl().encode("utf-8")).hexdigest()
            digest = "event:" + digest
        row = _Row(self, event.uuid, event.type, offset, size, digest)
        payload, meta = event.payload, event.meta
        if payload_keys:
            payload = _Fields(_hot(payload, payload_keys), row, "payload", payload_keys)
        if meta_keys or extra_keys:
            visible = _hot(meta, meta_keys)
            extra = meta.get("extra")
            if meta_keys:
                from .active_history import usage_index_keys

                visible["context_usage"] = self._usage_keys(
                    tuple(usage_index_keys(meta["context_usage"]))
                )
            if extra_keys and isinstance(extra, dict):
                visible["extra"] = _Fields(_hot(extra, extra_keys), row, "extra", extra_keys)
            meta = _Fields(visible, row, "meta", meta_keys)
        return replace(event, payload=payload, meta=meta)

    def decode_event(self, value: dict[str, Any]) -> Event:
        event = Event.from_json_object(value)
        if "cold" not in value:
            return event
        ref = value["cold"]
        if (
            not isinstance(ref, dict)
            or event.type not in _BODY_KEYS
            or not {"offset", "size", "digest"} <= ref.keys()
        ):
            raise ValueError("invalid execution event locator")
        row = _Row(self, event.uuid, event.type, ref["offset"], ref["size"], ref["digest"])
        payload, meta = event.payload, event.meta
        extra = meta.get("extra")
        fields = _keys(ref, "payload", payload, _BODY_KEYS[event.type])
        usage = _keys(ref, "meta", meta, ("context_usage",))
        extra_keys = _keys(ref, "extra", extra)
        if not (fields or usage or extra_keys) or (
            extra_keys and (event.type != "tool_call_result" or "public_evidence" in extra_keys)
        ):
            raise ValueError("invalid cold field selection")
        if usage:
            index = meta["context_usage"]
            if (
                not isinstance(index, (list, tuple))
                or len(index) > 5
                or any(
                    not isinstance(key, (list, tuple))
                    or len(key) != 2
                    or not all(isinstance(value, str) for value in key)
                    or key[0] not in {"tokens", "anchor", "calibration", "cache", "lineage"}
                    for key in index
                )
            ):
                raise ValueError("invalid usage positions")
            meta = {
                **meta,
                "context_usage": self._usage_keys(tuple((kind, name) for kind, name in index)),
            }
        if fields:
            payload = _Fields(payload, row, "payload", fields)
        if extra_keys and isinstance(extra, dict):
            meta = {**meta, "extra": _Fields(extra, row, "extra", extra_keys)}
        if usage or extra_keys:
            meta = _Fields(meta, row, "meta", usage)
        return replace(event, payload=payload, meta=meta)


def _keys(
    ref: dict[str, Any], section: str, fields: Any, allowed: tuple[str, ...] | None = None
) -> tuple[str, ...]:
    keys = ref.get(section, [])
    if (
        not isinstance(keys, list)
        or any(
            not isinstance(key, str)
            or not isinstance(fields, dict)
            or key not in fields
            or (section != "meta" and fields[key] is not None)
            or (allowed is not None and key not in allowed)
            for key in keys
        )
        or len(keys) != len(set(keys))
    ):
        raise ValueError("invalid execution field reference")
    return tuple(keys)


@dataclass(frozen=True, slots=True)
class _Row:
    owner: ColdHistory
    uuid: str
    kind: str
    offset: int
    size: int
    digest: str

    def __post_init__(self) -> None:
        if (
            type(self.offset) is not int
            or type(self.size) is not int
            or self.offset < 0
            or self.size < (1 if self.kind in _RUN_MARKERS else _MIN_ROW_BYTES)
            or self.offset + self.size > self.owner.version[2]
            or not isinstance(self.digest, str)
            or _ROW_DIGEST.fullmatch(self.digest) is None
        ):
            raise ValueError("invalid cold journal range")

    def _read_line(self, handle: BinaryIO) -> bytes:
        delays = iter((0.01, 0.02, 0.04, 0.08))
        while True:
            try:
                handle.seek(self.offset)
                # A corrupt range must not force a read of all later records.
                line = handle.readline(self.size)
                if not line.endswith((b"\n", b"\r")) and handle.readline(2) not in {
                    b"\n",
                    b"\r\n",
                    b"",
                }:
                    raise HistoryRecoveryError("source_conflict")
                return line
            except PermissionError as exc:
                # A Windows append can briefly lock the prefix during fsync.
                # Retry on this descriptor only, as for a pinned journal read.
                delay = next(delays, None)
                if os.name != "nt" or exc.errno != errno.EACCES or delay is None:
                    raise
                sleep(delay)

    def load(self) -> Event:
        path, version = self.owner.path, self.owner.version
        try:
            with path.open("rb") as handle:
                info = os.fstat(handle.fileno())
                if _identity(info) != version[:2] or info.st_size < version[2]:
                    raise HistoryRecoveryError("session_replaced")
                line = self._read_line(handle)
                after = path.stat()
                if (
                    len(line) != self.size
                    or _identity(after) != version[:2]
                    or after.st_size < version[2]
                ):
                    raise HistoryRecoveryError("session_replaced")
        except OSError as exc:
            raise HistoryRecoveryError("session_replaced") from exc
        return self.decode(line)

    def decode(self, line: bytes) -> Event:
        """Validate one exact range, including when a migration shares a reader."""
        if len(line) != self.size:
            raise HistoryRecoveryError("source_conflict")
        raw = not self.digest.startswith("event:")
        if raw and hashlib.sha256(line).hexdigest() != self.digest:
            raise HistoryRecoveryError("source_conflict")
        try:
            event = Event.from_jsonl(line.decode("utf-8"))
        except (UnicodeError, SessionCorruptError) as exc:
            raise HistoryRecoveryError("source_conflict") from exc
        if (
            event.uuid != self.uuid
            or event.type != self.kind
            or (
                not raw
                and hashlib.sha256(event.to_jsonl().encode("utf-8")).hexdigest()
                != self.digest.removeprefix("event:")
            )
        ):
            raise HistoryRecoveryError("source_conflict")
        return event


def _hot(fields: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    # Keep key order. The actual values are retrieved only for selected rows.
    result = fields.copy()
    for key in keys:
        result[key] = None
    return result


class _Fields(_ReadOnlyDict):
    """Execution-owned immutable mapping. Field access is lazy, bulk reads explicit."""

    __slots__ = ("cold", "row", "section")

    def __init__(
        self,
        fields: dict[str, Any] | Iterable[tuple[str, Any]],
        row: _Row | None = None,
        section: str = "",
        cold: tuple[str, ...] = (),
    ) -> None:
        values = fields.items() if isinstance(fields, dict) else fields
        super().__init__((key, _freeze(value)) for key, value in values)
        self.row, self.section, self.cold = row, section, cold

    def _read(self) -> dict[str, Any]:
        if self.row is None:  # dataclasses.asdict reconstructs already detached key/value pairs.
            return dict(dict.items(self))
        event = self.row.load()
        if self.section == "extra":
            value = event.meta.get("extra")
        else:
            value = event.payload if self.section == "payload" else event.meta
        if not isinstance(value, dict) or any(k not in value for k in self.cold):
            raise HistoryRecoveryError("source_conflict")
        return value

    def __getitem__(self, key: str) -> Any:
        return _freeze(self._read()[key]) if key in self.cold else super().__getitem__(key)

    def get(self, key: str, default: Any = None) -> Any:
        return self[key] if key in self.cold else super().get(key, default)

    def __copy__(self) -> _Fields:
        return self

    def __iter__(self) -> Iterator[str]:
        # dict(mapping) and **mapping should respect __getitem__ rather than
        # using CPython's internal fast copy for plain dict iterators.
        return super().__iter__()

    def copy(self) -> dict[str, Any]:
        return {key: _freeze(value) for key, value in self._read().items()}

    def items(self) -> Any:
        return self.copy().items()

    def values(self) -> Any:
        return self.copy().values()

    def __eq__(self, other: object) -> bool:
        if other is self:
            return True
        return self.copy() == (other.copy() if isinstance(other, _Fields) else other)

    def __ne__(self, other: object) -> bool:
        return not self == other

    def __repr__(self) -> str:
        return repr(self.copy())


def usage_positions(meta: dict[str, Any]) -> Iterable[tuple[str, str]]:
    """Index all positions without fetching old usage observations."""
    from .active_history import usage_index_keys

    if isinstance(meta, _Fields) and "context_usage" in meta.cold:
        return dict.__getitem__(meta, "context_usage")
    return usage_index_keys(meta.get("context_usage"))


def is_projected(event: Event) -> bool:
    return any(
        isinstance(fields, _Fields) and fields.row is not None
        for fields in (event.payload, event.meta)
    )


def encode_event(event: Event) -> dict[str, Any]:
    """Encode one locator and inline structural fields, never the source path."""
    value = event.to_json_object()
    for section, fields in (("payload", event.payload), ("meta", event.meta)):
        if not isinstance(fields, _Fields) or fields.row is None:
            continue
        row = fields.row
        ref = value.setdefault(
            "cold", {"offset": row.offset, "size": row.size, "digest": row.digest}
        )
        visible = dict(dict.items(fields))
        ref[section] = list(fields.cold)
        extra = visible.get("extra")
        if isinstance(extra, _Fields):
            ref["extra"] = list(extra.cold)
            visible["extra"] = dict(dict.items(extra))
        value[section] = visible
    return value
