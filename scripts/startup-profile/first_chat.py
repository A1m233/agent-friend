"""Time a configured, isolated Windows installation through durable input and model ingress."""

from __future__ import annotations

import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from first_chat_fixture import ChatFixture, journal_proof, seed_settings, summarize
from first_chat_migration import (
    WebViewListener,
    follow_restart,
    remove_transfer,
    require_restart_exit,
    restart_evidence,
    transfer_target,
    visible_window_count,
)
from first_chat_recovery import (
    BLOCKED,
    HEALTHY,
    check_observations,
    legacy_journal,
    observe_service,
)
from startup_evidence import ROOT, digest
from startup_journal import analyze

HERE = Path(__file__).resolve().parent
LIMIT = 360


def _scenarios(repeats: int, check_optimistic: bool) -> list[str]:
    modes = ["new"] + ["new", "restore"] * repeats
    if check_optimistic:
        modes.extend(["optimistic-restore", "optimistic-new"])
    return modes


class _PortOwnerMismatch(ValueError):
    pass


def _check_ports(
    ports: set[int], owner: Any = None, browser: WebViewListener | None = None
) -> set[int]:
    import psutil

    # WebView children may appear while the OS enumerates sockets.
    sockets = psutil.net_connections(kind="tcp")
    allowed = {owner.pid, *(p.pid for p in owner.children(recursive=True))} if owner else set()
    observed = set()
    for row in sockets:
        if row.status != psutil.CONN_LISTEN or row.laddr.port not in ports:
            continue
        if row.laddr.ip not in {"127.0.0.1", "::1"}:
            raise ValueError(f"probe port {row.laddr.port} has an unrelated listener")
        if browser and row.laddr.port == browser.port:
            if not row.pid or row.laddr.port in observed:
                raise ValueError("unconfirmed WebView listener")
            browser.verify(row.pid, owner.pid, row.pid in allowed)
        elif row.pid not in allowed:
            raise _PortOwnerMismatch(f"probe port {row.laddr.port} has an unrelated listener")
        observed.add(row.laddr.port)
    return observed


def _wait_for_webview(
    run: Any, ports: set[int], cdp: int, deadline: float, browser: WebViewListener | None = None
) -> None:
    # Only the observed WebView may be retained. Any service listener must
    # belong to the new shell before its browser can be used again.
    handoff = time.perf_counter() + 3
    while run.poll() is None and time.perf_counter() < deadline:
        try:
            if cdp in _check_ports(ports, run.process, browser):
                return
        except _PortOwnerMismatch:
            if time.perf_counter() >= handoff:
                raise
        time.sleep(0.1)
    raise RuntimeError("restarted shell did not expose its WebView")


def _wait_for_exit(
    run: Any, owner: Any, ports: set[int], sample: dict[str, Any], *, automatic: bool = False
) -> int:
    """Keep the original deadline. Record only ownership facts, never command lines."""
    import psutil

    started = time.monotonic()
    for point in (2, 4, 20, 40, 45) if automatic else (4, 20, 40, 45):
        try:
            code = run.wait(timeout=max(0, started + point - time.monotonic()))
            if code is None:
                raise RuntimeError("owned desktop exit code is unknown")
            return code
        except psutil.NoSuchProcess as error:
            raise RuntimeError("owned desktop exit code is unknown") from error
        except (subprocess.TimeoutExpired, psutil.TimeoutExpired) as error:
            if point == 45:
                raise RuntimeError("owned desktop did not exit within 45 seconds") from error
            observation: dict[str, Any] = {"seconds": point}
            sample["teardown"].setdefault("waiting", []).append(observation)
            try:
                if owner.is_running():
                    if automatic:
                        observation["visibleWindows"] = visible_window_count(owner.pid)
                        if observation["visibleWindows"]:
                            raise RuntimeError(
                                "previous shell is still visible during migration restart"
                            )
                    observation["threads"] = owner.num_threads()
                    observation["listeners"] = sorted(_check_ports(ports, owner))
                    observation["children"] = [
                        [p.pid, p.name()] for p in owner.children(recursive=True)
                    ]
            except psutil.Error:
                observation["changed"] = True
    raise AssertionError("missing exit observation")


