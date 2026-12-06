"""Fixed restricted actor for the administrator bootstrap sharing-mode qualification."""

from __future__ import annotations

import ctypes
import json
import sys
import time
from pathlib import Path

# -I suppresses the script's directory. The driver supplies a fresh read-only copy.
sys.path.insert(0, str(Path(__file__).parent))
from worker import Native, P


def main() -> None:
    native = Native()
    actor = native.actor()
    root = Path.cwd()
    if (
        not actor["restricted"]
        or actor["elevated"]
        or (root.name != "writable" or not root.parent.name.startswith("af-admin-pin-"))
    ):
        raise ValueError("expected restricted identity and isolated fixture")
    target = root / "container"
    leaf = target / "image.bin"
    action = sys.argv[1]
    result = {"action": action, "actor": actor}
    if action == "create":
        target.mkdir()
        with leaf.open("xb") as stream:
            stream.write(b"AF image binding qualification\n")
        with native.pinned(root, 0x20000, True) as (h, _):
            host = native.raw_parts(h)[0]
        if host == actor["sid"]:
            raise ValueError("fixture root was not created by the host")
        descriptor = P()
        if not native.from_sddl(
            f"D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;{actor['sid']})(A;;0x1300a9;;;{host})",
            1,
            ctypes.byref(descriptor),
            None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            for item, is_dir in ((leaf, False), (target, True)):
                with native.pinned(item, 0x60000, is_dir) as (handle, _):
                    if native.raw_parts(handle)[0] != actor["sid"]:
                        raise ValueError("fixture target owner changed")
                    status = native.set_object(handle, 4, descriptor)
                    if status < 0:
                        raise ctypes.WinError(native.nt_error(status))
        finally:
            native.free(descriptor)
    elif action in ("hold_write", "hold_delete"):
        rights = 0x40000000 if action == "hold_write" else 0x10000
        handle = native.open(str(leaf), rights, 7, None, 3, 0x00200000, None)
        if handle == P(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            (root / (action + ".ready")).touch(exist_ok=False)
            until = time.monotonic() + 20
            while not (root / (action + ".stop")).exists():
                if time.monotonic() >= until:
                    raise TimeoutError("host did not finish its bounded handle observation")
                time.sleep(0.03)
        finally:
            native.close(handle)
    elif action in ("rename_pinned", "rename_released"):
        sibling = target / "sibling.tmp"
        alternate_sibling = target / "sibling-moved.tmp"
        sibling.touch(exist_ok=False)
        sibling.rename(alternate_sibling)
        alternate_sibling.unlink()
        result["sibling_rename"] = True
        for item in (leaf, target):
            alternate = item.with_name(item.name + ".moved")
            try:
                item.rename(alternate)
            except OSError as error:
                result[item.name] = error.winerror
            else:
                alternate.rename(item)
                result[item.name] = 0
    else:
        raise ValueError("unknown fixture operation")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
