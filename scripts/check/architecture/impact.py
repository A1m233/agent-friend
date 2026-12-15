"""Rank live documentation references. Hints never select tests or require edits."""

from __future__ import annotations

import ast
import subprocess
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .references import definitions, read_pages


def _base_sources(root: Path, base: str, paths: list[str]) -> Iterator[tuple[str, bytes]]:
    """Read only referenced, changed Python sources from a verified commit in one Git call."""
    if not paths:
        return
    requests = "".join(f"{base}:{path}\n" for path in paths).encode()
    data = subprocess.check_output(
        ["git", "cat-file", "--batch"], input=requests, cwd=root, stderr=subprocess.PIPE
    )
    offset = 0
    for path in paths:
        end = data.index(b"\n", offset)
        header = data[offset:end]
        offset = end + 1
        if header.endswith(b" missing"):
            yield path, b""
            continue
        size = int(header.split()[-1])
        yield path, data[offset : offset + size]
        offset += size + 1


def architecture_impact(root: Path, base: str, changed: list[str]) -> dict[str, Any]:
    root = root.resolve()
    paths = set(changed)
    refs: dict[str, set[str]] = defaultdict(set)
    names: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for page in read_pages(root):
        for label, target in page.links():
            source = target.as_posix()
            if source not in paths or source.startswith("docs/architecture/"):
                continue
            refs[source].add(page.path.as_posix())
            if label.startswith("py:") and target.suffix == ".py":
                names[source][label[3:]].add(page.path.as_posix())

    direct = []
    fallback = []
    for source, data in _base_sources(root, base, sorted(names)):
        target = root / source
        try:
            old = definitions(data)
            new = definitions(target.read_bytes()) if target.is_file() else {}
        except (SyntaxError, OSError, ValueError):
            fallback.append(source)
            continue
        for name, pages in sorted(names[source].items()):
            before, after = old.get(name), new.get(name)
            if before is None and after is None:
                continue
            if before is None or after is None or ast.dump(before) != ast.dump(after):
                direct.append({"source": source, "symbol": name, "pages": sorted(pages)})
                refs[source].difference_update(pages)

    readmes = {
        Path(path).parts[0] + "/README.md"
        for path in paths
        if "/" in path and not path.startswith(("docs/", "."))
    }
    return {
        "advisoryOnly": True,
        "symbolMatches": direct,
        "fileMatches": [
            {"source": source, "pages": sorted(pages)}
            for source, pages in sorted(refs.items())
            if pages
        ],
        "fileOnlyFallback": fallback,
        "moduleReadmes": sorted(path for path in readmes if (root / path).is_file()),
    }
