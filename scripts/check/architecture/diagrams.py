"""Use the installed desktop parser without starting a browser or fetching dependencies."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .references import Page


def check_diagrams(root: Path, pages: list[Page]) -> list[str]:
    blocks = [
        {"location": f"{page.path.as_posix()}:{number}", "source": source}
        for page in pages
        for number, source in page.diagrams
    ]
    if not blocks:
        return []
    try:
        result = subprocess.run(
            ["node", str(Path(__file__).with_name("parse_mermaid.cjs"))],
            cwd=root,
            input=json.dumps(blocks).encode(),
            capture_output=True,
            timeout=45,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"Cannot run Mermaid parser with Node: {exc}"]
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        return [f"Mermaid: {message or result.returncode}"]
    return []
