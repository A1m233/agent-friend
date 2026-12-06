"""Cross-account test of the NT file sharing behavior used by the bootstrap guard."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any


def qualify(executable: Path, facts: dict[str, Any]) -> None:
    os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
    from agent.command_runtime import CommandRuntime
    from agent.command_runtime.runtime import sandbox_context
    from agent.paths import sessions_dir
    from agent.session_workspaces import native
    from workspace_probe.probe import _child_env

    root = Path(tempfile.mkdtemp(prefix="af-admin-pin-")).resolve()
    facts.update(
        fixture=str(root),
        tested_entry="agent.session_workspaces.native.pin_relative",
        backend_sha256=hashlib.sha256(executable.read_bytes()).hexdigest(),
        commands=[],
    )
    writable, source = root / "writable", root / "code"
    writable.mkdir()
    source.mkdir()
    files = [
        Path(__file__).with_name("pin_fixture.py"),
        Path(__file__).parents[1] / "workspace_probe/worker.py",
    ]
    facts["source_sha256"] = {}
    for f in files:
        data = f.read_bytes()
        (source / f.name).write_bytes(data)
        facts["source_sha256"][f.name] = hashlib.sha256(data).hexdigest()
    home = sessions_dir().parent / "command-runtime" / "codex-home"
    runtime = CommandRuntime(
        executable,
        codex_home=home,
        execution_root=root / "execution",
        lifecycle_dir=root / "lifecycle",
        diagnostics_path=root / "diagnostics.json",
    )
    session = root.name

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("this qualification cannot provision accounts or elevate")

    runtime._perform_windows_sandbox_setup = forbidden  # type: ignore[method-assign]
    runtime._run_elevated_helper = forbidden  # type: ignore[method-assign]

    def start(action: str) -> str:
        proc = runtime.start_process(
            argv=(
                str(Path(sys.base_prefix) / "python.exe"),
                "-I",
                "-B",
                str(source / files[0].name),
                action,
            ),
            workdir=writable,
            env=_child_env(writable),
            mode="buffered",
            session_id=session,
            run_id=action,
            tool_call_id=action,
            sandbox=sandbox_context(
                workdir=writable,
                writable=True,
                additional_roots=((source, False),),
                network_enabled=False,
            ),
        )
        return proc.process_id

    actor_sid = ""

    def finish(action: str, pid: str) -> dict[str, Any]:
        nonlocal actor_sid
        proc = runtime.wait(pid, session_id=session, run_id=action, timeout_seconds=30)
        deadline = time.monotonic() + 8
        while proc.resource_state != "closed" and time.monotonic() < deadline:
            time.sleep(0.05)
            proc = next(
                (p for p in runtime.snapshots(session_id=session) if p.process_id == pid), proc
            )
        facts["commands"].append(
            {
                "action": action,
                "pid": pid,
                "exit_code": proc.exit_code,
                "resources": proc.resource_state,
                "sandbox": proc.sandbox_type,
            }
        )
        if (
            proc.exit_code != 0
            or proc.sandbox_type != "windowsRestrictedToken"
            or proc.resource_state != "closed"
        ):
            raise RuntimeError(f"restricted {action} failed: {proc.stderr_tail[-512:]!r}")
        result = json.loads(proc.stdout_tail)
        actor = result["actor"]
        if (
            not actor["restricted"]
            or actor["elevated"]
            or (
                actor["sid"] == native.current_identity().sid
                or (actor_sid and actor["sid"] != actor_sid)
            )
        ):
            raise ValueError("restricted actor identity changed")
        actor_sid = actor["sid"]
        return result

    try:
        if not runtime.windows_sandbox_ready:
            raise RuntimeError("existing restricted execution is unavailable")
        finish("create", start("create"))
        relative = "container/image.bin"
        image = writable / relative
        before = hashlib.sha256(image.read_bytes()).hexdigest()
        with native.pin_root(writable) as top:
            with ExitStack() as pins:
                parent = pins.enter_context(
                    native.pin_relative(top, "container", directory=True, access="inspect")
                )
                leaf = pins.enter_context(
                    native.pin_relative(parent, "image.bin", directory=False, access="attest")
                )
                identity = leaf.binding
                outcome = finish("rename_pinned", start("rename_pinned"))
                if (outcome["container"], outcome["image.bin"]) != (32, 32):
                    raise RuntimeError("pinned objects did not report ERROR_SHARING_VIOLATION")
                facts["pinned_renames"] = {
                    "parent_winerror": outcome["container"],
                    "leaf_winerror": outcome["image.bin"],
                    "independent_sibling_rename": outcome["sibling_rename"],
                }
            after = finish("rename_released", start("rename_released"))
            if (after["container"], after["image.bin"]) != (0, 0):
                raise RuntimeError("same actor could not exercise both renames after pin release")
            facts["released_renames"] = "succeeded"
            for action in ("hold_write", "hold_delete"):
                pid = start(action)
                try:
                    till = time.monotonic() + 15
                    while not (writable / (action + ".ready")).exists():
                        if time.monotonic() >= till:
                            raise TimeoutError("restricted file handle was not observed")
                        time.sleep(0.04)
                    try:
                        with native.pin_relative(top, relative, directory=False, access="attest"):
                            raise RuntimeError(f"accepted existing {action} access")
                    except OSError as error:
                        if error.winerror != 32:
                            raise
                        facts[action] = {"host_open_winerror": error.winerror}
                finally:
                    (writable / (action + ".stop")).touch(exist_ok=False)
                    finish(action, pid)
                with native.pin_relative(
                    top, relative, directory=False, access="attest"
                ) as checked:
                    if (
                        checked.binding != identity
                        or hashlib.sha256(image.read_bytes()).hexdigest() != before
                    ):
                        raise ValueError("fixture identity or bytes changed")
                facts[action]["released_pin"] = "succeeded"
        facts.update(
            status="pins_verified",
            file_sha256=before,
            actor_sid_sha256=hashlib.sha256(actor_sid.encode()).hexdigest(),
        )
        # All users and the root are bound to this newly created fixture. Keep its runtime evidence.
        for name in (
            "hold_write.ready",
            "hold_delete.ready",
            "hold_write.stop",
            "hold_delete.stop",
        ):
            (writable / name).unlink()
        image.unlink()
        image.parent.rmdir()
        writable.rmdir()
        for asset in files:
            (source / asset.name).unlink()
        source.rmdir()
    finally:
        runtime.close()
