"""Exercise the real installed host driver using an isolated native-contract fixture."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from .bootstrap import PROFILE, ancestry, require_qualified

SELECTED = b"AF selected native recovery\n"
OTHER = b"AF other native recovery\n"


def write_new(path: Path, value: Any) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, separators=(",", ":"))
        stream.flush()
        os.fsync(stream.fileno())


def bounded_json(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        data = stream.read(65537)
    if len(data) > 65536 or not isinstance(value := json.loads(data), dict):
        raise ValueError("invalid fixture record")
    return value


def workspace(data: Path, nonce: str) -> tuple[str, Path]:
    if UUID(nonce).version != 4 or UUID(nonce).hex != nonce or data.name != PROFILE.data_namespace:
        raise ValueError("invalid qualification fixture")
    sid = "admin-qualification-" + nonce
    return sid, data / "command-workspaces" / (
        "session-" + hashlib.sha256(sid.encode()).hexdigest()
    )


def denied(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            stream.read(1)
    except PermissionError:
        return True
    return False


def _verify_private_pair(scope: Path) -> None:
    """Check only the named synthetic leaves and their sizes, without reading either."""
    from agent.session_workspaces import native

    private = scope / "private"
    with (
        native.pin_root(scope) as root,
        native.pin_relative(root, "private", directory=True) as directory,
    ):
        expected = {"selected.bin": len(SELECTED), "other.bin": len(OTHER)}
        if {p.name for p in private.iterdir()} != set(expected):
            raise ValueError("unexpected private fixture contents")
        for name, size in expected.items():
            identity = native.named_binding(directory, name, directory=False)
            with native.pin_relative(directory, name, directory=False) as leaf:
                if leaf.binding != identity or leaf.path.lstat().st_size != size:
                    raise ValueError("private fixture identity or size changed")


def host_environment(system32: Path) -> dict[str, str]:
    allowed = {
        "SYSTEMROOT",
        "WINDIR",
        "SYSTEMDRIVE",
        "PROGRAMDATA",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
    }
    return {k: v for k, v in os.environ.items() if k.upper() in allowed} | {"PATH": str(system32)}


def prepare_fixture_state(data: Path) -> Path:
    from agent.command_runtime.lifecycle.windows import protect_directory

    state = data / "workspace-state"
    # The Bridge publishes real recovery tickets here and rejects inherited DACLs.
    for directory in (state, state / "admin-requests", state / "admin-qualification"):
        protect_directory(directory)
    return state


def prepare(executable: Path, data: Path, capability: str, facts: dict[str, Any]) -> None:
    from agent.command_runtime import CommandRuntime
    from agent.command_runtime.runtime import sandbox_context
    from agent.paths import sessions_dir
    from agent.session_workspaces import native
    from workspace_probe.probe import _child_env

    nonce = uuid4().hex
    sid, scope = workspace(data, nonce)
    state = prepare_fixture_state(data)
    scope.parent.mkdir(exist_ok=True)
    with ExitStack() as pins:
        require_qualified(
            ancestry(
                [state / "admin-qualification", state / "admin-requests"],
                stack=pins,
                sid=native.current_identity().sid,
            )
        )
        scope.mkdir()
        held = pins.enter_context(native.pin_root(scope))
        facts.update(fixture_id=nonce, session_id=sid, root_binding=asdict(held.binding))
        scratch = Path(tempfile.mkdtemp(prefix="af-admin-qualification-")).resolve()
        source = scratch / "code"
        source.mkdir()
        for file in (
            Path(__file__).with_name("asset_fixture.py"),
            Path(__file__).parents[1] / "workspace_probe/worker.py",
        ):
            (source / file.name).write_bytes(file.read_bytes())
        runtime = CommandRuntime(
            executable,
            codex_home=sessions_dir().parent / "command-runtime" / "codex-home",
            execution_root=scratch / "execution",
            lifecycle_dir=scratch / "lifecycle",
            diagnostics_path=scratch / "diagnostics.json",
        )
        pins.callback(runtime.close)

        def refuse(*args: Any, **kwargs: Any) -> None:
            raise ValueError("native qualification cannot provision or elevate its fixture creator")

        runtime._perform_windows_sandbox_setup = refuse  # type: ignore[method-assign]
        runtime._run_elevated_helper = refuse  # type: ignore[method-assign]
        if not runtime.windows_sandbox_ready:
            raise ValueError("existing restricted execution unavailable")
        proc = runtime.start_process(
            argv=(
                str(Path(sys.base_prefix) / "python.exe"),
                "-I",
                "-B",
                str(source / "asset_fixture.py"),
                nonce,
                capability,
            ),
            workdir=scope,
            env=_child_env(scope),
            mode="buffered",
            session_id=sid,
            run_id=nonce,
            tool_call_id=nonce,
            sandbox=sandbox_context(
                workdir=scope,
                writable=True,
                network_enabled=False,
                additional_roots=((source, False),),
            ),
        )
        proc = runtime.wait(proc.process_id, session_id=sid, run_id=nonce, timeout_seconds=30)
        until = time.monotonic() + 8
        while proc.resource_state != "closed" and time.monotonic() < until:
            time.sleep(0.05)
            proc = next(
                (p for p in runtime.snapshots(session_id=sid) if p.process_id == proc.process_id),
                proc,
            )
        if (
            proc.exit_code != 0
            or proc.resource_state != "closed"
            or proc.sandbox_type != "windowsRestrictedToken"
        ):
            raise ValueError(f"fixture creation did not close cleanly: {proc.stderr_tail[-256:]!r}")
        output = json.loads(proc.stdout_tail)
        files_denied = all(denied(scope / "private" / f) for f in ("selected.bin", "other.bin"))
        if not output["restricted"] or output["elevated"] or not files_denied:
            raise ValueError("ordinary user does not observe the required initial access fault")
        if capability == "count":
            # This is an input to the desktop probe only. No permission change is requested.
            from workspace_probe.production import _denied

            if not _denied(scope / "private", directory=True):
                raise ValueError("expected a private directory for the desktop probe")
        else:
            _verify_private_pair(scope)
        if capability == "delete":
            try:
                with native.pin_relative(
                    held, "private/selected.bin", directory=False, access="remove"
                ):
                    raise ValueError("fixture was already deletable")
            except PermissionError:
                pass
        evidence = {
            "fixture_id": nonce,
            "session_id": sid,
            "root_binding": asdict(held.binding),
            "capability": capability,
            "source_build": facts["build_id"],
            "source_shell": facts["shell_sha256"],
            **output,
        }
        write_new(state / "admin-qualification" / f"{nonce}.json", evidence)
        facts.update(
            fixture=evidence,
            initial_enumeration_denied=capability == "count",
            fixture_worker=proc.process_id,
            worker_resource_state=proc.resource_state,
            status="fixture_prepared",
        )


def verify_cancellation(
    expected: str,
    reply: dict[str, Any],
    terminal: dict[str, Any],
    worker: tuple[int, int] | None,
    phases: list[str],
) -> None:
    if expected == "declined-elevation":
        state, cause, confirmed = "not_created", "workspace_elevation_cancelled", False
    elif expected == "declined-plan":
        state, cause, confirmed = "closed", "workspace_cancelled", True
    else:
        raise ValueError("unknown cancellation case")
    if (
        (reply["status"], terminal["status"], terminal["worker_state"])
        != ("cancelled", "cancelled", state)
        or reply["error_code"] != cause
        or terminal["error_code"] != cause
        or (worker is not None) != confirmed
        or ("awaiting_confirmation" in phases) != confirmed
        or "before_change" in phases
        or "changed" in phases
    ):
        raise ValueError("unexpected cancellation outcome")


def launch(image: Path, data: Path, nonce: str, expected: str, facts: dict[str, Any]) -> None:
    from agent.session_workspaces import admin_journal, admin_resources, native
    from agent.session_workspaces.safe_cleanup import remove_workspace
    from agent.session_workspaces.types import RootBinding
    from windows_shell_paths import shell_folder

    from .process_witness import RecoveryProcesses

    sid, scope = workspace(data, nonce)
    state = data / "workspace-state"
    with ExitStack() as pins:
        require_qualified(
            ancestry(
                [state / "admin-qualification", state / "admin-requests"],
                stack=pins,
                sid=native.current_identity().sid,
            )
        )
        record = bounded_json(state / "admin-qualification" / f"{nonce}.json")
        cap = record["capability"]
        if cap == "count":
            raise ValueError("count is a desktop denial fixture only; admin recovery is retired")
        if (
            record["fixture_id"],
            record["session_id"],
            record["source_build"],
            record["source_shell"],
        ) != (nonce, sid, facts["build_id"], facts["shell_sha256"]) or cap not in {
            "read",
            "delete",
        }:
            raise ValueError("fixture/candidate identity changed")
        bound = RootBinding(**record["root_binding"])
        selected = "private/selected.bin"
        ticket = {
            "schema_version": 1,
            "request_id": nonce,
            "operation_id": "wrec_" + nonce,
            "attempt": 1,
            "session_id": sid,
            "session_key": scope.name,
            "root_binding": record["root_binding"],
            "capability": cap,
            "selected": [{"relative_path": selected, "binding": record["bindings"][selected]}]
            if cap == "read"
            else [],
            "expires_at_ms": int(time.time() * 1000) + 120000,
        }
        journal = state / "admin-results" / f"{nonce}.jsonl"
        if journal.exists():
            raise ValueError("fixture was already claimed")
        with native.pin_root(scope, expected=bound):
            write_new(state / "admin-requests" / f"{nonce}.json", ticket)
            system32 = shell_folder(37)  # CSIDL_SYSTEM
            facts.update(
                fixture_id=nonce, capability=cap, expected=expected, host_launch_requested=True
            )
            with subprocess.Popen(
                [str(image), "--qualify-workspace-recovery", nonce],
                cwd=system32,
                env=host_environment(system32),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as client:
                import psutil

                process = psutil.Process(client.pid)
                born = admin_resources._created(int(client._handle))
                if not born or Path(process.exe()) != image:
                    raise ValueError("qualification client identity mismatch")
                facts.update(client_pid=client.pid, client_creation=born)
                helper = state / "admin-code" / nonce / "agent-friend-workspace-maintenance.exe"
                witness = RecoveryProcesses(
                    facts, (client.pid, born), image, native.current_identity().sid, system32, pins
                )
                # Leave time for the client's 140-second outcome wait and process exit.
                until = time.monotonic() + 150
                try:
                    while client.poll() is None and time.monotonic() < until:
                        if "coordinator_observation_error" not in facts:
                            try:
                                witness.poll(journal, ticket, helper)
                            except (OSError, ValueError, psutil.Error) as observation_error:
                                # Retain the native result even when identity evidence is incomplete.
                                facts["coordinator_observation_error"] = str(observation_error)[
                                    :250
                                ]
                        time.sleep(0.03)
                    out, _ = client.communicate(timeout=max(0.01, until - time.monotonic()))
                except subprocess.TimeoutExpired:
                    client.terminate()
                    client.wait(timeout=8)
                    raise TimeoutError(
                        "workspace recovery timed out; retain the fixture and native journal"
                    ) from None
                finally:
                    evidence = witness.modules.facts
                    if not evidence["snapshots"] and not evidence["gaps"]:
                        evidence["gaps"].append({"reason": "broker_not_seen_before_client_exit"})
                facts.update(client_exit=client.returncode, host_exit=witness.exit_code())
            reply = json.loads(out)
            if reply.get("request_id") != nonce:
                raise ValueError("unexpected host result")
            facts["host_reply"] = reply
        if not journal.is_file():
            raise ValueError("no durable native journal")
        with journal.open("rb") as stream:
            raw = stream.read(2 * 1024 * 1024 + 1)
        if not raw.endswith(b"\n") or len(raw) > 2 * 1024 * 1024:
            raise ValueError("incomplete native journal")
        events = [json.loads(row) for row in raw.splitlines()]
        facts["journal_sha256"] = hashlib.sha256(raw).hexdigest()
        if any(
            (e.get("request_id"), e.get("operation_id"), e.get("attempt"))
            != (nonce, ticket["operation_id"], 1)
            for e in events
        ):
            raise ValueError("native journal operation identity mismatch")
        phases = [e.get("phase") for e in events if e.get("sequence")]
        facts.update(
            phases=phases, elevation_requested="awaiting_elevation" in phases, terminal=events[-1]
        )
        terminal = events[-1]
        admin_journal.parse_journal(
            raw, {k: ticket[k] for k in ("schema_version", "request_id", "operation_id", "attempt")}
        )
        if (
            witness.host is None
            or facts["host_exit"] is None
            or "coordinator_observation_error" in facts
            or events[0].get("kind") != "host_started"
            or (events[0].get("host_pid"), events[0].get("host_creation")) != witness.host
        ):
            raise ValueError("native coordinator identity or closure was not verified")
        if (
            not terminal.get("broker_closed")
            or terminal.get("kind") != "host_finished"
            or phases.count("awaiting_elevation") != 1
        ):
            raise ValueError("native broker did not settle one elevation attempt")
        broker = admin_journal._pair(terminal, "broker")
        worker = admin_journal._pair(terminal, "worker")
        if (
            not broker
            or not admin_resources.exited(broker)
            or (worker and not admin_resources.exited(worker))
        ):
            raise ValueError("native helper process closure was not independently verified")
        if worker and "awaiting_confirmation" in phases:
            facts["confirmation_worker"] = {"pid": worker[0], "creation": worker[1]}
        if expected != "applied":
            verify_cancellation(expected, reply, terminal, worker, phases)
            if not denied(scope / selected) or not denied(scope / "private/other.bin"):
                raise ValueError("unexpected content access after cancellation")
            facts["status"] = "cancellation_verified"
            return
        if (reply["status"], terminal["status"], terminal["worker_state"]) != (
            "applied",
            "applied",
            "closed",
        ):
            raise ValueError("native operation did not finish with settled resources")
        if not facts.get("observed_images"):
            raise ValueError("actual native host images were not observed")
        if not phases.count("changed") or phases.count("before_change") != phases.count("changed"):
            raise ValueError("native operation did not persist matching per-object changes")
        _verify_private_pair(scope)
        if cap == "read":
            if (scope / selected).read_bytes() != SELECTED or not denied(
                scope / "private/other.bin"
            ):
                raise ValueError("selected read did not preserve neighbor protection")
        elif not all(denied(scope / "private" / f) for f in ("selected.bin", "other.bin")):
            raise ValueError("unexpected content access")
        if cap == "delete":
            result = remove_workspace(scope, bound)
            if result.status != "complete" or result.removed_count != 4 or scope.exists():
                raise ValueError("bound host cleanup failed")
        facts.update(status="native_operation_verified", fixture_metadata_verified=True)
