"""Per-connection Responses WebSocket availability, independent of session history."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

_LOG = logging.getLogger(__name__)
_COOLDOWNS = (300, 1800, 21600, 86400)
_CACHE_VERSION = 1
_MAX_BYTES = 1024 * 1024
_DIGEST = re.compile("[0-9a-f]{64}")


def transport_key(
    connection_id: str, base_url: str, protocol: str, credential_revision: str | None
) -> str:
    """Digest the validated connection identity without any credential material."""
    url = urlsplit(base_url.strip())
    port = url.port
    if port == {"http": 80, "https": 443}.get(url.scheme):
        port = None
    identity = (
        connection_id,
        url.scheme,
        url.hostname,
        port,
        url.path.rstrip("/"),
        protocol,
        credential_revision or connection_id,
    )
    return sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def _cache_key(key: str) -> str:
    """Never serialize a raw caller-supplied connection label."""
    return key if _DIGEST.fullmatch(key) else sha256(key.encode()).hexdigest()


@dataclass(frozen=True)
class _Record:
    succeeded: bool
    failure: str | None = None
    failures: int = 0
    retry_at: float = 0.0

    @classmethod
    def decode(cls, data: object) -> _Record | None:
        if not isinstance(data, dict):
            return None
        ok, reason = data.get("succeeded"), data.get("failure")
        count, deadline = data.get("failures"), data.get("retry_at")
        if not isinstance(ok, bool) or type(count) is not int:
            return None
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
            return None
        if not 0 <= deadline <= 253_402_300_799:  # Finite Unix timestamp through year 9999.
            return None
        if reason == "temporary" and ok and 0 < count <= len(_COOLDOWNS) and deadline:
            return cls(True, reason, count, deadline)
        if reason is None and ok and count == 0 and not deadline:
            return cls(True)
        if reason in ("unsupported", "http_only") and count == 1 and not deadline:
            return cls(ok, reason, 1)
        return None


@dataclass
class _Target:
    record: _Record | None = None
    issued: int = 0
    applied: int = 0
    checking: int | None = None


class TransportHealth:
    """Shared by connections in one runtime. No sockets or response IDs live here."""

    def __init__(self, path: Path | None = None, *, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._clock = clock
        self._lock = Lock()
        self._writer = Lock()
        self._targets: dict[str, _Target] = {}
        if path is not None:
            self._load(path)

    def acquire(self, key: str, *, probe: bool = False) -> TransportAttempt | None:
        """Only the initial or recovering connection needs an exclusive attempt."""
        key = _cache_key(key)
        with self._lock:
            target = self._targets.setdefault(key, _Target())
            record = target.record
            if target.checking is not None:
                return None
            if (
                record is not None
                and record.failure
                and not probe
                and (record.failure != "temporary" or self._clock() < record.retry_at)
            ):
                return None
            target.issued += 1
            if record is None or record.failure:
                target.checking = target.issued
            return TransportAttempt(self, key, target, probe)

    def retain(self, keys: set[str]) -> None:
        """Invalidate handles for retired settings, even when a key later returns."""
        active = {_cache_key(key) for key in keys}
        with self._lock:
            removed = self._targets.keys() - active
            if not removed:
                return
            for key in removed:
                del self._targets[key]
        self._save()

    def _load(self, path: Path) -> None:
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                raise ValueError
            data = json.loads(raw)
            if (
                not isinstance(data, dict)
                or type(data.get("version")) is not int
                or data["version"] != _CACHE_VERSION
            ):
                raise ValueError
            records = data.get("records")
            if not isinstance(records, dict):
                raise ValueError
            for key, value in records.items():
                record = _Record.decode(value)
                if _DIGEST.fullmatch(key) and record is not None:
                    self._targets[key] = _Target(record)
            if len(self._targets) != len(records):
                _LOG.warning("responses_transport_cache ignored_invalid_records")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError):
            _LOG.warning("responses_transport_cache read_failed")

    def _save(self) -> None:
        if self._path is None:
            return
        # Serialize writers, then take the latest snapshot. Disk I/O never
        # holds up an admission decision, and delayed writes cannot roll it back.
        with self._writer:
            with self._lock:
                records = {
                    key: asdict(target.record)
                    for key, target in self._targets.items()
                    if target.record is not None
                }
            temporary: str | None = None
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self._path.parent, delete=False
                ) as stream:
                    temporary = stream.name
                    json.dump({"version": _CACHE_VERSION, "records": records}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self._path)
            except OSError:
                _LOG.warning("responses_transport_cache write_failed")
            finally:
                if temporary is not None:
                    with suppress(OSError):
                        Path(temporary).unlink(missing_ok=True)


class TransportAttempt:
    """One attempt's findings. An unproven WS failure awaits the HTTP outcome."""

    def __init__(self, health: TransportHealth, key: str, target: _Target, probe: bool) -> None:
        self._health = health
        self._key = key
        self._target = target
        self._order = target.issued
        self._probe = probe
        self._waiting_http = False
        self._done = False

    def success(self) -> None:
        """Only after the model response has completed and passed validation."""
        self._finish("success")

    def failure(self, *, unsupported: bool = False, retry_after: float | None = None) -> None:
        """Report a transport fault. retry_after is the server's delay in seconds."""
        self._finish("unsupported" if unsupported else "temporary", retry_after)

    def http_success(self) -> None:
        """The same target completed HTTP after an initial WS failure."""
        self._finish("http_only")

    def cancel(self) -> None:
        """Release without a verdict, e.g. cancellation or both paths failed."""
        self._finish("cancel")

    def _finish(self, outcome: str, retry_after: float | None = None) -> None:
        health, target = self._health, self._target
        with health._lock:
            if self._done or health._targets.get(self._key) is not target:
                return
            if outcome != "cancel" and self._waiting_http != (outcome == "http_only"):
                return
            old = target.record
            if not self._probe and outcome == "temporary" and old is None:
                self._waiting_http = True
                return
            self._done = True
            if target.checking == self._order:
                target.checking = None
            if self._order <= target.applied or outcome == "cancel":
                return
            if self._probe and outcome != "success":
                return
            target.applied = self._order
            if outcome == "success":
                new = _Record(True)
            elif outcome == "temporary" and old is not None:
                count = min(old.failures + 1, len(_COOLDOWNS))
                delay = _COOLDOWNS[count - 1]
                backoff = retry_after if retry_after and math.isfinite(retry_after) else 0
                new = _Record(True, outcome, count, health._clock() + max(delay, backoff))
            else:
                new = _Record(old is not None and old.succeeded, outcome, 1)
            if old == new:
                return
            target.record = new
        health._save()
