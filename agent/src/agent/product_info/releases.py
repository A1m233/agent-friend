"""Bounded access to the product's public releases (not the Guide updater)."""

from __future__ import annotations

import json
import re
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


_START = "<!-- af:users:start -->"
_END = "<!-- af:users:end -->"
_RANGE = re.compile(r"## 从 ([0-9.]+) 升级到 ([0-9.]+)")


def user_release_body(body: str, *, previous_version: str, version: str) -> tuple[str, str | None]:
    """Return applicable user notes and any evidence gap, before truncation."""
    if "<!-- af:users:" not in body:
        return body, None
    invalid = ("", "missing_release_body")
    if body.count(_START) != 1 or body.count(_END) != 1:
        return invalid
    _, _, remainder = body.partition(_START)
    content, end, _ = remainder.partition(_END)
    content = content.strip()
    if not content or not end or "<!-- af:users:" in content or "<details" in content.casefold():
        return invalid
    lower = stable_version(previous_version)
    upper = stable_version(version)
    if lower is None or upper is None or lower >= upper:
        return invalid
    first, _, prose = content.partition("\n")
    if first.rstrip() == f"## 首次发布 {version}":
        if not prose.strip() or "\n## " in content:
            return invalid
        return content, None

    # Additional sections cover delivered builds without a separate public release.
    # Each section ends at the previous section's lower boundary, newest first.
    sections = re.split(r"(?m)(?=^## )", content)
    if sections[0]:
        return invalid
    result = []
    covered = False
    for section in sections[1:]:
        title, _, changes = section.partition("\n")
        match = _RANGE.fullmatch(title.rstrip())
        if not match or not changes.strip():
            return invalid
        start = stable_version(match[1])
        if stable_version(match[2]) != upper or start is None or start >= upper:
            return invalid
        if lower <= start:
            result.append(section.strip())
            covered = start == lower
        upper = start
    return "\n\n".join(result), None if covered else "release_boundary_missing"


def _intro(prose: str) -> str:
    """Use a single plain paragraph, also for older unpartitioned releases."""
    prose = re.split(r"(?i)<details\b|<!--", prose, maxsplit=1)[0].strip()
    lines: list[str] = []
    for line in prose.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "<", "```")):
            break
        if lines and line.startswith(("- ", "* ")):
            break
        line = re.sub(r"\[([^\[\]]+)\]\([^()]+\)", r"\1", line)
        line = line.removeprefix("- ").removeprefix("* ")
        lines.append(line.replace("**", "").replace("`", ""))
    return " ".join(lines).strip()


def summarize_user_changes(changes: dict[str, Any]) -> tuple[str, bool] | None:
    """Project only the local upgrade interval already selected by user_release_body."""
    summaries: list[tuple[str, str]] = []
    incomplete = changes["status"] != "complete"
    for release in reversed(changes["releases"]):
        version = release["version"]
        body = release["body"].replace("\r\n", "\n").strip()
        ranged = body.startswith("## 从 ")
        # Older releases also have level-two headings for known issues and
        # installer details. Only an upgrade heading starts another interval.
        sections = re.split(r"(?m)(?=^## 从 )", body)[1:] if ranged else [body]
        for section in sections:
            title, _, rest = section.partition("\n")
            match = _RANGE.fullmatch(title.rstrip())
            if ranged and (not match or match[2] != version):
                incomplete = True
                break
            if match and version == changes["from_version"]:
                break
            text = _intro(rest if title.startswith("#") else section)
            if text:
                summaries.append((version, text))
            else:
                incomplete = True
            if match:
                version = match[1]
    if not summaries:
        return None
    if len(summaries) == 1 and summaries[0][0] == changes["to_version"]:
        notes = summaries[0][1]
    else:
        notes = "\n\n".join(f"{version} · {text}" for version, text in summaries)
    warning = ""
    if changes.get("stale"):
        warning = "\n\n说明来自过期缓存，内容可能不完整。"
    elif incomplete:
        warning = "\n\n部分版本的更新说明不完整。"
    if len(notes) + len(warning) > 2048 or "result_truncated" in changes.get("reasons", ()):
        warning = "\n\n说明过长，已截断。" + warning
        notes = notes[: 2048 - len(warning)].rstrip()
    return notes + warning, not warning


class GitHubProductReleases:
    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        self._transport = transport

    def fetch(self, *, etag: str | None = None, timeout_seconds: float = 20) -> ReleaseCatalog:
        deadline = time.monotonic() + timeout_seconds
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
                        raw_data = bytearray()
                        for chunk in response.iter_bytes():
                            total += len(chunk)
                            if total > MAX_BYTES or time.monotonic() > deadline:
                                raise ReleaseReadError("release_read_limit")
                            raw_data.extend(chunk)
                        raw = json.loads(raw_data)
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