def _wait_for_restart(
    run: Any, owner: Any, ports: set[int], record: dict[str, Any], journal: Path, build: str
) -> None:
    # This is an application-initiated exit. Do not pre-hide windows, send
    # WM_QUIT, or treat disappearance as a successful process exit.
    record["teardown"] = {"method": "app.restart", "pid": run.pid}
    record["stage"] = "original-exit"
    try:
        record["exitCode"] = _wait_for_exit(run, owner, ports, record, automatic=True)
    finally:
        record["lifecycle"] = restart_evidence(journal, run.pid, record["processSessionId"], build)
    record["stage"] = "exit-evidence"
    require_restart_exit(record)


def _clean_env(
    fixture: ChatFixture, cdp: int, refused_port: int, *, migration_data: Path | None = None
) -> dict[str, str]:
    from desktop_stress import clean_environment

    env = {
        k: v
        for k, v in clean_environment(dict(os.environ)).items()
        if not k.upper().startswith(
            ("CUSTOM_LLM_", "WEBVIEW2_", "LITELLM_", "OTEL_", "OPENROUTER_", "QQ_")
        )
        and k.upper() not in {"PYTHONPATH", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
    }
    env.update(
        {
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "HTTP_PROXY": f"http://127.0.0.1:{refused_port}",
            "HTTPS_PROXY": f"http://127.0.0.1:{refused_port}",
            "ALL_PROXY": f"http://127.0.0.1:{refused_port}",
            "AGENT_BRIDGE_IM_ENABLED": "false",
            "AGENT_BRIDGE_MEMORY_ENABLED": "false",
            fixture.credential_name: fixture.key,
            "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": (
                f"--remote-debugging-port={cdp} --remote-debugging-address=127.0.0.1"
            ),
        }
    )
    if migration_data is not None:
        # Migration needs both the local credential snapshot and the packaged
        # memory index. Normal first-chat samples continue to disable both.
        # The IM runtime starts a provider only for a stored credential.
        credentials = migration_data / "im_credentials"
        if (
            migration_data.resolve(strict=True) != migration_data
            or credentials.is_symlink()
            or credentials.is_junction()
            or (credentials.exists() and any(credentials.iterdir()))
        ):
            raise ValueError("migration requires an empty isolated IM credential store")
        env.update(
            AGENT_BRIDGE_IM_ENABLED="true",
            AGENT_BRIDGE_IM_CREDENTIALS_DIR=str(credentials),
            AGENT_BRIDGE_MEMORY_ENABLED="true",
        )
    return env


def _sample(
    sample: dict[str, Any],
    paths: dict[str, Path],
    build: str,
    fixture: ChatFixture,
    port: int,
    refused_port: int,
    artifacts: Path,
    previous_receipt: dict[str, Any] | None,
    *,
    check_migration: bool = False,
    check_services: bool = False,
) -> dict[str, Any] | None:
    import psutil
    from desktop_stress import native_teardown, wait_runtime_identity
    from install_contract import INSTALLER_SMOKE_PROFILE as profile
    from installer_smoke import _stop_exact_smoke_processes

    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind(("127.0.0.1", 0))
        cdp = probe.getsockname()[1]
    ports = {cdp, profile.bridge_port, profile.voice_port}
    _check_ports(ports)
    shell = paths["install"] / (profile.main_binary_name + ".exe")
    existing_sessions = {path.stem for path in (paths["data"] / "sessions").glob("*.jsonl")}
    scenario = sample["scenario"]
    recovery = scenario in (BLOCKED, HEALTHY)
    if (check_migration or check_services) and (scenario != HEALTHY or not previous_receipt):
        raise ValueError("recovery checks require a healthy restart with an existing receipt")
    listener = WebViewListener(cdp) if check_migration else None
    if listener:
        sample["browserOwners"] = listener.history
    restore = scenario in ("restore", "optimistic-restore")
    if restore and not previous_receipt:
        raise ValueError("missing original receipt for restore")
    target = previous_receipt["sessionId"] if restore and previous_receipt else None
    optimistic = scenario in ("optimistic-new", "optimistic-restore")
    env = _clean_env(
        fixture, cdp, refused_port, migration_data=paths["data"] if check_migration else None
    )
    fixture.prompt = "AF195 " + uuid4().hex
    first_call = len(fixture.calls)
    stamps: dict[str, float] = {}
    events: queue.Queue[tuple[float, dict[str, Any] | None]] = queue.Queue()
    receive: dict[str, Any] | None = None
    # The browser observer loads Playwright before starting the timed shell.
    with (
        (artifacts / "observer-errors.log").open("ab") as errors,
        subprocess.Popen(
            ["node", str(HERE / "first-chat.mjs")],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            creationflags=subprocess.CREATE_NO_WINDOW,
            bufsize=0,
        ) as browser,
    ):
        assert browser.stdout and browser.stdin

        def read_events() -> None:
            assert browser.stdout
            try:
                for line in browser.stdout:
                    observed = time.perf_counter()
                    event = json.loads(line)
                    events.put((observed, event))
            finally:
                events.put((time.perf_counter(), None))

        reader = threading.Thread(target=read_events, daemon=True)
        reader.start()
        run = None
        try:
            _, ready = events.get(timeout=30)
            if not ready or ready.get("event") != "observerReady":
                raise RuntimeError("browser observer could not start")
            start = time.perf_counter()
            run = subprocess.Popen(
                [str(shell)],
                cwd=shell.parent,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            owner = psutil.Process(run.pid)
            created = owner.create_time()
            if Path(owner.exe()).resolve() != shell.resolve():
                raise ValueError("unexpected shell image")
            identity = wait_runtime_identity(run, paths["logs"] / "tauri.log.runtime", build)
            sample["processSessionId"] = identity["processSessionId"]
            deadline = start + LIMIT * (3 if check_migration else 1)
            while True:
                if run.poll() is not None or time.perf_counter() > deadline:
                    raise RuntimeError("isolated shell did not expose its WebView")
                if cdp in _check_ports(ports, owner, listener):
                    with socket.socket() as ping:
                        ping.settimeout(0.1)
                        if ping.connect_ex(("127.0.0.1", cdp)) == 0:
                            break
                time.sleep(0.05)
            transfer = None
            if check_migration:
                if paths["logs"].parent != paths["local"] / profile.log_namespace:
                    raise ValueError("unexpected migration namespace")
                transfer = transfer_target(paths["logs"].parent)
                sample["migration"] = []
            config = dict(
                checkServices=check_services,
                cdp=cdp,
                processSessionId=sample["processSessionId"],
                transferTarget=str(transfer) if transfer else None,
                voiceScreenshot=str(artifacts / "voice-idle.png") if check_migration else None,
                bridgePort=profile.bridge_port,
                voicePort=profile.voice_port,
                prompt=fixture.prompt,
                target=target,
                previousReceipt=previous_receipt,
                scenario=scenario,
                reference=fixture.reference,
                modelBase=f"http://127.0.0.1:{port}/v1",
                recoveryOperation=sample.get("operationId"),
                screenshot=str(artifacts / f"{scenario}.png") if optimistic or recovery else None,
                petScreenshot=str(artifacts / "pet-avatar.png")
                if scenario == "optimistic-new"
                else None,
            )
            browser.stdin.write((json.dumps(config) + "\n").encode())
            if not check_migration and not check_services:
                browser.stdin.close()
            current_host = sample["processSessionId"]
            interruptions: list[dict[str, Any]] = []
            if check_services:
                sample["serviceRecovery"] = interruptions
            while True:
                observed, event = events.get(timeout=max(0.01, deadline - time.perf_counter()))
                if event is None:
                    break
                name = event["event"]
                stamps.setdefault(name, observed)
                sample["elapsedMs"][name] = round((stamps[name] - start) * 1000, 2)
                if name == "durableReceipt":
                    receive = event["receipt"]
                    sample["receipt"] = receive
                if name == "sendAction":
                    sample["editorMatches"] = event["editorMatches"]
                if name in ("initialReceiptRead", "terminalReceiptRead"):
                    sample.setdefault("receiptReadStatus", {})[name] = event["status"]
                    if event["status"] != 200:
                        print(f"first-chat {name}: HTTP {event['status']}", flush=True)
                if name == "petObservation":
                    sample["petObservation"] = event["avatar"]
                if name == "recoveryObservation":
                    listeners = _check_ports(ports, owner) - {cdp}
                    event["servicePorts"] = sorted(listeners)
                    sample.setdefault("observations", []).append(event)
                    if scenario == BLOCKED and listeners:
                        raise ValueError("unexpected business listener during blocked recovery")
                if name in ("interruptService", "serviceRecovered"):
                    if (
                        not check_services
                        or event["hostId"] != sample["processSessionId"]
                        or current_host != sample["processSessionId"]
                        or sample.get("migration")
                        or not sample.get("observations")
                    ):
                        raise ValueError("service check outside the original healthy shell")
                    key = event["service"]
                    service_port = {"voice": profile.voice_port, "bridge": profile.bridge_port}[key]
                    observe_service(
                        owner, paths["install"], build, service_port, interruptions, event
                    )
                    if name == "interruptService":
                        browser.stdin.write(b'{"exited":true}\n')
                    elif key == "bridge" and not check_migration:
                        browser.stdin.close()
                if name == "migrationStaged":
                    if not transfer or sample["migration"]:
                        raise ValueError("unexpected export")
                    remove_transfer(transfer)
                    transfer = None
                    browser.stdin.write(b'{"removed":true}\n')
                if name == "voiceIdle":
                    if not check_migration or event["hostId"] != current_host:
                        raise ValueError("unexpected voice window during idle check")
                    sample["voiceIdle"] = {
                        **event,
                        "screenshot": "voice-idle.png",
                        "servicePorts": sorted(_check_ports(ports, owner) - {cdp}),
                    }
                if name == "migrationCommit":
                    if not check_migration or transfer or len(sample["migration"]) >= 2:
                        raise ValueError("unexpected migration commit")
                    print(f"first-chat {event['source']} committed, checking restart", flush=True)
                    record = {**event, "processSessionId": current_host}
                    sample["migration"].append(record)
                    journal = paths["logs"] / "tauri.log.runtime"
                    _wait_for_restart(run, owner, ports - {cdp}, record, journal, build)
                    record["stage"] = "restart-identity"
                    run, session = follow_restart(owner, shell, journal, build)
                    if session in (current_host, sample["processSessionId"]):
                        raise ValueError("restart reused a process session")
                    current_host = session
                    owner = run.process
                    created = owner.create_time()
                    record.update(
                        stage="restart-webview", restartedHost=session, restartedPid=run.pid
                    )
                    _wait_for_webview(run, ports, cdp, deadline, listener)
                    record["stage"] = "restart-result"
                    browser.stdin.write((json.dumps({"hostId": session}) + "\n").encode())
                    if len(sample["migration"]) == 2:
                        browser.stdin.close()
                if name == "migrationVerified":
                    if (
                        not sample.get("migration")
                        or event["hostId"] != current_host
                        or sample["migration"][-1]["source"] != event["source"]
                        or profile.bridge_port not in _check_ports(ports, owner, listener)
                    ):
                        raise ValueError("unexpected post-migration host")
                    sample["migration"][-1]["verified"] = event
                    sample["migration"][-1]["stage"] = "verified"
                if name == "finished":
                    sample["transport"] = {k: event[k] for k in ("submits", "checks")}
            if browser.wait(timeout=10) or "finished" not in stamps:
                raise RuntimeError(
                    f"{sample['scenario']} browser probe failed; see observer-errors.log"
                )
            listeners = _check_ports(ports, owner, listener) - {cdp}
            if scenario == BLOCKED and listeners:
                raise ValueError("business service started after blocked recheck")
            if scenario != BLOCKED and profile.bridge_port not in listeners:
                raise ValueError("completed sample without an owned Bridge listener")
            sample["teardown"] = native_teardown(run.pid, shell, created)
            sample["exitCode"] = _wait_for_exit(run, owner, ports - {cdp}, sample)
            # An exit code of zero can also follow forced cleanup. Count only
            # the warning in this isolated install's current log; keep no log text.
            shell_log = paths["logs"] / "tauri.log"
            sample["teardown"]["forcedStopsInShellLog"] = (
                shell_log.read_bytes().count(b"required forced termination after shutdown timeout")
                if shell_log.is_file()
                else None
            )
            if sample["exitCode"] != 0:
                raise ValueError("isolated shell exited abnormally")
            calls = fixture.calls[first_call:]
            selection = [t for kind, t in calls if kind == "chat"]
            sample["localModel"] = {
                "mainRequests": len(selection),
                "auxiliaryRequests": len(calls) - len(selection),
            }
            logs = list(paths["logs"].glob("tauri.log.runtime*"))
            sample["startup"] = analyze(logs, identity["processSessionId"])
            if scenario != BLOCKED and not any(
                phase["phase"] == "service-readiness"
                and phase["context"].get("service") == "bridge"
                and phase.get("finish", {}).get("status") == "ok"
                for phase in sample["startup"]["phases"]
            ):
                raise ValueError("missing verified Bridge readiness for the owned process")
            if recovery:
                check_observations(sample)
                if check_services and [r.get("restored") for r in interruptions] != [
                    "voice",
                    "bridge",
                ]:
                    raise ValueError("both service recoveries must be confirmed")
                if check_migration:
                    verified = [m.get("verified", {}).get("source") for m in sample["migration"]]
                    if verified != ["package", "backup"] or not sample.get("voiceIdle"):
                        raise ValueError("missing migration verification")
                sample["screenshot"] = f"{scenario}.png"
                sample["ok"] = True
                return previous_receipt
            if not receive or len(selection) != 1 or sample["transport"]["submits"] != 1:
                raise ValueError("expected one confirmed input and one corresponding model request")
            if restore and receive["sessionId"] != target:
                raise ValueError("restore did not reach the original conversation")
            if not restore and receive["sessionId"] in existing_sessions:
                raise ValueError("explicit new conversation reused an existing session")
            if optimistic:
                if not stamps["pendingBubble"] < stamps["inputPost"]:
                    raise ValueError("expected an optimistic bubble before submission")
                sample["optimisticScreenshot"] = f"{scenario}.png"
            t = selection[0]
            sample["elapsedMs"].update(
                modelRequest=round((t - start) * 1000, 2),
                sendToReceipt=round((stamps["durableReceipt"] - stamps["sendAction"]) * 1000, 2),
                attemptToModel=round((t - stamps["firstSendAttempt"]) * 1000, 2),
            )
            proof = journal_proof(paths["data"], fixture.prompt, receive)
            sample["persistence"] = proof
            if any(count != 1 for count in proof.values()):
                raise ValueError("durable input, application or execution count differs")
            sample["ok"] = True
            return receive
        except queue.Empty as error:
            raise RuntimeError("browser observation timed out") from error
        finally:
            if browser.poll() is None:
                browser.kill()
                browser.wait(timeout=15)
            if run is not None:
                _stop_exact_smoke_processes(paths["install"])
            reader.join(5)


def collect(
    installer: Path,
    artifacts: Path,
    repeats: int,
    check_optimistic: bool,
    report: dict[str, Any],
    candidate_worktree: Path | None = None,
    state_dir: Path | None = None,
    *,
    check_recovery: bool = False,
    check_migration: bool = False,
    check_services: bool = False,
) -> None:
    if os.name != "nt":
        raise ValueError("first-chat requires an interactive Windows desktop")
    sys.path[:0] = [
        str(ROOT / "scripts/package"),
        str(ROOT / "scripts/tauri-runtime-regression"),
        str(ROOT / "scripts/_lib"),
    ]
    from build_storage.locks import lock
    from paths import resolve_package_roots
    from storage_governance import package_guard

    roots = resolve_package_roots(
        (candidate_worktree or ROOT).resolve(strict=True), state_dir=state_dir
    )
    with package_guard(roots, lock):
        _collect_locked(
            installer,
            artifacts,
            repeats,
            check_optimistic,
            report,
            roots,
            check_recovery,
            check_migration,
            check_services,
        )


def _collect_locked(
    installer: Path,
    artifacts: Path,
    repeats: int,
    check_optimistic: bool,
    report: dict[str, Any],
    roots: Any,
    check_recovery: bool = False,
    check_migration: bool = False,
    check_services: bool = False,
) -> None:
    from desktop_stress import candidate_guard
    from install_contract import INSTALLER_SMOKE_PROFILE, validate_profile_isolation
    from installer_smoke import (
        _exact_smoke_processes,
        _read_registered_install,
        _run_installer,
        _smoke_disk_preflight,
        _windows_paths,
        cleanup_smoke_state,
    )
    from paths import create_build_paths
    from releases import validate_release_directory
    from runtime_config.credentials import ALL_CREDENTIAL_NAMES
    from runtime_config.sources import KeyringSource
    from windows_shell_paths import verify_smoke_environment
    from workspace_gc import PACKAGE_MIN_FREE_BYTES

    verify_smoke_environment()
    validate_profile_isolation()
    installer = installer.resolve(strict=True)
    manifest = validate_release_directory(installer.parent, formal=False)
    build = manifest["build_id"]
    candidate_guard(manifest, installer, build)
    paths = _windows_paths()
    if check_recovery or check_migration or check_services:
        profile = INSTALLER_SMOKE_PROFILE
        if (
            paths["data"] != paths["roaming"] / profile.data_namespace
            or paths["settings"] != paths["roaming"] / profile.settings_namespace
            or paths["logs"].parent != paths["local"] / profile.log_namespace
        ):
            raise ValueError("unexpected installer-smoke namespace")
    owned_names = ("install", "settings", "data", "move_parent", "long_move_parent")
    cleanup_paths = [paths[key] for key in owned_names] + [paths["logs"].parent]
    artifacts = artifacts.resolve()
    if any(path.exists() or artifacts.is_relative_to(path) for path in cleanup_paths):
        raise ValueError("isolated namespace is in use or overlaps output")
    if _exact_smoke_processes(paths["install"]):
        raise ValueError("existing isolated shell")
    try:
        _read_registered_install()
    except FileNotFoundError:
        pass
    else:
        raise ValueError("existing isolated registration")
    keyring = KeyringSource(service_name=INSTALLER_SMOKE_PROFILE.keyring_service)
    if any(keyring.status(name).configured for name in ALL_CREDENTIAL_NAMES):
        raise ValueError("existing credentials in the installer-smoke namespace")
    _check_ports({INSTALLER_SMOKE_PROFILE.bridge_port, INSTALLER_SMOKE_PROFILE.voice_port})
    available = shutil.disk_usage(paths["local"]).free
    staging = create_build_paths(roots, build_id=build)
    if staging.runtime_stage.is_dir() and staging.payload_stage.is_dir():
        disk = _smoke_disk_preflight(
            baseline_runtime=staging.runtime_stage,
            candidate_payload=staging.payload_stage,
            installer=installer,
            available_bytes=available,
        )
    elif available >= PACKAGE_MIN_FREE_BYTES:
        disk = {"availableBytes": available, "requiredBytes": PACKAGE_MIN_FREE_BYTES}
    else:
        raise ValueError("insufficient disk headroom for isolated installation")
    artifacts.mkdir(parents=True, exist_ok=False)
    samples: list[dict[str, Any]] = []
    report.update(
        candidate=manifest,
        installerSha256=digest(installer),
        samples=samples,
        disk=disk,
        clock="Python perf_counter: launch, browser observations received via pipe, model ingress",
        configuration="custom loopback model, synthetic settings and prior permission deferral, IM and memory disabled",
        limitations=[
            "first launch and warm OS caches reported separately; no cache eviction",
            "document visibility and editable controls observed through owned WebView",
            "child startup phases use the shell's own clock; sampling affects short intervals",
        ],
    )
    fixture = ChatFixture()
    try:
        installed = _run_installer(installer)
        if installed.returncode:
            raise ValueError(f"isolated installer failed with {installed.returncode}")
        receipt = json.loads((paths["install"] / "active-install.json").read_bytes())
        if receipt["buildId"] != build or receipt["profileId"] != "installer-smoke":
            raise ValueError("unexpected installed receipt")
        with fixture.service() as port, socket.socket() as refusal:
            # No listener on this reserved loopback port. HTTP clients using the
            # process proxy cannot accidentally reach an external real provider.
            refusal.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            refusal.bind(("127.0.0.1", 0))
            refused_port = refusal.getsockname()[1]
            seed_settings(paths["settings"], fixture, port)
            previous = None
            # A configured first launch is reported separately from N ordinary
            # restarts for each target. Controlled observations run separately.
            modes = _scenarios(repeats, check_optimistic)
            for index, mode in enumerate(modes):
                sample = {
                    "scenario": mode,
                    "index": index + 1,
                    "firstLaunchAfterInstall": index == 0,
                    "elapsedMs": {},
                    "ok": False,
                }
                samples.append(sample)
                print(f"first-chat {build} {index + 1}/{len(modes)} {mode}", flush=True)
                previous = _sample(
                    sample,
                    paths,
                    build,
                    fixture,
                    port,
                    refused_port,
                    artifacts,
                    previous,
                )
                print(f"first-chat sample {index + 1}: {sample['elapsedMs']}", flush=True)
            if check_recovery or check_migration or check_services:
                report["recovery"] = []
                if check_migration:
                    report["configuration"] += (
                        " for timing and blocked checks; migration alone enables the packaged "
                        "memory index and isolated empty IM store, without provider credentials"
                    )

                def ensure_idle() -> None:
                    if _exact_smoke_processes(paths["install"]):
                        raise ValueError("isolated process is still running")
                    _check_ports(
                        {INSTALLER_SMOKE_PROFILE.bridge_port, INSTALLER_SMOKE_PROFILE.voice_port}
                    )

                def observe(mode: str, operation: str | None = None) -> None:
                    print(f"first-chat {build} {mode}", flush=True)
                    extra = dict(scenario=mode, operationId=operation, elapsedMs={}, ok=False)
                    report["recovery"].append(extra)
                    _sample(
                        extra,
                        paths,
                        build,
                        fixture,
                        port,
                        refused_port,
                        artifacts,
                        previous,
                        check_migration=check_migration and mode == HEALTHY,
                        check_services=check_services and mode == HEALTHY,
                    )

                with legacy_journal(paths["data"], ensure_idle) as operation:
                    observe(BLOCKED, operation)
                observe(HEALTHY)
        report["ok"] = all(s["ok"] for s in [*samples, *report.get("recovery", [])])
    finally:
        report["summary"] = summarize(samples)
        try:
            for path in paths["logs"].glob("tauri.log.runtime*"):
                shutil.copy2(path, artifacts / path.name)
        finally:
            cleanup_smoke_state()
