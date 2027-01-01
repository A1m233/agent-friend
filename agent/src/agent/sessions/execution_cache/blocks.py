"""Bounded physical encoding of disposable execution snapshots.

The short envelope is also the format used for a suffix proof. In a large
snapshot only the state value changes: it becomes a versioned sequence of
complete, newline-delimited JSON records. Most events and messages are single
values. Split a container or string only when even a single value is too big.
The digest includes the header, order, framing, and all records.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from time import perf_counter, thread_time
from typing import Any, BinaryIO

from ..query import CancelCheck, check_cancel

_INLINE = 512 * 1024
_RECORD = 256 * 1024
_HEADER = 4096
_BODY = b'{"body":'
_START = b',"state":["blocks-1"\n'
_END = b"]}"
_DIGEST = b',"sha256":"'
Encode = Callable[[object], bytes]


def _budget(value: object, remaining: int) -> int:
    """Conservative JSON byte bound; stop walking the tree as soon as it fails."""
    if isinstance(value, str):
        # The longest escape is \u0000. The encoder preserves non-ASCII text.
        return remaining - len(value) * 6 - 2
    if isinstance(value, (dict, tuple, list)):
        remaining -= len(value) + 2
        if isinstance(value, dict):
            for key, item in value.items():
                if remaining < 0:
                    break
                remaining = _budget(item, _budget(key, remaining) - 1)
        else:
            for item in value:
                if remaining < 0:
                    break
                remaining = _budget(item, remaining)
        return remaining
    if isinstance(value, int):
        return remaining - value.bit_length() - 6
    return remaining - 32


def _records(value: object, encode_json: Encode) -> Iterator[bytes]:
    # Container lengths count subsequent children, never bytes to allocate.
    if _budget(value, _RECORD) >= 0:
        yield b',["value",' + encode_json(value) + b"]\n"
    elif isinstance(value, dict):
        yield b',["object",%d]\n' % len(value)
        for key, item in value.items():
            yield from _records(key, encode_json)
            yield from _records(item, encode_json)
    elif isinstance(value, (list, tuple)):
        yield b',["array",%d]\n' % len(value)
        # Group adjacent small rows so the JSON decoder shares repeated
        # field names within a block. Never retain a global dictionary of keys.
        batch: list[object] = []
        remaining = _RECORD - 2
        for item in value:
            left = _budget(item, remaining - 1)
            if left < 0 and batch:
                yield b',["batch",' + encode_json(batch) + b"]\n"
                batch.clear()
                left = _budget(item, _RECORD - 3)
            if left >= 0:
                batch.append(item)
                remaining = left
            else:
                yield from _records(item, encode_json)
                remaining = _RECORD - 2
        if batch:
            yield b',["batch",' + encode_json(batch) + b"]\n"
    elif isinstance(value, str):
        step = (_RECORD - 2) // 6
        yield b',["string",%d]\n' % ((len(value) + step - 1) // step)
        for offset in range(0, len(value), step):
            yield b',["value",' + encode_json(value[offset : offset + step]) + b"]\n"
    else:
        raise ValueError("unsupported large snapshot value")


@dataclass
class Encoded:
    data: bytes | Iterator[bytes]
    size: int = 0

    def write(self, stream: BinaryIO, phases: dict[str, float]) -> None:
        if isinstance(self.data, bytes):
            stream.write(self.data)
            return
        wall, cpu = perf_counter(), thread_time()
        batch = bytearray()
        for part in self.data:
            batch.extend(part)
            if len(batch) >= _RECORD:
                phases["serialization_ms"] += (perf_counter() - wall) * 1000
                phases["serialization_cpu_ms"] += (thread_time() - cpu) * 1000
                self.size += stream.write(batch)
                batch.clear()
                wall, cpu = perf_counter(), thread_time()
        phases["serialization_ms"] += (perf_counter() - wall) * 1000
        phases["serialization_cpu_ms"] += (thread_time() - cpu) * 1000
        self.size += stream.write(batch)


def _stream(body: dict[str, Any], encode_json: Encode) -> Iterator[bytes]:
    header = encode_json({k: v for k, v in body.items() if k != "state"})[:-1] + _START
    if len(header) + len(_BODY) > _HEADER:
        raise ValueError("oversized snapshot header")
    digest = sha256(header)
    yield _BODY + header
    for record in _records(body["state"], encode_json):
        digest.update(record)
        yield record
    digest.update(_END)
    yield _END + _DIGEST + digest.hexdigest().encode("ascii") + b'"}'


def encode(body: dict[str, Any], encode_json: Encode) -> Encoded:
    if _budget(body, _INLINE - 100) >= 0:
        raw = encode_json(body)
        trailer = _DIGEST + sha256(raw).hexdigest().encode("ascii") + b'"}'
        data = _BODY + raw + trailer
        return Encoded(data, len(data))
    return Encoded(_stream(body, encode_json))


def _read_value(record: Callable[[], tuple[str, Any]], first: tuple[str, Any] | None = None) -> Any:
    kind, payload = first or record()
    if kind == "value":
        return payload
    if type(payload) is not int or payload < 0:
        raise ValueError("invalid snapshot block length")
    if kind == "array":
        children: list[Any] = []
        while len(children) < payload:
            child = record()
            if child[0] == "batch":
                batch = child[1]
                if not isinstance(batch, list) or not batch or len(batch) > payload - len(children):
                    raise ValueError("invalid snapshot array batch")
                children.extend(batch)
            else:
                children.append(_read_value(record, child))
        return children
    if kind == "object":
        obj: dict[str, Any] = {}
        for _ in range(payload):
            key = _read_value(record)
            if not isinstance(key, str) or key in obj:
                raise ValueError("invalid snapshot key")
            obj[key] = _read_value(record)
        return obj
    if kind == "string":
        parts = []
        for _ in range(payload):
            op, part = record()
            if op != "value" or not isinstance(part, str):
                raise ValueError("invalid snapshot string fragment")
            parts.append(part)
        return "".join(parts)
    raise ValueError("unrecognized snapshot block")


def _decode(
    path: Path,
    first: bytes,
    size: int,
    finite_float: Callable[[str], float],
    cancel_check: CancelCheck,
) -> object:
    with path.open("rb") as stream:
        if stream.readline(_HEADER) != first:
            raise ValueError("snapshot changed during read")
        digest = sha256(first[len(_BODY) :])

        def record() -> tuple[str, Any]:
            check_cancel(cancel_check)
            row = stream.readline(_RECORD + 32)
            if not row.startswith(b",[") or not row.endswith(b"]\n"):
                raise ValueError("invalid or incomplete snapshot block")
            digest.update(row)
            pair = json.loads(row[1:], parse_constant=finite_float, parse_float=finite_float)
            if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str):
                raise ValueError("invalid snapshot block")
            return pair[0], pair[1]

        # This candidate is private until the entire digest and EOF match.
        candidate = _read_value(record)
        digest.update(_END)
        expected = _END + _DIGEST + digest.hexdigest().encode("ascii") + b'"}'
        if stream.read(len(expected) + 1) != expected or stream.tell() != size:
            raise ValueError("snapshot digest mismatch")
        check_cancel(cancel_check)
        return candidate


def open_snapshot(
    path: Path,
    finite_float: Callable[[str], float],
    cancel_check: CancelCheck,
) -> tuple[bytes, int, Callable[[], object] | None]:
    """Return just the header and a deferred reader, or the bounded inline bytes."""
    size = path.stat().st_size
    if size <= _INLINE:
        raw = path.read_bytes()
        check_cancel(cancel_check)
        first = raw[:_HEADER].partition(b"\n")[0] + b"\n"
        if not first.endswith(_START):
            return raw, len(raw), None
    else:
        with path.open("rb") as stream:
            first = stream.readline(_HEADER)
        check_cancel(cancel_check)
        if not first.endswith(_START):
            # Oversize older envelopes have no safe read boundary. Rebuild once.
            raise ValueError("unsupported large snapshot framing")

    def read() -> object:
        return _decode(path, first, size, finite_float, cancel_check)

    return first, size, read
