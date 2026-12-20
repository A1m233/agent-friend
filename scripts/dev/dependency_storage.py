"""Reserve fixed-volume space only on a cold development dependency cache."""

from __future__ import annotations

import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "_lib"))

from build_storage import Storage
from build_storage.execution import select_location
from build_storage.files import GIB
from build_storage.reservations import reserve


@contextmanager
def prepare_dependency(
    repo: Path,
    cache: Path,
    *,
    command: bool = False,
    python: bool = False,
    native: bool = False,
    driver: bool = False,
) -> Iterator[None]:
    # The pinned downloads and expanded payloads live together on the cache volume.
    # Python additionally runs a temporary venv probe on the system temporary volume.
    needs = []
    if command:
        needs.append(("command-runtime", cache, GIB))
    if python:
        needs.append(("managed-python", cache, 2 * GIB))
        needs.append(("managed-python-probe", Path(tempfile.gettempdir()), GIB // 2))
    if native or driver:
        needs.append(
            ("native-tools", cache, (2 * GIB if native else 0) + (GIB // 8 if driver else 0))
        )
    if not needs:
        yield
        return
    storage = Storage(repo)
    select_location(storage, [(cache, needs)], execute=True)
    with reserve(storage, needs):
        yield
