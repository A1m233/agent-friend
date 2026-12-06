"""Create only fresh, protected roots belonging to the standard installer-smoke identity."""

from __future__ import annotations

import ctypes
from contextlib import ExitStack
from ctypes import wintypes
from pathlib import Path
from typing import Any

from install_contract import INSTALLER_SMOKE_PROFILE, WINDOWS_INSTALLER_MANUFACTURER
from workspace_probe.worker import P, SecurityAttributes, bind, ok

from .bootstrap import ancestry, require_qualified


def create_fresh_roots(paths: dict[str, Path], stack: ExitStack, native: Any, host: str) -> None:
    import winreg

    from agent.session_workspaces import native as handles

    name = INSTALLER_SMOKE_PROFILE.registry_product_name
    for key in (
        rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{name}",
        rf"Software\{WINDOWS_INSTALLER_MANUFACTURER}\{name}",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key):
                raise ValueError("installer-smoke registration already exists")
        except FileNotFoundError:
            pass
    fresh = (paths["install"], paths["data"])
    if any(p.exists() or p.is_symlink() or p.is_junction() for p in fresh):
        raise ValueError("installer-smoke program or data roots already exist")
    if paths["install"] != paths["local"] / name or paths["data"] != paths["roaming"] / name:
        raise ValueError("unexpected installer-smoke namespace")
    create = bind(
        ctypes.WinDLL("kernel32", use_last_error=True),
        "CreateDirectoryW",
        wintypes.BOOL,
        wintypes.LPCWSTR,
        P,
    )
    sd = P()
    ok(
        native.from_sddl(
            f"D:P(A;OICI;FA;;;{host})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", 1, ctypes.byref(sd), None
        )
    )
    try:
        attrs = SecurityAttributes(ctypes.sizeof(SecurityAttributes), sd, False)
        for p in fresh:
            stack.enter_context(handles.pin_root(p.parent))
            ok(create(str(p), ctypes.byref(attrs)))
            # Allow the installer to rename children such as active-install.json.pending.
            # The root stays pinned against deletion and must pass the strict leaf ACL check.
            require_qualified(ancestry([p], stack=stack, sid=host, shared=True))
    finally:
        native.free(sd)
