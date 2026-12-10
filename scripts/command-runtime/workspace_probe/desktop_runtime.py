"""Bind one installed GUI and its loopback endpoints to a live, owned process."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from lifecycle_probe.windows_job import ProbeJob

from .desktop_provider import TITLE
from .identity_guard import _Consumers
from .worker import require

STARTUP_LIMIT = 300


class DesktopFailure(RuntimeError):
    def __init__(self, primary: Exception, cleanup: dict[str, Any]):
        super().__init__(str(primary))
        self.primary = primary
        self.cleanup = cleanup


def _get(port: int, path: str) -> Any:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path)
        reply = conn.getresponse()
        raw = reply.read(1_000_001)
        require(reply.status == 200 and len(raw) <= 1_000_000, "unexpected loopback response")
        return json.loads(raw)
    finally:
        conn.close()


def catalog_model(catalog: dict[str, Any], model: str) -> str:
    matches = [
        m["id"]
        for p in catalog["providers"]
        if p["id"] == "custom"
        for m in p["models"]
        if m["label"] == f"{TITLE} · {model}"
    ]
    require(
        len(matches) == 1 and re.fullmatch(r"custom/[0-9a-f-]{36}/[0-9a-f-]{36}", matches[0]),
        "save exactly one matching loopback connection in the GUI",
    )
    return matches[0]


def chat_present(pages: list[dict[str, Any]], port: int) -> bool:
    count = 0
    for page in pages:
        url = urlsplit(page.get("url", ""))
        if page.get("type") != "page" or url.path != "/chat.html":
            continue
        ws = urlsplit(page["webSocketDebuggerUrl"])
        require(
            (url.scheme, url.hostname)
            in {("https", "tauri.localhost"), ("http", "tauri.localhost"), ("tauri", "localhost")}
            and ws.scheme == "ws"
            and ws.port == port
            and ws.hostname in {"127.0.0.1", "::1", "localhost"},
            "unexpected WebView origin",
        )
        count += 1
    require(count <= 1, "ambiguous chat target")
    return count == 1


def owned_ports(rows: list[Any], owners: set[int], ports: set[int]) -> set[int]:
    observed = set()
    for row in rows:
        if row.status == "LISTEN" and row.laddr.port in ports:
            require(
                row.pid in owners and row.laddr.ip in {"127.0.0.1", "::1"},
                "foreign or non-loopback listener",
            )
            observed.add(row.laddr.port)
    return observed


class Desktop:
    def __init__(self, image: Path, paths: dict[str, Path], build: str):
        from admin_probe.bootstrap import PROFILE, REPO

        sys.path.insert(0, str(REPO / "scripts" / "tauri-runtime-regression"))
        import desktop_stress

        self.stress = desktop_stress
        self.profile = PROFILE
        self.image = image
        self.build = build
        self.journal = paths["logs"] / "tauri.log.runtime"
        self.consumers = _Consumers(image.parent, paths["data"])
        self.shell: subprocess.Popen[bytes] | None = None
        self.job: ProbeJob | None = None
        self.assigned = False
        self.session: str | None = None
        self.cdp = 0
        self.created = 0.0

    def _ports(self) -> set[int]:
        import psutil

        require(self.shell is not None and self.shell.poll() is None, "owned GUI is not running")
        owner = psutil.Process(self.shell.pid)
        require(
            owner.create_time() == self.created
            and owner.ppid() == os.getpid()
            and Path(owner.exe()).resolve() == self.image,
            "desktop owner changed",
        )
        children = owner.children(recursive=True)
        self.consumers.observed.update([owner, *children])
        return owned_ports(
            psutil.net_connections(kind="tcp"),
            {owner.pid, *(p.pid for p in children)},
            {self.cdp, self.profile.bridge_port, self.profile.voice_port},
        )

    def status(self) -> dict[str, Any]:
        ports = self._ports()
        require(self.session and self.cdp in ports and self.shell, "CDP is not owned")
        return {
            "pid": self.shell.pid,
            "processSessionId": self.session,
            "build": self.build,
            "cdp": f"http://127.0.0.1:{self.cdp}",
            "ports": sorted(ports),
            "chat": chat_present(_get(self.cdp, "/json/list"), self.cdp),
        }

    def model(self, model: str) -> str:
        require(self.bridge_ready(), "candidate Bridge is not ready")
        return catalog_model(_get(self.profile.bridge_port, "/v1/models/catalog"), model)

    def bridge_ready(self) -> bool:
        ports = self._ports()
        return bool(self.session and self.cdp in ports and self.profile.bridge_port in ports)

    def launch(self) -> dict[str, Any]:
        require(self.job is None, "previous desktop job is still owned")
        with self.cleanup_on_failure():
            return self._launch()

    def _start_shell(self, env: dict[str, str]) -> None:
        import psutil

        self.shell = None
        self.assigned = False
        self.job = ProbeJob("Local\\AF191-Desktop-" + uuid4().hex)
        # The shell cannot spawn WebViews or services before joining our Job.
        self.shell = subprocess.Popen(
            [str(self.image)],
            cwd=self.image.parent,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=0x00000004,  # CREATE_SUSPENDED
        )
        if not self.job.kernel.AssignProcessToJobObject(self.job.handle, int(self.shell._handle)):
            import ctypes

            raise ctypes.WinError(ctypes.get_last_error())
        self.assigned = True
        owner = psutil.Process(self.shell.pid)
        self.created = owner.create_time()
        owner.resume()

    def _launch(self) -> dict[str, Any]:
        require(not self.consumers.busy(), "installer-smoke consumers already active")
        env = self.stress.clean_environment(dict(os.environ))
        env = {k: v for k, v in env.items() if not k.upper().startswith("WEBVIEW2_")}
        env["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", 0))
            self.cdp = probe.getsockname()[1]
        require(
            self.cdp not in {self.profile.bridge_port, self.profile.voice_port}, "reserved port"
        )
        env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
            f"--remote-debugging-port={self.cdp} --remote-debugging-address=127.0.0.1"
        )
        deadline = time.monotonic() + STARTUP_LIMIT
        self._start_shell(env)
        assert self.shell is not None
        row = self.stress.wait_runtime_identity(self.shell, self.journal, self.build)
        require(
            row["details"]["instanceDomain"] == self.profile.instance_domain
            and datetime.fromisoformat(row["recordedAt"]).timestamp() >= self.created
            and row["processSessionId"]
            and row["processSessionId"] != self.session,
            "unexpected running candidate identity",
        )
        self.session = row["processSessionId"]
        return self._wait_for_cdp(deadline)

    def _wait_for_cdp(self, deadline: float) -> dict[str, Any]:
        assert self.shell is not None and self.session
        cdp_deadline = time.monotonic() + 60
        verifying = False
        offset = 0
        while time.monotonic() < deadline:
            # Consume only this launch's startup events. Payload verification precedes
            # WebView creation and may take minutes on a cold install.
            with self.journal.open("rb") as stream:
                if stream.seek(0, os.SEEK_END) < offset:
                    offset = 0
                stream.seek(offset)
                for line in stream:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        if not line.endswith(b"\n"):
                            break
                        offset += len(line)
                        continue
                    offset += len(line)
                    if not isinstance(event, dict) or (
                        event.get("processId") != self.shell.pid
                        or event.get("processSessionId") != self.session
                        or event.get("source") != "startup"
                        or (event.get("details") or {}).get("phase") != "payload-verification"
                    ):
                        continue
                    if event.get("kind") == "phase-started":
                        verifying = True
                    elif event.get("kind") == "phase-finished":
                        require(
                            event["details"].get("status") == "ok", "payload verification failed"
                        )
                        verifying = False
                        cdp_deadline = time.monotonic() + 60
            if self.cdp in self._ports() and not verifying:
                try:
                    return self.status()
                except OSError:
                    pass
            if not verifying and time.monotonic() >= cdp_deadline:
                break
            time.sleep(0.4)
        if verifying:
            raise RuntimeError("payload verification exceeded desktop startup deadline")
        raise RuntimeError("owned CDP did not become ready")

    @contextmanager
    def cleanup_on_failure(self):
        try:
            yield
        except DesktopFailure:
            raise
        except Exception as primary:
            if self.job is None:
                raise DesktopFailure(primary, {"method": "no owned job"}) from primary
            proof: dict[str, Any] = {"method": "owned job", "remaining": None}
            try:
                if self.shell is not None and not self.assigned:
                    # Assignment failed while our exact Popen handle was suspended.
                    self.shell.kill()
                proof["remaining"] = self.job.terminate_and_wait()
                if self.shell is not None:
                    self.shell.wait(timeout=5)
            except Exception as cleanup:
                proof["errorType"] = type(cleanup).__name__
                proof["winerror"] = getattr(cleanup, "winerror", None)
            finally:
                self._release_job()  # KILL_ON_JOB_CLOSE even on failed accounting.
            raise DesktopFailure(primary, proof) from primary

    def _release_job(self) -> None:
        assert self.job is not None
        self.job.close()
        self.job = None
        self.assigned = False

    def close(self) -> dict[str, Any]:
        with self.cleanup_on_failure():
            return self._close()

    def _close(self) -> dict[str, Any]:
        proof = {"method": "already exited"}
        if self.shell is not None and self.shell.poll() is None:
            proof = self.stress.native_teardown(self.shell.pid, self.image, self.created)
            self.shell.wait(timeout=30)
        until = time.monotonic() + 45
        while self.consumers.busy() or (self.job is not None and self.job.active()):
            require(time.monotonic() < until, "installer-smoke descendants remain")
            time.sleep(0.5)
        if self.job is not None:
            self._release_job()
        return proof
