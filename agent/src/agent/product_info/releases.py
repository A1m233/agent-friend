"""Bounded access to the product's public releases (not the Guide updater)."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

import httpx
from runtime_config.product_info import stable_version

REPOSITORY_URL = "https://github.com/A1m233/agent-friend"
API_URL = "https://api.github.com/repos/A1m233/agent-friend/releases"
MAX_BYTES = 4 * 1024 * 1024
MAX_PAGES = 10


class ReleaseReadError(Exception):
    """Safe stable errors; raw network messages may contain local proxy details."""


@dataclass(frozen=True)
class ReleaseCatalog:
    releases: list[dict[str, Any]]
    complete: bool
    etag: str | None = None
    not_modified: bool = False


def parse_release(value: object) -> dict[str, Any] | None:
    if (
        not isinstance(value, dict)
        or value.get("draft") is not False
        or value.get("prerelease") is not False
    ):
        return None
    tag = value.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v") or stable_version(tag[1:]) is None:
        return None
    release_id, body, url = value.get("id"), value.get("body"), value.get("html_url")
    if isinstance(release_id, bool) or not isinstance(release_id, int) or release_id <= 0:
        raise ReleaseReadError("release_metadata_invalid")
    if url != f"{REPOSITORY_URL}/releases/tag/{tag}":
        raise ReleaseReadError("release_source_mismatch")
    if body is not None and not isinstance(body, str):
        raise ReleaseReadError("release_metadata_invalid")
    return {
        "release_id": release_id,
        "version": tag[1:],
        "url": url,
        "body": body or "",
        "published_at": value.get("published_at"),
        "updated_at": value.get("updated_at"),
    }


class GitHubProductReleases:
    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    def fetch(self, *, etag: str | None = None) -> ReleaseCatalog:
        deadline = time.monotonic() + 20
        total = 0
        releases: list[dict[str, Any]] = []
        first_etag = None
        with httpx.Client(
            transport=self._transport,
            follow_redirects=False,
            timeout=5,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "agent-friend-product-info/1",
                "X-GitHub-Api-Version": "2026-03-10",
            },
        ) as client:
            for page in range(1, MAX_PAGES + 1):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ReleaseReadError("release_timeout")
                headers = {"If-None-Match": etag} if page == 1 and etag else None
                try:
                    with client.stream(
                        "GET",
                        API_URL,
                        params={"per_page": 100, "page": page},
                        headers=headers,
                        timeout=min(5, remaining),
                    ) as response:
                        if response.status_code == 304 and page == 1 and etag:
                            return ReleaseCatalog([], True, etag, True)
                        if response.status_code in {403, 429}:
                            raise ReleaseReadError("release_rate_limited")
                        response.raise_for_status()
                        chunks: list[bytes] = []
                        for chunk in response.iter_bytes(chunk_size=16384):
                            total += len(chunk)
                            if total > MAX_BYTES or time.monotonic() > deadline:
                                raise ReleaseReadError("release_read_limit")
                            chunks.append(chunk)
                        raw = json.loads(b"".join(chunks))
                        if not isinstance(raw, list):
                            raise ReleaseReadError("release_metadata_invalid")
                        for item in raw:
                            parsed = parse_release(item)
                            if parsed is not None:
                                releases.append(parsed)
                        if page == 1:
                            first_etag = response.headers.get("ETag")
                        if "next" not in response.links:
                            # ETag only covers the first page, so never use it to
                            # certify a cached multi-page catalog as unchanged.
                            return ReleaseCatalog(releases, True, first_etag if page == 1 else None)
                except (httpx.HTTPError, ValueError) as exc:
                    raise ReleaseReadError("release_fetch_failed") from exc
        return ReleaseCatalog(releases, False)
