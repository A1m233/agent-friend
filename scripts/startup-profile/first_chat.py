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
from startup_evidence import ROOT, digest
from startup_journal import analyze

HERE = Path(__file__).resolve().parent
LIMIT = 360


def _scenarios(repeats: int, check_optimistic: bool) -> list[str]:
    modes = ["new"] + ["new", "restore"] * repeats
    if check_optimistic:
        modes.extend(["optimistic-restore", "optimistic-new"])
    return modes


def _check_ports(ports: set[int], owner: Any = None) -> set[int]:
    import psutil

    allowed = {owner.pid, *(p.pid for p in owner.children(recursive=True))} if owner else set()
    observed = set()
    for row in psutil.net_connections(kind="tcp"):
        if row.status != psutil.CONN_LISTEN or row.laddr.port not in ports:
            continue
        if row.pid not in allowed or row.laddr.ip not in {"127.0.0.1", "::1"}:
            raise ValueError(f"probe port {row.laddr.port} has an unrelated listener")
        observed.add(row.laddr.port)
    return observed


def _clean_env(fixture: ChatFixture, cdp: int, refused_port: int) -> dict[str, str]:
    from desktop_stress import clean_environment

    env = {
        k: v
        for k, v in clean_environment(dict(os.environ)).items()
        if not k.upper().startswith(
            ("CUSTOM_LLM_", "WEBVIEW2_", "LITELLM_", "OTEL_", "OPENROUTER_")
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
) -> dict[str, Any]:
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
    restore = scenario in ("restore", "optimistic-restore")
    if restore and not previous_receipt:
        raise ValueError("missing original receipt for restore")
    target = previous_receipt["sessionId"] if restore and previous_receipt else None
    optimistic = scenario in ("optimistic-new", "optimistic-restore")
    env = _clean_env(fixture, cdp, refused_port)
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
            deadline = start + LIMIT
            while True:
                if run.poll() is not None or time.perf_counter() > deadline:
                    raise RuntimeError("isolated shell did not expose its WebView")
                with socket.socket() as ping:
                    ping.settimeout(0.1)
                    available = ping.connect_ex(("127.0.0.1", cdp)) == 0
                if available and cdp in _check_ports(ports, owner):
                    break
                time.sleep(0.05)
            config = dict(
                cdp=cdp,
                bridgePort=profile.bridge_port,
                voicePort=profile.voice_port,
                prompt=fixture.prompt,
                target=target,
                previousReceipt=previous_receipt,
                scenario=scenario,
                reference=fixture.reference,
                modelBase=f"http://127.0.0.1:{port}/v1",
                screenshot=str(artifacts / f"{scenario}.png") if optimistic else None,
                petScreenshot=str(artifacts / "pet-avatar.png")
                if scenario == "optimistic-new"
                else None,
            )
            browser.stdin.write((json.dumps(config) + "\n").encode())
            browser.stdin.close()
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
                if name == "finished":
                    sample["transport"] = {k: event[k] for k in ("submits", "checks")}
            if browser.wait(timeout=10) or "finished" not in stamps:
                raise RuntimeError(
                    f"{sample['scenario']} browser probe failed; see observer-errors.log"
                )
            if profile.bridge_port not in _check_ports(ports, owner):
                raise ValueError("completed sample without an owned Bridge listener")
            sample["teardown"] = native_teardown(run.pid, shell, created)
            sample["exitCode"] = run.wait(timeout=45)
            if sample["exitCode"] != 0:
                raise ValueError("isolated shell exited abnormally")
            calls = fixture.calls[first_call:]
            selection = [t for kind, t in calls if kind == "chat"]
            sample["localModel"] = {
                "mainRequests": len(selection),
                "auxiliaryRequests": len(calls) - len(selection),
            }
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
            logs = list(paths["logs"].glob("tauri.log.runtime*"))
            sample["startup"] = analyze(logs, identity["processSessionId"])
            if not any(
                phase["phase"] == "service-readiness"
                and phase["context"].get("service") == "bridge"
                and phase.get("finish", {}).get("status") == "ok"
                for phase in sample["startup"]["phases"]
            ):
                raise ValueError("missing verified Bridge readiness for the owned process")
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
        _collect_locked(installer, artifacts, repeats, check_optimistic, report, roots)


def _collect_locked(
    installer: Path,
    artifacts: Path,
    repeats: int,
    check_optimistic: bool,
    report: dict[str, Any],
    roots: Any,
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
        report["ok"] = all(s["ok"] for s in samples)
    finally:
        report["summary"] = summarize(samples)
        try:
            for path in paths["logs"].glob("tauri.log.runtime*"):
                shutil.copy2(path, artifacts / path.name)
        finally:
            cleanup_smoke_state()
