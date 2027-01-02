"""Synchronous, single-window MCP client for the pinned Windows Cua driver."""

from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, Self, cast

from ..command_runtime.lifecycle.process import OwnedWindowsProcess
from .vendor import DRIVER_VERSION

_OBSERVE = "get_window_state"
_ACTIVATE = "bring_to_front"
_INPUTS = frozenset({"click", "type_text", "press_key", "drag", "scroll"})
_DRIVER_TOOLS = _INPUTS | {_OBSERVE, _ACTIVATE}
_MAX_FRAME = 32 * 1024 * 1024
_TIMEOUT_SECONDS = 20.0


class DriverError(RuntimeError):
    """Only short, stable codes cross this boundary. A failed input may have landed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class DriverRefusal(DriverError):
    """The driver explicitly ruled out dispatch of this action."""


_REFUSAL_CODES = {
    "permission_denied": "permission_denied",
    "stale_element_token": "stale_element_token",
    "stale_revision": "stale_revision",
    "background_unavailable": "background_unavailable",
    "foreground_unavailable": "foreground_unavailable",
    "target_occluded": "target_occluded",
    "window_not_found": "target_changed",
    "window_pid_mismatch": "target_changed",
    "window_minimized": "window_blocked",
}


def _refusal(data: dict[str, Any]) -> DriverError:
    # Cua can include a refusal even AFTER sending input. Only the structured
    # dispatch evidence can clear a pending action. Never expose window titles.
    code = data.get("code")
    for key in ("refusal", "error"):
        if key not in data:
            continue
        detail = data[key]
        if not isinstance(detail, dict) or (code is not None and detail.get("code") != code):
            return DriverError("driver_rejected")
        code = detail.get("code")
    if not isinstance(code, str) or code not in _REFUSAL_CODES:
        return DriverError("driver_rejected")
    effect, status = data.get("effect"), data.get("status")
    refused = (effect == "refused" and status in (None, "refused")) or (
        status == "refused" and effect is None and code in ("permission_denied", "stale_revision")
    )
    if refused and "execution_state" not in data and "sent" not in data:
        return DriverRefusal(_REFUSAL_CODES[code])
    # The occlusion message specifically promises that the action was not sent.
    return DriverError("driver_rejected" if code == "target_occluded" else _REFUSAL_CODES[code])


@dataclass(frozen=True, repr=False)
class DriverReply:
    data: dict[str, Any]
    image: bytes | None = None
    mime_type: str | None = None


def _reply(result: dict[str, Any]) -> DriverReply:
    data = result.get("structuredContent", {})
    content = result.get("content")
    if (
        not isinstance(data, dict)
        or not isinstance(content, list)
        or type(result.get("isError", False)) is not bool
    ):
        raise DriverError("driver_protocol")
    # Policy errors use refusal.code. ActionResult uses error.code, and may
    # report a refusal without setting MCP isError.
    if (
        result.get("isError")
        or data.get("refusal")
        or data.get("error")
        or data.get("effect") == "refused"
        or data.get("status") in ("refused", "failed")
        or data.get("execution_state") == "unknown"
    ):
        raise _refusal(data)
    if not content and not data:
        raise DriverError("driver_protocol")
    image = mime_type = None
    for part in content:
        if not isinstance(part, dict):
            raise DriverError("driver_protocol")
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            continue
        mime_type = part.get("mimeType")
        encoded = part.get("data")
        if (
            part.get("type") != "image"
            or image is not None
            or mime_type not in ("image/png", "image/jpeg", "image/webp")
            or not isinstance(encoded, str)
            or not encoded
        ):
            raise DriverError("driver_protocol")
        try:
            image = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise DriverError("driver_protocol") from None
    return DriverReply(data, image, mime_type)


def _environment(root: Path, executable: Path) -> dict[str, str]:
    env = {
        key: os.environ[key]
        for key in (
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PROCESSOR_ARCHITECTURE",
            "NUMBER_OF_PROCESSORS",
            "CUA_DRIVER_MANAGED_POLICY_FILE",
            "CUA_DRIVER_POLICY_FILE",
        )
        if key in os.environ
    }
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        env[key] = str(root)
    env.update(
        PATH=str(executable.parent) + ";" + env.get("SYSTEMROOT", "") + r"\System32",
        DO_NOT_TRACK="1",
        CUA_TELEMETRY_DISABLED="1",
        CUA_DRIVER_RS_TELEMETRY_ENABLED="false",
        CUA_DRIVER_PERMISSION_MODE="bounded",
        CUA_DRIVER_CAPABILITY_MANIFEST_APPROVED="1",
        CUA_DRIVER_CAPABILITY_MANIFEST_FILE=str(root / "manifest.yaml"),
    )
    return env


def _drain(stream: BinaryIO) -> None:
    # The driver may echo target details. Keep stderr out of logs and diagnostics.
    try:
        while stream.read(8192):
            pass
    except (ValueError, OSError):
        return


class CuaTransport:
    """One serial tool invocation, with a fresh driver for its reads and ordered inputs."""

    def __init__(
        self,
        executable: Path,
        *,
        pid: int,
        window_id: int | None,
        actions: frozenset[str] = frozenset(),
        before_input: Callable[[], None] | None = None,
        before_activate: Callable[[], None] | None = None,
    ) -> None:
        if (
            type(pid) is not int
            or pid <= 0
            or (window_id is not None and (type(window_id) is not int or window_id <= 0))
            or (window_id is None and (pid != os.getpid() or actions))
            or not actions <= _INPUTS
            or (before_activate is not None and not actions)
        ):
            raise DriverError("driver_scope")
        self.pid = pid
        self.window_id = window_id
        # The PID-only doctor can list its own tools but call() forbids all
        # actions without a window. Normal sessions only see their approved set.
        self._tools = _DRIVER_TOOLS if window_id is None else actions | {_OBSERVE}
        if before_activate is not None:
            self._tools |= {_ACTIVATE}
        self._before_activate = before_activate
        self._before_input = before_input
        self._executable = executable
        self._tmp: tempfile.TemporaryDirectory[str] | None = None
        self._process: OwnedWindowsProcess | None = None
        self._reader: io.BufferedReader | None = None
        self._drainer: threading.Thread | None = None
        self._next_id = 0

    def __enter__(self) -> Self:
        if self._tmp is not None or self._next_id:
            raise DriverError("driver_scope")
        try:
            self._start()
            hello = self._rpc(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "clientInfo": {"name": "agent-friend", "version": "1"},
                    "capabilities": {},
                },
            )
            info = hello.get("serverInfo")
            if (
                hello.get("protocolVersion") != "2025-06-18"
                or not isinstance(info, dict)
                or info.get("name") != "cua-driver"
                or info.get("version") != DRIVER_VERSION
            ):
                raise DriverError("driver_incompatible")
            self._rpc("notifications/initialized", {}, notify=True)
            return self
        except BaseException as exc:
            self.close()
            if isinstance(exc, OSError):
                raise DriverError("driver_unavailable") from None
            raise

    def _start(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="af-cua-")
        root = Path(self._tmp.name)
        target = (
            f"windows: [{{pid: {self.pid}, window_id: {self.window_id}}}]"
            if self.window_id is not None
            else f"applications: [{self.pid}]"  # Doctor performs discovery only.
        )
        env = _environment(root, self._executable)
        Path(env["CUA_DRIVER_CAPABILITY_MANIFEST_FILE"]).write_text(
            "version: 3\nexpires_after: 10m\nidle_timeout: 5m\n"
            f"allow:\n  tools: [{', '.join(sorted(self._tools))}]\n"
            f"resources:\n  desktop:\n    {target}\n    display: false\n",
            encoding="utf-8",
        )
        self._process = OwnedWindowsProcess(
            [str(self._executable), "mcp", "--direct", "--no-overlay", "--legacy-mcp"],
            cwd=str(root),
            env=env,
        )
        assert self._process.stdout is not None and self._process.stderr is not None
        # OwnedWindowsProcess exposes raw FileIO. Single-byte reads stall large images.
        self._reader = io.BufferedReader(cast(io.RawIOBase, self._process.stdout))
        self._drainer = threading.Thread(target=_drain, args=(self._process.stderr,), daemon=True)
        self._drainer.start()

    def call(self, name: str, arguments: dict[str, Any]) -> DriverReply:
        if (
            name not in self._tools
            or self.window_id is None
            or arguments.get("scope", "window") != "window"
            or {"target", "session", "screenshot_out_file"} & arguments.keys()
            or arguments.get("pid", self.pid) != self.pid
            or arguments.get("window_id", self.window_id) != self.window_id
        ):
            raise DriverError("driver_scope")
        args = {**arguments, "pid": self.pid, "window_id": self.window_id}
        guard = self._before_activate if name == _ACTIVATE else self._before_input
        result = self._rpc(
            "tools/call",
            {"name": name, "arguments": args},
            before_send=guard if name != _OBSERVE else None,
        )
        return _reply(result)

    def _rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        notify: bool = False,
        before_send: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        process = self._process
        if process is None or process.stdin is None:
            raise DriverError("driver_disconnected")
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            self._next_id += 1
            message["id"] = self._next_id
        try:
            payload = (json.dumps(message, ensure_ascii=False, allow_nan=False) + "\n").encode()
        except (TypeError, ValueError, RecursionError):
            raise DriverError("driver_protocol") from None
        expired = threading.Event()

        def abort() -> None:
            expired.set()
            # Also releases a stalled WriteFile. A read-only deadline would not.
            try:
                process.stop_and_wait(timeout=0)
            except OSError:
                # A close race or failed Job termination must not leave the
                # writer waiting on the driver. The owner still reaps the Job.
                with suppress(OSError):
                    process.kill()

        timer = threading.Timer(_TIMEOUT_SECONDS, abort)
        timer.daemon = True
        timer.start()
        try:
            if before_send is not None:
                before_send()
            if expired.is_set():
                raise DriverError("driver_timeout")
            try:
                if process.stdin.write(payload) != len(payload):
                    raise DriverError("driver_disconnected")
                result = {} if notify else self._read()
            except (OSError, DriverError) as exc:
                if expired.is_set():
                    raise DriverError("driver_timeout") from None
                if isinstance(exc, OSError):
                    raise DriverError("driver_disconnected") from None
                raise
        finally:
            timer.cancel()
            timer.join()
        if expired.is_set():
            raise DriverError("driver_timeout")
        return result

    def _read(self) -> dict[str, Any]:
        assert self._reader is not None
        while True:
            line = self._reader.readline(_MAX_FRAME + 1)
            if not line:
                raise DriverError("driver_disconnected")
            if len(line) > _MAX_FRAME or not line.endswith(b"\n"):
                raise DriverError("driver_protocol")
            try:
                response = json.loads(line)
            except (ValueError, RecursionError):
                raise DriverError("driver_protocol") from None
            if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
                raise DriverError("driver_protocol")
            if "id" not in response and isinstance(response.get("method"), str):
                continue
            if type(response.get("id")) is not int or response["id"] != self._next_id:
                raise DriverError("driver_protocol")
            if "error" in response:
                raise DriverError("driver_rpc_error")
            result = response.get("result")
            if "method" in response or not isinstance(result, dict):
                raise DriverError("driver_protocol")
            return result

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        process, self._process = self._process, None
        tmp, self._tmp = self._tmp, None
        try:
            try:
                if process is not None:
                    self._stop(process)
            finally:
                if tmp:
                    tmp.cleanup()
        except OSError:
            raise DriverError("driver_cleanup") from None

    def _stop(self, process: OwnedWindowsProcess) -> None:
        try:
            if process.stdin:
                process.stdin.close()
            if not process.wait_for_owned_exit(timeout=0.5) and not process.stop_and_wait():
                raise DriverError("driver_cleanup")
            if self._drainer is not None and self._drainer.ident is not None:
                self._drainer.join(timeout=1)
                if self._drainer.is_alive():
                    raise DriverError("driver_cleanup")
        finally:
            process.close()
            self._reader = None


def check_driver(executable: Path) -> None:
    """Offline startup smoke. Never request a window, screenshot or action."""
    with CuaTransport(executable, pid=os.getpid(), window_id=None) as driver:
        tools = driver._rpc("tools/list", {}).get("tools")
        if not isinstance(tools, list):
            raise DriverError("driver_incompatible")
        names = {t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)}
        if not _DRIVER_TOOLS.issubset(names):
            raise DriverError("driver_incompatible")
