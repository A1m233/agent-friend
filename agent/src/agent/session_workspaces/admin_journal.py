"""Consume the bounded, append-only journal owned by the normal desktop host."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any

from ..command_runtime.lifecycle.windows import protect_directory, uptime_ms
from . import admin_resources, native
from .coordination import WorkspaceConflict
from .types import RootBinding, relative_location

MAX_JOURNAL = 32 * 1024 * 1024
MAX_LINE = 64 * 1024


def _check(value: object) -> None:
    if not value:
        raise WorkspaceConflict("workspace_admin_journal_invalid")


@contextmanager
def _directory(state: Path, name: str, *, create: bool) -> Iterator[native.PinnedObject]:
    with native.pin_root(state) as base:
        protect_directory(base.path)
        if create:
            protect_directory(state / name)
        with native.pin_relative(base, name, directory=True) as directory:
            # Check existing ACLs on the pinned directory on every read, even
            # if the previous Bridge instance originally created it.
            protect_directory(directory.path)
            yield directory


def _write_new(directory: native.PinnedObject, name: str, records: list[dict[str, Any]]) -> None:
    with (directory.path / name).open("xb") as output:
        for record in records:
            output.write(
                json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            )
        output.flush()
        os.fsync(output.fileno())


def _read(directory: native.PinnedObject, name: str, limit: int) -> bytes:
    import msvcrt

    with (
        native.pin_relative(directory, name, directory=False, access="inspect") as target,
        target.path.open("rb") as stream,
    ):
        _check(native._binding(msvcrt.get_osfhandle(stream.fileno()), False) == target.binding)
        descriptor = native.read_descriptor(target)
        trusted = {native.current_identity().sid, "S-1-5-18", "S-1-5-32-544"}
        _check(
            descriptor.owner in trusted
            and all(
                ace[0] == 1
                or (ace[0] == 0 and len(ace) >= 16 and native._sid_text(ace, 8) in trusted)
                for ace in descriptor.entries
            )
        )
        raw = stream.read(limit + 1)
        _check(native.read_descriptor(target) == descriptor)
    _check(len(raw) <= limit)
    return raw


def publish_ticket(state: Path, ticket: dict[str, Any]) -> None:
    rid = ticket["request_id"]
    with ExitStack() as pins:
        pins.enter_context(_directory(state, "admin-results", create=True))
        requests = pins.enter_context(_directory(state, "admin-requests", create=True))
        name = f"{rid}.json"
        try:
            _write_new(requests, name, [ticket])
        except FileExistsError:
            _check(json.loads(_read(requests, name, MAX_LINE)) == ticket)


def observe(
    state: Path, ticket: dict[str, Any], *, expire_unclaimed: bool
) -> dict[str, Any] | None:
    base = {k: ticket[k] for k in ("schema_version", "request_id", "operation_id", "attempt")}
    with _directory(state, "admin-results", create=expire_unclaimed) as directory:
        name = f"{ticket['request_id']}.jsonl"
        try:
            raw = _read(directory, name, MAX_JOURNAL)
        except FileNotFoundError:
            if not expire_unclaimed:
                return None
            # Tauri must win CREATE_NEW on this exact name before it can start
            # any process, then it rechecks the ticket expiration.
            begin = {**base, "kind": "host_started", **admin_resources.current_host()}
            end = {
                **base,
                "kind": "host_finished",
                "status": "unavailable",
                "error_code": "workspace_admin_ticket_expired",
                "broker_closed": True,
                "worker_state": "not_created",
                "worker_pid": None,
                "worker_creation": None,
                "broker_pid": None,
                "broker_creation": None,
            }
            with suppress(FileExistsError):
                _write_new(directory, name, [begin, end])
            raw = _read(directory, name, MAX_JOURNAL)
        return parse_journal(raw, base)


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    _check(len(items) == len(result))
    return result


def _pair(event: dict[str, Any], prefix: str) -> tuple[int, int] | None:
    pid = event.get(prefix + "_pid")
    born = event.get(prefix + "_creation")
    if pid is None and born is None:
        return None
    if type(pid) is not int or not 0 < pid < 2**32 or type(born) is not int or not 0 < born < 2**64:
        raise WorkspaceConflict("workspace_admin_journal_invalid")
    return pid, born


def parse_journal(raw: bytes, identity: dict[str, Any]) -> dict[str, Any]:
    # A live writer may not have fsynced a whole record yet. An unterminated
    # suffix is never accepted as closure evidence.
    lines = raw.split(b"\n")
    _check(len(lines) <= 8214 and len(raw) <= MAX_JOURNAL)
    sequence = 0
    terminal = None
    host = None
    worker = None
    host_identity = broker_identity = None
    start_uptime = None
    elevation = False
    planned = None
    pending = None
    changed: set[tuple[str, RootBinding]] = set()
    stage = "host_started"
    for i, line in enumerate(lines[:-1]):
        _check(0 < len(line) <= MAX_LINE)
        event = json.loads(line, object_pairs_hook=_pairs)
        _check(
            isinstance(event, dict)
            and type(event.get("schema_version")) is int
            and type(event.get("attempt")) is int
            and all(event.get(k) == v for k, v in identity.items())
        )
        if i == 0:
            _check(
                event.get("kind") == "host_started"
                and set(event) == set(identity) | {"kind", "host_pid", "host_creation", "uptime_ms"}
            )
            host_identity = _pair(event, "host")
            start_uptime = event["uptime_ms"]
            _check(host_identity and type(start_uptime) is int and 0 <= start_uptime < 2**64)
            continue
        if event.get("kind") == "broker_started":
            _check(
                i == 1 and set(event) == set(identity) | {"kind", "broker_pid", "broker_creation"}
            )
            broker_identity = _pair(event, "broker")
            _check(broker_identity is not None)
            continue
        if event.get("kind") == "host_finished":
            _check(host is None and not lines[-1] and i == len(lines) - 2)
            _check(
                set(event)
                == set(identity)
                | {
                    "kind",
                    "status",
                    "error_code",
                    "broker_closed",
                    "worker_state",
                    "broker_pid",
                    "broker_creation",
                    "worker_pid",
                    "worker_creation",
                }
            )
            broker = _pair(event, "broker")
            current = _pair(event, "worker")
            ws = event["worker_state"]
            _check(
                type(event["broker_closed"]) is bool
                and ws in {"closed", "unknown", "not_created"}
                and (ws != "closed" or current is not None)
                and (ws != "not_created" or current is None)
                and (worker is None or current == worker)
                and (current is None or broker is not None)
                and (broker_identity is None or broker_identity == broker)
            )
            status = event["status"]
            _check(
                status
                in {
                    "applied",
                    "failed",
                    "cancelled",
                    "partial",
                    "requires_reconciliation",
                    "unavailable",
                }
                and (
                    event["error_code"] is None
                    or (
                        isinstance(event["error_code"], str)
                        and re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", event["error_code"])
                    )
                )
            )
            if status in {"applied", "partial", "failed", "cancelled"}:
                _check(
                    terminal is not None
                    and terminal["status"] == status
                    and terminal["worker_state"] == ws
                    and _pair(terminal, "worker") == current
                    and broker is not None
                )
            if status == "applied":
                _check(ws == "closed")
            host = event
        else:
            _check(
                "kind" not in event
                and host is None
                and terminal is None
                and type(event.get("sequence")) is int
                and event["sequence"] == sequence + 1
            )
            sequence += 1
            _check(broker_identity and sequence <= 8210)
            previous_stage = stage
            stage = event["phase"]
            _check(type(event["changed_count"]) is int)
            expected_previous = {
                "broker_ready": "host_started",
                "awaiting_elevation": "broker_ready",
                "planning": "awaiting_elevation",
                "awaiting_confirmation": "planning",
            }
            if stage in expected_previous:
                _check(previous_stage == expected_previous[stage])
            if stage == "awaiting_elevation":
                elevation = True
            if stage == "awaiting_confirmation":
                planned = event["plan_count"]
                _check(
                    type(planned) is int
                    and 0 <= planned <= 4096
                    and re.fullmatch("[a-f0-9]{64}", event["plan_sha256"])
                )
            if stage in {"before_change", "changed"}:
                _check(planned is not None)
                target = event["target"]
                item = (
                    relative_location(target["relative_path"]),
                    RootBinding(**target["binding"]),
                )
                if stage == "before_change":
                    _check(
                        planned is not None
                        and pending is None
                        and item not in changed
                        and len(changed) < planned
                    )
                    pending = item
                else:
                    _check(pending == item)
                    changed.add(item)
                    pending = None
            _check(event["changed_count"] == len(changed))
            _check(
                stage
                in {
                    "broker_ready",
                    "awaiting_elevation",
                    "planning",
                    "awaiting_confirmation",
                    "before_change",
                    "changed",
                    "finished",
                }
            )
            if stage == "planning":
                worker = _pair(event, "worker")
                _check(worker is not None)
            if stage == "finished":
                reported = _pair(event, "worker")
                _check(worker is None or worker == reported)
                worker = reported
                if event["status"] == "applied":
                    _check(
                        worker
                        and event["first_error"] is None
                        and planned == len(changed)
                        and pending is None
                    )
                if event["status"] in {"failed", "cancelled"}:
                    # before_change was acknowledged before mutation. A bound
                    # worker can finish with zero changes if its descriptor
                    # recheck fails; a lone prepare record never proves that.
                    _check(
                        not changed
                        and (
                            pending is None
                            or (
                                event["status"] == "failed"
                                and event.get("worker_state") == "closed"
                                and worker
                            )
                        )
                    )
                _check(
                    event["status"]
                    in {"applied", "failed", "partial", "cancelled", "requires_reconciliation"}
                )
                terminal = event
            else:
                _check(event["status"] == "running" and event["first_error"] is None)
    if host and host["broker_closed"] and host["worker_state"] in {"closed", "not_created"}:
        return {**host, "terminal": True}
    # A decreasing 64-bit OS uptime proves all previous processes ended (same
    # rule as the command lifecycle store). A longer uptime proves nothing.
    now_uptime = uptime_ms()
    rebooted = start_uptime is not None and now_uptime is not None and now_uptime < start_uptime
    host_exited = host_identity is not None and admin_resources.exited(host_identity)
    broker_exited = broker_identity is not None and admin_resources.exited(broker_identity)
    if rebooted or (
        host_identity
        and broker_identity
        and (host is not None or host_exited)
        and broker_exited
        and ((worker and admin_resources.exited(worker)) or (not elevation and not worker))
    ):
        return {
            "terminal": True,
            "broker_closed": True,
            "worker_state": "ended_by_reboot"
            if rebooted
            else "closed"
            if worker
            else "not_created",
            "status": "interrupted",
            "error_code": "workspace_admin_outcome_unknown",
        }
    if host is not None:
        return {**host, "terminal": True}
    if host_exited or broker_exited:
        return {"progress": "unverified", "terminal": False}
    return {"progress": stage, "terminal": False}
