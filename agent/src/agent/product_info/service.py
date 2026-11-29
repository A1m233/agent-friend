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

from .releases import MAX_BYTES, GitHubProductReleases, ReleaseCatalog, ReleaseReadError

CACHE_SECONDS = 24 * 60 * 60
MAX_RESULT_CHARS = 48000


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

    def query(self, operation: str) -> dict[str, Any]:
        facts = self._facts()
        result = {"operation": operation, **facts}
        if operation == "versions":
            return result
        if operation != "changes":
            return {"error": "invalid_operation"}
        current, previous = facts.get("current"), facts.get("previous")
        if (
            not current
            or current.get("profile_id") != "production"
            or current.get("build_mode") != "formal"
            or current.get("distribution") != "ordinary"
            or current.get("dirty") is not False
        ):
            return {
                **result,
                "changelog": {
                    "status": "unavailable",
                    "reason": "not_public_stable_build",
                    "releases": [],
                },
            }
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
            return {
                **result,
                "changelog": {
                    "status": "unavailable",
                    "reason": "previous_not_public_stable_build",
                    "releases": [],
                },
            }
        start, end = stable_version(previous.get("version")), stable_version(current.get("version"))
        if start is None or end is None or start >= end:
            return {
                **result,
                "changelog": {
                    "status": "unavailable",
                    "reason": "invalid_version_range",
                    "releases": [],
                },
            }
        # No queue behind another slow network request: its cache can be used on
        # the next explicit query, while local versions always remain available.
        if not self._lock.acquire(blocking=False):
            return {
                **result,
                "changelog": {
                    "status": "unavailable",
                    "reason": "query_in_progress",
                    "releases": [],
                },
            }
        try:
            catalog, fetched_at, source, error = self._catalog(current["version"])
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
            if not item["body"].strip():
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
        for boundary in (previous["version"], current["version"]):
            if boundary not in all_versions:
                reasons.append("release_boundary_missing")
        if error:
            reasons.append(error)
        status = "complete" if not reasons else "partial" if entries else "unavailable"
        return {
            **result,
            "changelog": {
                "status": status,
                "from_version": previous["version"],
                "to_version": current["version"],
                "source": source,
                "fetched_at": fetched_at,
                "stale": source == "stale_cache",
                "reasons": sorted(set(reasons)),
                "releases": entries,
            },
        }

    def _catalog(self, target: str) -> tuple[ReleaseCatalog, str | None, str, str | None]:
        now = self._clock()
        cached = self._load()
        if cached is not None:
            catalog, stamp = cached
            age = (now - datetime.fromisoformat(stamp)).total_seconds()
            if 0 <= age < CACHE_SECONDS and any(r["version"] == target for r in catalog.releases):
                return catalog, stamp, "cache", None
        try:
            fresh = self._client.fetch(etag=cached[0].etag if cached else None)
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
