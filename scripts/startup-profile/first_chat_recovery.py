"""Additional installer-smoke observations, separate from first-chat measurements."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

BLOCKED = "legacy-recovery"
HEALTHY = "recovery-healthy"


def owned_listener(owner: Any, install: Path, build: str, service: str, port: int) -> Any:
    """Only the exact idle service of this fresh installer-smoke shell may be interrupted."""
    import psutil

    receipt = json.loads((install / "active-install.json").read_bytes())
    launcher = install / "packages" / build / "runtime/python/agent-friend-runtime.exe"
    if (
        receipt["profileId"] != "installer-smoke"
        or receipt["buildId"] != build
        or Path(receipt["payloadRelativePath"]) != Path("packages") / build
        or launcher.resolve(strict=True) != launcher
        or not launcher.is_relative_to(install)
        or service not in ("bridge", "voice")
        or not owner.is_running()
    ):
        raise ValueError("cannot confirm the isolated runtime")
    listeners = [
        row
        for row in psutil.net_connections(kind="tcp")
        if row.status == psutil.CONN_LISTEN and row.laddr.port == port
    ]
    if len(listeners) != 1 or listeners[0].laddr.ip != "127.0.0.1" or not listeners[0].pid:
        raise ValueError("expected one isolated listener")
    child = psutil.Process(listeners[0].pid)
    if (
        child.ppid() != owner.pid
        or child.create_time() < owner.create_time()
        or Path(child.exe()).resolve(strict=True) != launcher
        or child.cmdline()[1:] != [service, "--config-mode", "desktop"]
        or not owner.is_running()
        or not child.is_running()
    ):
        raise ValueError("unexpected isolated service owner")
    return child


def _active_dependents(child: Any) -> bool:
    import psutil

    for dependent in child.children():
        # CREATE_NO_WINDOW still has a system console host. Leave that host
        # alone; only the supervisor may decide when the entire job is empty.
        try:
            console = Path(os.environ["SYSTEMROOT"]) / "System32/conhost.exe"
            if Path(dependent.exe()).resolve(strict=True) != console.resolve(strict=True):
                return True
        except psutil.NoSuchProcess:
            continue
    return False


def observe_service(
    owner: Any,
    install: Path,
    build: str,
    port: int,
    records: list[dict[str, Any]],
    event: dict[str, Any],
) -> None:
    service = event["service"]
    child = owned_listener(owner, install, build, service, port)
    if event["event"] == "interruptService":
        if [r.get("restored") for r in records] != ([] if service == "voice" else ["voice"]):
            raise ValueError("unexpected service interruption")
        # The managed Python readiness check may still be finishing a short
        # probe. Never interrupt a parent with a live dependent process.
        deadline = time.monotonic() + 10
        while _active_dependents(child):
            if time.monotonic() >= deadline:
                raise ValueError(f"active {service} subprocess")
            time.sleep(0.2)
        if owned_listener(owner, install, build, service, port) != child:
            raise ValueError("isolated service changed before interruption")
        records.append({"originalPid": child.pid, "original": event})
        print(f"first-chat interrupting owned idle {service}", flush=True)
        child.terminate()
        child.wait(timeout=10)
        return

    if (
        not records
        or "restored" in records[-1]
        or records[-1]["original"]["service"] != service
        or child.pid == records[-1]["originalPid"]
    ):
        raise ValueError("unconfirmed service replacement")
    records[-1].update(restored=service, replacementPid=child.pid, replacement=event)


@contextmanager
def legacy_journal(data: Path, ensure_idle: Callable[[], None]) -> Iterator[str]:
    """Only withdraw this exact synthetic operation between two owned shell launches."""
    ensure_idle()
    work = data / "migration"
    backup = data / "migration-backups"
    if data.resolve(strict=True) != data or data.is_junction() or data.is_symlink():
        raise ValueError("unexpected recovery data root")
    for directory in (work, backup):
        if (
            directory.is_symlink()
            or directory.is_junction()
            or (directory.exists() and any(directory.iterdir()))
        ):
            raise ValueError("expected empty isolated migration namespace")
    created = not work.exists()
    work.mkdir(exist_ok=True)
    op = work / f"{time.time_ns() // 1_000_000}-{uuid4().hex[:16]}"
    op.mkdir()
    journal = op / "journal.json"
    content = json.dumps(
        {"schemaVersion": 1, "phase": "filesSwapping", "updatedAt": datetime.now(UTC).isoformat()}
    ).encode()
    with journal.open("xb") as target:
        target.write(content)
    identity = journal.stat()
    yield op.name
    # The runner's final namespace cleanup handles probe failures. Never proceed
    # to the healthy launch after an uncertain shutdown or a changed operation.
    ensure_idle()
    if (
        journal.resolve(strict=True) != journal
        or journal.is_symlink()
        or not os.path.samestat(identity, journal.stat())
        or journal.read_bytes() != content
        or list(op.iterdir()) != [journal]
        or list(work.iterdir()) != [op]
    ):
        raise ValueError("recovery fixture changed during the blocked launch")
    journal.unlink()
    op.rmdir()
    if created:
        work.rmdir()


def check_observations(sample: dict[str, Any]) -> None:
    blocked = sample["scenario"] == BLOCKED
    steps = ["blocked", "rechecked"] if blocked else ["settings"]
    if [item["step"] for item in sample.get("observations", [])] != steps:
        raise ValueError("incomplete recovery observations")
    if sample["transport"] != {"submits": 0, "checks": 0} or sample["localModel"]["mainRequests"]:
        raise ValueError("unexpected submission during recovery probe")
    if blocked:
        startup = sample["startup"]
        if (
            sample["localModel"]["auxiliaryRequests"]
            or not startup["ok"]
            or not startup["phases"]
            or any(p["phase"].startswith("service-") for p in startup["phases"])
        ):
            raise ValueError("cannot confirm service isolation during legacy recovery")
