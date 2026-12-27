"""One Markdown source for the desktop update summary and the GitHub Release body."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from versioning import SemVer

_START = "<!-- af:users:start -->"
_END = "<!-- af:users:end -->"
_APPENDIX = "<details>\n<summary>安装包校验与技术信息</summary>"
_COMPARE = "https://github.com/A1m233/agent-friend/compare/"
_RANGE = re.compile(r"## 从 ([0-9.]+) 升级到 ([0-9.]+)")
_BASE = re.compile(r"<!-- compare-from: ([0-9a-f]{40}) -->")
_PRIVATE = re.compile(r"(?i)[a-z]:[\\/](?!/)|/(?:Users|home|private/tmp|tmp)/|file://|\.pdb\b")
_TECHNICAL = re.compile(r"(?i)(?<![a-z0-9])(?:sha-?256|build[_ -]?id|[0-9a-f]{40,64})(?![a-z0-9])")
_STRUCTURE = re.compile(r"(?i)<!--|</?(?:details|summary)\b|[\x00-\x08\x0b-\x1f]")


def _stable(version: str) -> SemVer:
    parsed = SemVer.parse(version)
    if parsed.prerelease or parsed.build or not version.isascii() or len(version) > 80:
        raise ValueError("release notes require stable product versions")
    return parsed


@dataclass(frozen=True)
class ReleaseNotes:
    body: str
    summary: str
    comparisons: tuple[tuple[str, str], ...]

    def render(self, technical: str, *, source_commit: str) -> str:
        if not re.fullmatch("[0-9a-f]{40}", source_commit):
            raise ValueError("release notes require the exact source commit")
        if not technical.strip() or _PRIVATE.search(technical) or _STRUCTURE.search(technical):
            raise ValueError("missing or unsafe technical appendix")
        links = []
        head = source_commit
        for title, base in self.comparisons:
            if head == base:
                raise ValueError("release notes cannot compare a commit with itself")
            links.append(f"- [{title[3:]}的源码差异]({_COMPARE}{base}...{head})")
            head = base
        appendix = "\n".join([*links, technical.strip()])
        return f"{_START}\n{self.body}\n{_END}\n\n{_APPENDIX}\n\n{appendix}\n\n</details>\n"


def parse_release_notes(text: str, *, version: str) -> ReleaseNotes:
    """Validate the input shape. The release owner still reviews facts and readability."""
    upper = _stable(version)
    content = text.replace("\r\n", "\n").strip()
    if not content.startswith("## ") or len(content) > 48_000:
        raise ValueError("release notes must start with a version heading and fit in 48000 chars")
    sections = []
    comparisons = []
    summary = ""
    parts = re.split(r"(?m)(?=^## )", content)[1:]
    for part in parts:
        title, _, prose = part.partition("\n")
        if title != f"## 首次发布 {version}" or len(parts) != 1:
            match = _RANGE.fullmatch(title)
            if not match or _stable(match[2]) != upper or _stable(match[1]) >= upper:
                raise ValueError("use consecutive '## 从 X.Y.Z 升级到 X.Y.Z' ranges, newest first")
            upper = _stable(match[1])
            first, _, prose = prose.partition("\n")
            base = _BASE.fullmatch(first)
            if not base:
                raise ValueError(
                    "each range needs <!-- compare-from: FULL_COMMIT --> below its heading"
                )
            comparisons.append((title, base[1]))
        prose = prose.strip()
        if (
            _TECHNICAL.search(prose)
            or _PRIVATE.search(prose)
            or _STRUCTURE.search(prose)
            or re.search(r"(?m)^\s*```", prose)
            or _COMPARE in prose
        ):
            raise ValueError(
                "keep private data, source comparisons and build metadata out of user notes"
            )
        intro, _, details = prose.partition("\n\n")
        if (
            not intro
            or len(intro) > 500
            or "\n" in intro
            or intro.startswith(("#", "-", "*", ">"))
            or re.search(r"[`<>]|\*\*|\]\(", intro)
            or not re.search(r"(?m)^- \S", details)
        ):
            raise ValueError("each range needs a plain summary line and at least one user change")
        summary = summary or intro
        sections.append(f"{title}\n\n{prose}")
    return ReleaseNotes("\n\n".join(sections), summary, tuple(comparisons))


def load_release_notes(path: Path, *, version: str) -> ReleaseNotes:
    if not path.is_file() or path.stat().st_size > 192_000:
        raise ValueError("release notes file missing or too large")
    return parse_release_notes(path.read_text(encoding="utf-8"), version=version)


def read_rendered_notes(text: str, *, version: str, source_commit: str) -> ReleaseNotes:
    """Reconstruct the author input and check each link against its exact source pair."""
    contents = text.replace("\r\n", "\n")
    users, _, appendix = contents.partition(f"\n{_END}\n\n{_APPENDIX}\n\n")
    if not users.startswith(f"{_START}\n") or not appendix.endswith("\n\n</details>\n"):
        raise ValueError("release-notes.md has invalid section boundaries")
    users = users.removeprefix(f"{_START}\n")
    appendix = appendix.removesuffix("\n\n</details>\n")
    source = []
    for line in users.splitlines():
        source.append(line)
        if _RANGE.fullmatch(line):
            link, _, appendix = appendix.partition("\n")
            base = link.partition(_COMPARE)[2].partition("...")[0]
            source.append(f"<!-- compare-from: {base} -->")
    notes = parse_release_notes("\n".join(source), version=version)
    if notes.render(appendix, source_commit=source_commit) != contents:
        raise ValueError(
            "release-notes.md differs from the expected version ranges or source links"
        )
    return notes
