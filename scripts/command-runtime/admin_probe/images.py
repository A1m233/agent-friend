"""Bind the installed shell's static imports before starting the ordinary host process."""

from __future__ import annotations

import ctypes
import re
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from releases import sha256
from windows_shell_paths import shell_folder
from workspace_probe.worker import FileInfo, P, ok

from .bootstrap import ancestry, describe, require_qualified


def bind_imports(host: Path, helper: Path, stack: ExitStack, api: Any, sid: str) -> dict[str, Any]:
    import pefile

    system = shell_folder(37)
    require_qualified(ancestry([system], stack=stack, sid=sid, shared=True))
    observed: dict[str, Any] = {}
    for image in (host, helper):
        with pefile.PE(str(image), fast_load=True) as pe:
            pe.parse_data_directories(
                directories=[
                    pefile.DIRECTORY_ENTRY[k]
                    for k in ("IMAGE_DIRECTORY_ENTRY_IMPORT", "IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT")
                ]
            )
            modules = {
                entry.dll.decode("ascii").lower()
                for group in (
                    getattr(pe, "DIRECTORY_ENTRY_IMPORT", []),
                    getattr(pe, "DIRECTORY_ENTRY_DELAY_IMPORT", []),
                )
                for entry in group
            }
        if not modules:
            raise ValueError("expected static imports on the desktop image and its helper")
        for name in sorted(modules):
            if name in observed:
                continue
            if not re.fullmatch(r"[a-z0-9._-]+\.dll", name):
                raise ValueError("ambiguous import name")
            if name.startswith(("api-ms-win-", "ext-ms-win-")):
                observed[name] = {"source": "windows_api_set"}
                continue
            dll = system / name
            handle = api.open(str(dll), 0x20081, 1, None, 3, 0x00200000, None)
            if handle == P(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            stack.callback(api.close, handle)
            info = FileInfo()
            ok(api.info(handle, ctypes.byref(info)))
            owner, _, control, _, aces = api.raw_parts(handle)
            if (
                info.attrs & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY)
                or not (describe(owner, control, aces, sid, leaf=True)["qualified"])
            ):
                raise ValueError("unqualified system import")
            # Servicing hardlinks refer to the same protected Windows file and share its DACL.
            observed[name] = {"source": "system32", "sha256": sha256(dll)}
    return observed
