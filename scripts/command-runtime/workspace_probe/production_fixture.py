"""Fixed developer fixture. A separate restricted process creates the private output."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import ModuleType


def main() -> None:
    # The supplied source directory also holds the three standalone production
    # worker files. Isolated Python resolves all imports against this read-only root.
    package = ModuleType("_af_qualification")
    package.__path__ = [str(Path(__file__).resolve().parent)]
    sys.modules[package.__name__] = package
    from _af_qualification import native

    actor = native.current_identity()
    root = Path.cwd()
    if (
        not actor.restricted
        or actor.elevated
        or root.parent.name != "command-workspaces"
        or not root.name.startswith("session-")
        or any(root.iterdir())
    ):
        raise RuntimeError("an empty disposable workspace and restricted identity are required")
    staging = Path(tempfile.mkdtemp(prefix="private-staging-", dir=root))
    directory = staging / "artifact"
    directory.mkdir()
    (directory / "selected.bin").write_bytes(b"AF managed workspace selected\n")
    (directory / "other.bin").write_bytes(b"AF managed workspace other\n")
    original = directory.stat()
    destination = root / "private"
    directory.rename(destination)
    staging.rmdir()
    after = destination.stat()
    if (after.st_dev, after.st_ino) != (original.st_dev, original.st_ino):
        raise RuntimeError("private directory identity changed during move")
    print(
        json.dumps(
            {
                "status": "created",
                "actor_sid": actor.sid,
                "restricted": actor.restricted,
                "elevated": actor.elevated,
                "directory_identity_preserved": True,
            }
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
