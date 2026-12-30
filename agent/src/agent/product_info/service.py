"""Join host facts with bounded, cached, version-scoped public release evidence."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from runtime_config.product_info import runtime_product_info, stable_version

from .releases import (
    MAX_BYTES,
    GitHubProductReleases,
    ReleaseCatalog,
    ReleaseReadError,
    user_release_body,
)

CACHE_SECONDS = 24 * 60 * 60
MAX_RESULT_CHARS = 48000


def _public_stable(current: dict[str, Any]) -> bool:
    return (
        current.get("profile_id") == "production"
        and current.get("build_mode") == "formal"
        and current.get("distribution") == "ordinary"
        and current.get("dirty") is False
    )


def _unavailable(reason: str) -> dict[str, Any]:
    return {"status": "unavailable", "reason": reason, "releases": []}


class ProductInfoService:
    def __init__(
        self,
        *,
        cache_path: Path,
        facts: Callable[[], dict[str, Any]] = runtime_product_info,
        client: GitHubProductReleases | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._path = cache_path
        self._facts = facts
        self._client = client or GitHubProductReleases()
        self._clock = clock
        self._lock = threading.Lock()

    def query(self, operation: str, *, timeout_seconds: float = 20) -> dict[str, Any]:
        facts = self._facts()
        result = {"operation": operation, **facts}
        if operation == "versions":
            return result
        if operation != "changes":
            return {"error": "invalid_operation"}
        current, previous = facts.get("current"), facts.get("previous")
        if not current or not _public_stable(current):
            return {**result, "changelog": _unavailable("not_public_stable_build")}
        if facts.get("history_status") != "known" or not previous:
            return {
                **result,
                "changelog": {
                    "status": "not_applicable",
                    "reason": facts.get("history_status", "unknown"),
                    "releases": [],
                },
            }
        if (
            previous.get("build_mode") != "formal"
            or previous.get("dirty") is not False
            or previous.get("distribution") != "ordinary"
        ):
            return {**result, "changelog": _unavailable("previous_not_public_stable_build")}
        return {
            **result,
            "changelog": self._changes(
                previous.get("version", ""),
                current.get("version", ""),
                timeout_seconds=timeout_seconds,
            ),
        }

    def available_changes(self, target_version: str) -> dict[str, Any]:
        """Only an explicit update check supplies a host-verified future target."""
        current = self._facts().get("current")
        if not current or not _public_stable(current):
            return _unavailable("not_public_stable_build")
        return self._changes(current.get("version", ""), target_version, timeout_seconds=5)

    def _changes(
        self, previous_version: str, target_version: str, *, timeout_seconds: float
    ) -> dict[str, Any]:
        start, end = stable_version(previous_version), stable_version(target_version)
        if start is None or end is None or start >= end:
            return _unavailable("invalid_version_range")
        # No queue behind another slow network request: its cache can be used on
        # the next explicit query, while local versions always remain available.
        if not self._lock.acquire(blocking=False):
            return _unavailable("query_in_progress")
        try:
            catalog, fetched_at, source, error = self._catalog(target_version, timeout_seconds)
        finally:
            self._lock.release()
        entries: list[dict[str, Any]] = []
        reasons: list[str] = []
        all_versions: set[str] = set()
        size = 0
        for release in sorted(
            catalog.releases, key=lambda r: stable_version(r["version"]) or (-1, -1, -1)
        ):
            version = release["version"]
            if version in all_versions:
                reasons.append("duplicate_version")
                continue
            all_versions.add(version)
            parsed = stable_version(version)
            if parsed is None or not start < parsed <= end:
                continue
            if len(entries) >= 50:
                reasons.append("result_truncated")
                continue
            item = dict(release)
            item["body"], gap = user_release_body(
                item["body"],
                previous_version=entries[-1]["version"] if entries else previous_version,
                version=version,
            )
            if gap:
                reasons.append(gap)
            elif not item["body"].strip():
                reasons.append("missing_release_body")
            available = max(0, MAX_RESULT_CHARS - size)
            if len(item["body"]) > available:
                item["body"] = item["body"][:available]
                item["truncated"] = True
                reasons.append("result_truncated")
            size += len(item["body"])
            entries.append(item)
        if not catalog.complete:
            reasons.append("release_list_incomplete")
        for boundary in (previous_version, target_version):
            if boundary not in all_versions:
                reasons.append("release_boundary_missing")
        if error:
            reasons.append(error)
        status = "complete" if not reasons else "partial" if entries else "unavailable"
        return {
            "status": status,
            "from_version": previous_version,
            "to_version": target_version,
            "source": source,
            "fetched_at": fetched_at,
            "stale": source == "stale_cache",
            "reasons": sorted(set(reasons)),
            "releases": entries,
        }

    def _catalog(
        self, target: str, timeout_seconds: float
    ) -> tuple[ReleaseCatalog, str | None, str, str | None]:
        now = self._clock()
        cached = self._load()
        if cached is not None:
            catalog, stamp = cached
            age = (now - datetime.fromisoformat(stamp)).total_seconds()
            if 0 <= age < CACHE_SECONDS and any(r["version"] == target for r in catalog.releases):
                return catalog, stamp, "cache", None
        try:
            fresh = self._client.fetch(
                etag=cached[0].etag if cached else None, timeout_seconds=timeout_seconds
            )
            if fresh.not_modified:
                if cached is None:
                    raise ReleaseReadError("release_cache_missing")
                fresh = cached[0]
            stamp = now.isoformat()
            if fresh.complete:
                self._save(fresh, stamp)
            return fresh, stamp, "live", None
        except ReleaseReadError as exc:
            if cached:
                return cached[0], cached[1], "stale_cache", str(exc)
            return ReleaseCatalog([], False), None, "unavailable", str(exc)

    def _load(self) -> tuple[ReleaseCatalog, str] | None:
        try:
            with self._path.open("rb") as stream:
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                return None
            data = json.loads(raw)
            if data.get("schema_version") != 1 or data.get("complete") is not True:
                return None
            stamp = data["fetched_at"]
            if datetime.fromisoformat(stamp).tzinfo is None:
                return None
            entries = data["releases"]
            if not isinstance(entries, list) or len(entries) > 1000:
                return None
            from .releases import REPOSITORY_URL

            for item in entries:
                if (
                    not isinstance(item, dict)
                    or stable_version(item.get("version")) is None
                    or not isinstance(item.get("body"), str)
                    or item.get("url") != f"{REPOSITORY_URL}/releases/tag/v{item['version']}"
                ):
                    return None
            etag = data.get("etag")
            if etag is not None and (
                not isinstance(etag, str) or len(etag) > 1024 or "\n" in etag or "\r" in etag
            ):
                return None
            return ReleaseCatalog(entries, True, etag), stamp
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return None

    def _save(self, catalog: ReleaseCatalog, stamp: str) -> None:
        temporary: str | None = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self._path.parent, delete=False
            ) as stream:
                temporary = stream.name
                json.dump(
                    {
                        "schema_version": 1,
                        "complete": True,
                        "fetched_at": stamp,
                        "etag": catalog.etag,
                        "releases": catalog.releases,
                    },
                    stream,
                    ensure_ascii=False,
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._path)
        except OSError:
            pass  # Cache storage is optional, unlike installation identity.
        finally:
            if temporary is not None:
                with suppress(OSError):
                    Path(temporary).unlink(missing_ok=True)
