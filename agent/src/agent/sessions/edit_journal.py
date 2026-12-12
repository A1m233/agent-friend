"""Redo one accepted edit without replacing or copying the session log.

The writer holds the same exclusive file lock as ordinary appends. Recovery
only extends a byte-for-byte prefix of the recorded append. An unrelated
tail is evidence of conflicting writes, never permission to truncate.
"""

from __future__ import annotations

import json
import os
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO, cast

import portalocker

from .errors import SessionCorruptError, SessionPersistError
from .events import Event


def pending_path(path: Path) -> Path:
    return path.with_suffix(".edit")


def _sync_directory(directory: Path) -> None:
    if os.name != "nt":
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _prefix_digest(source: BinaryIO, end: int) -> str:
    source.seek(0)
    digest = sha256()
    remaining = end
    while remaining:
        chunk = source.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise SessionCorruptError("编辑所依赖的会话前缀已丢失")
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()


def publish(
    path: Path,
    source: BinaryIO,
    *,
    session_id: str,
    operation: str,
    size: int,
    verified_digest: str | None,
    chunks: list[bytes],
) -> Path:
    target = pending_path(path)
    if target.exists():
        raise SessionPersistError("上一次编辑尚未完成")
    suffix = sha256()
    for chunk in chunks:
        suffix.update(chunk)
    header = {
        "version": 1,
        "session": session_id,
        "operation": operation,
        "size": size,
        "prefix": verified_digest or _prefix_digest(source, size),
        "suffix": suffix.hexdigest(),
    }
    source.seek(0, os.SEEK_END)
    if source.tell() != size:
        raise SessionCorruptError("编辑期间历史已发生变化")
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write(json.dumps(header, separators=(",", ":")).encode() + b"\n")
            temp.writelines(chunks)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, target)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def _replay(target: Path, source: BinaryIO) -> None:
    try:
        with target.open("rb") as record:
            header = json.loads(record.readline())
            encoded = record.read()
        marker = Event.from_jsonl(encoded.lstrip(b"\n").split(b"\n", 1)[0].decode())
        size = header["size"]
        if (
            header["version"] != 1
            or type(size) is not int
            or size <= 0
            or marker.type != "turn_rewrite"
            or marker.uuid != header["operation"]
            or not encoded.endswith(b"\n")
            or sha256(encoded).hexdigest() != header["suffix"]
        ):
            raise SessionCorruptError("编辑恢复记录不完整")
        source.seek(0)
        meta = Event.from_jsonl(source.readline().decode())
        if (
            meta.type != "session_meta"
            or meta.uuid != header["session"]
            or _prefix_digest(source, size) != header["prefix"]
        ):
            raise SessionCorruptError("编辑恢复记录与原会话不匹配")
    except (KeyError, ValueError, TypeError) as exc:
        raise SessionCorruptError("编辑恢复记录无法校验") from exc
    saved = source.read(len(encoded) + 1)
    if not encoded.startswith(saved):
        raise SessionCorruptError("编辑恢复时发现其他写入，已保留原始历史")
    source.seek(0, os.SEEK_END)
    if len(saved) != len(encoded):
        source.write(encoded[len(saved) :])
    source.flush()
    os.fsync(source.fileno())
    complete(target)


def complete(target: Path) -> None:
    target.unlink()
    _sync_directory(target.parent)


def recover_if_needed(path: Path, *, timeout: float) -> None:
    """Check again under the journal lock. Never acquire maintenance while reading."""
    target = pending_path(path)
    try:
        if not target.exists():
            return
        with portalocker.Lock(path, "r+b", timeout=timeout) as source:
            if target.exists():
                _replay(target, cast(BinaryIO, source))
    except (OSError, portalocker.exceptions.LockException) as exc:
        raise SessionPersistError("会话编辑暂时无法完成，请稍后重试") from exc
