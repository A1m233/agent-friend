"""Populate one newly allocated installer-smoke workspace under the restricted actor."""

from __future__ import annotations

import ctypes
import hashlib
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from worker import Native, P, ok

PAYLOADS = {
    "selected.bin": b"AF selected native recovery\n",
    "other.bin": b"AF other native recovery\n",
}


def main() -> None:
    nonce, cap = sys.argv[1:]
    if (
        uuid.UUID(nonce).version != 4
        or uuid.UUID(nonce).hex != nonce
        or cap not in {"read", "count", "delete"}
    ):
        raise ValueError("invalid fixture identity")
    root = Path.cwd()
    expected = "session-" + hashlib.sha256(("admin-qualification-" + nonce).encode()).hexdigest()
    if (
        root.name != expected
        or root.parent.name != "command-workspaces"
        or (root.parent.parent.name != "agent-friend-installer-smoke" or any(root.iterdir()))
    ):
        raise ValueError("expected a fresh installer-smoke fixture")
    native = Native()
    actor = native.actor()
    with native.pinned(root, 0x20000, True) as (h, _):
        host = native.raw_parts(h)[0]
    if actor["sid"] == host or actor["elevated"] or not actor["restricted"]:
        raise ValueError("expected distinct restricted fixture owner")
    directory = root / "private"
    directory.mkdir()
    for name, data in PAYLOADS.items():
        with (directory / name).open("xb") as stream:
            stream.write(data)
    ids = {}
    for path in (directory / "selected.bin", directory / "other.bin", directory):
        is_dir = path == directory
        # The owner keeps its data but lacks WRITE_DAC, even with Windows' implicit
        # owner rights. BA and SYSTEM can maintain these three synthetic objects.
        # Read/delete fixtures start after the host already has metadata access.
        grant = "" if cap == "count" else f"(A;;{'0x1000a1' if is_dir else '0x80'};;;{host})"
        sddl = f"D:P(A;;FA;;;BA)(A;;FA;;;SY)(A;;0x1301bf;;;OW)(A;;0x1301bf;;;{actor['sid']}){grant}"
        sd = P()
        ok(native.from_sddl(sddl, 1, ctypes.byref(sd), None))
        try:
            with native.pinned(path, 0x60000, is_dir) as (handle, binding):
                if native.raw_parts(handle)[0] != actor["sid"]:
                    raise ValueError("fixture owner mismatch")
                status = native.set_object(handle, 4, sd)
                if status < 0:
                    raise ctypes.WinError(native.nt_error(status))
                ids[path.relative_to(root).as_posix()] = binding
        finally:
            native.free(sd)
        try:
            with native.pinned(path, 0x40000, is_dir):
                raise ValueError("fixture owner retained WRITE_DAC")
        except PermissionError:
            pass
    print(
        json.dumps(
            {
                "bindings": ids,
                "actor_sid_sha256": hashlib.sha256(actor["sid"].encode()).hexdigest(),
                "restricted": actor["restricted"],
                "elevated": actor["elevated"],
            }
        )
    )


if __name__ == "__main__":
    main()
