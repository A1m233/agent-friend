"""Windows kernel restart with synthetic unknown reservations. No command or reboot is issued."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from . import reliability, workflow

KNOWN, ORPHAN = "recorded", "orphan"
SCOPE = "synthetic_reservations_real_windows_boot"


def _require(ok: object, reason: str) -> None:
    if not ok:
        raise RuntimeError(reason)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source() -> str:
    import agent
    import agent_bridge

    repo = workflow.REPOSITORY
    for package in (agent, agent_bridge):
        _require(
            Path(package.__file__).resolve().parent
            == repo / package.__name__ / "src" / package.__name__,
            "wrong_checkout",
        )
    paths = {
        *workflow.sources(),
        Path(__file__).resolve(),
        repo / "uv.lock",
        repo / "scripts/package/windows_shell_paths.py",
    }
    files = {workflow.archive_name(p): _digest(p.read_bytes()) for p in paths}
    return _digest(json.dumps([sys.version, files], sort_keys=True).encode())


def _local() -> Path:
    from windows_shell_paths import shell_folder

    return Path(shell_folder(28))


def _actor() -> str:
    from agent.session_workspaces.native import current_identity

    user = current_identity()
    _require(not user.restricted and not user.elevated, "ordinary_user_required")
    return _digest(user.sid.encode())


def _write(path: Path, value: dict[str, Any]) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return _digest(data)


def _tree(root: Path) -> str:
    """Bind every original fixture entry. Reject redirections and extra or replaced files."""
    entries: list[tuple[str, int, int, str | None]] = []
    pending = list(root.iterdir())
    while pending:
        path = pending.pop()
        info = path.lstat()
        _require(
            not getattr(info, "st_file_attributes", 0) & 0x400 and not stat.S_ISLNK(info.st_mode),
            "linked_fixture",
        )
        regular = stat.S_ISREG(info.st_mode)
        _require(
            stat.S_ISDIR(info.st_mode)
            or (regular and info.st_nlink == 1 and info.st_size <= 4 * 1024 * 1024),
            "unexpected_fixture_entry",
        )
        if path in (root / "prepare.json", root / "verified.json"):
            _require(regular and info.st_size <= 65536, "invalid_receipt")
            continue
        if not regular:
            pending.extend(path.iterdir())
        _require(len(entries) + len(pending) < 256, "unexpected_fixture_entry")
        entries.append(
            (
                path.relative_to(root).as_posix(),
                info.st_dev,
                info.st_ino,
                _digest(path.read_bytes()) if regular else None,
            )
        )
    return _digest(json.dumps(sorted(entries)).encode())


def _seed(root: Path, manager: Any, sessions: Any) -> None:
    from agent.command_runtime.lifecycle.store import LifecycleStore

    from agent import Session

    for sid in ("A", "B"):
        sessions.create(
            Session.new("Restart qualification", "default", "offline/fixture", session_id=sid)
        )
        manager.ensure(manager.plan(sid))
    target = manager.ensure(manager.plan("A"))
    journal = LifecycleStore("original", root / "life")
    try:
        journal.require_available()
        journal.begin(KNOWN, scope="host", session_id=target.key, executor_instance_id="fixture")
        journal.change(
            KNOWN,
            phase="finished",
            resource_state="unverified",
            execution_result="unknown",
            resource_evidence="start_unconfirmed",
            start_disposition="may_have_started",
            dispatch_sealed=True,
            reconciliation_required=True,
        )
    finally:
        journal.close()
    for operation in (KNOWN, ORPHAN):
        manager.store.begin_host_use(operation, runtime_instance_id="original")
        manager.use(target, operation, "host", ["."], runtime_instance_id="original")
        manager.store.finish_host_use(operation, resource_state="unverified")
        manager.finish_use(target, operation, "unverified")


def _check(rows: list[dict[str, Any]], operations: set[str], action: str) -> None:
    expected = {
        (kind, op, "unverified", action, "A" if kind == "writer" else None)
        for kind in ("host", "writer")
        for op in operations
    }
    actual = {
        (r["kind"], r["operation_id"], r["state"], r["action"], r["session_id"]) for r in rows
    }
    _require(len(rows) == len(expected) and actual == expected, "unexpected_blockers")


def _exercise(root: Path, *, prepare: bool) -> dict[str, Any]:
    from agent.command_runtime import CommandRuntime
    from agent.session_workspaces.coordination import WorkspaceConflict
    from agent.session_workspaces.manager import WorkspaceManager
    from agent.session_workspaces.recovery import WorkspaceRecoveryService

    from agent import JsonlSessionStore

    manager = WorkspaceManager(root / "workspaces", root / "state")
    sessions = JsonlSessionStore(root / "sessions")
    if prepare:
        _seed(root, manager, sessions)
    _require(sessions.exists("A") and sessions.exists("B"), "session_missing")
    with ExitStack() as stack:
        start = stack.enter_context(
            patch.object(
                CommandRuntime, "start_process", side_effect=RuntimeError("dispatch_forbidden")
            )
        )
        runtime = CommandRuntime(
            None,
            codex_home=root / "home",
            execution_root=root / "exec",
            lifecycle_dir=root / "life",
            diagnostics_path=root / "diagnostics.json",
        )
        stack.callback(runtime.close)
        runtime._lifecycle.require_available()
        service = WorkspaceRecoveryService(manager, runtime)
        stack.callback(service.close)
        client = stack.enter_context(reliability._client(sessions, service))
        base = reliability.BASE
        before = reliability._get(client, base)["blockers"]
        _check(
            before,
            {KNOWN, ORPHAN} if prepare else {ORPHAN},
            "recheck" if prepare else "restart_system",
        )
        with manager.bound_scope("B") as b:
            manager.preflight(b)
            try:
                manager.store.begin_maintenance(b.key, b.binding, "must-block", kind="maintenance")
            except WorkspaceConflict as exc:
                _require(exc.code == "workspace_unbounded_host_in_use", "wrong_blocker")
            else:
                raise RuntimeError("maintenance_admitted_too_early")
        for _ in range(2):
            response = client.post(base + "/recheck", json={})
            _require(response.status_code == 200, "recheck_failed")
            rows = response.json()["blockers"]
            _check(rows, {KNOWN, ORPHAN} if prepare else set(), "restart_system")
        _require(reliability._get(client, base)["blockers"] == rows, "recheck_not_durable")
        if not prepare:
            with manager.bound_scope("B") as b:
                receipt = manager.store.begin_maintenance(
                    b.key, b.binding, "independent", kind="maintenance"
                )
                _require(
                    manager.store.snapshot(b.key, b.binding).receipt == receipt, "receipt_changed"
                )
                manager.store.finish_maintenance(
                    b.key,
                    b.binding,
                    receipt.operation_id,
                    attempt=receipt.attempt,
                    status="verified",
                )
            with (
                manager.bound_scope("A") as a,
                manager.materialization(a),
                (a.path / "next").open("xb") as stream,
            ):
                stream.write(b"ok")
            manager.preflight(a)
            _require((a.path / "next").read_bytes() == b"ok", "next_write_unverified")
        records = runtime._lifecycle.records()
        _require(
            len(records) == 1
            and records[0].operation_id == KNOWN
            and records[0].runtime_instance_id == "original",
            "unexpected_operation",
        )
        record = records[0]
        _require(
            record.execution_result == "unknown"
            and record.dispatch_sealed
            and record.reconciliation_required is prepare
            and record.boot_observation
            and record.resource_state == ("unverified" if prepare else "closed")
            and record.resource_evidence
            == ("start_unconfirmed" if prepare else "system_restarted"),
            "wrong_lifecycle_result",
        )
        _require(start.call_count == 0, "business_replayed")
        return {
            "execution_result": record.execution_result,
            "resource_evidence": record.resource_evidence,
            "dispatches": start.call_count,
            "before": len(before),
            "after": len(rows),
            "rechecks": 2,
            "healthy_continuation": not prepare,
        }


def _run(args: argparse.Namespace) -> dict[str, Any]:
    prepare = args.case == "prepare"
    nonce = uuid4().hex if prepare else args.fixture_id
    _require(re.fullmatch("[a-f0-9]{32}", nonce), "invalid_fixture")
    root = _local() / ("agent-friend-reboot-probe-" + nonce)
    if not prepare:
        _require(
            os.path.lexists(root) and os.path.lexists(root / "prepare.json"), "fixture_missing"
        )
    env = {
        "AGENT_FRIEND_DATA_DIR": str(root / "data"),
        "AGENT_FRIEND_LOG_DIR": str(root / "logs"),
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
    }
    with ExitStack() as stack:
        # Restoring all of os.environ can drop unrelated empty values on Windows.
        for key, value in env.items():
            if key in os.environ:
                stack.callback(os.environ.__setitem__, key, os.environ[key])
            else:
                stack.callback(os.environ.pop, key, None)
            os.environ[key] = value

        from agent.command_runtime.lifecycle import boot
        from agent.command_runtime.lifecycle.windows import protect_directory
        from agent.session_workspaces.manager import _pin_directory

        user, source = _actor(), _source()
        current = boot.capture_boot_observation()
        _require(current, "boot_unavailable")
        stack.enter_context(_pin_directory(root.parent))
        if prepare:
            _require(not os.path.lexists(root), "fixture_exists")
            protect_directory(root)
            _require(not any(root.iterdir()), "fixture_not_new")
        pin = stack.enter_context(_pin_directory(root))
        protect_directory(root)
        receipt = root / "prepare.json"
        metadata = {"fixture_id": nonce, "scope": SCOPE, "source_sha256": source}
        identity = {**metadata, "account": user, "root": asdict(pin.binding)}
        if prepare:
            facts = _exercise(root, prepare=True)
            sha = _write(
                receipt, {**identity, "boot": current, "tree": _tree(root), "facts": facts}
            )
            return {
                **metadata,
                "receipt_sha256": sha,
                "status": "restart_required",
                "next": "Restart Windows manually, then verify the same fixture.",
                "facts": facts,
            }
        info = receipt.lstat()
        _require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and not getattr(info, "st_file_attributes", 0) & 0x400,
            "invalid_receipt",
        )
        with receipt.open("rb") as stream:
            data = stream.read(65537)
        _require(len(data) <= 65536 and _digest(data) == args.receipt_sha256, "receipt_changed")
        saved = json.loads(data)
        _require(all(saved.get(k) == v for k, v in identity.items()), "fixture_changed")
        tree = _tree(root)
        completed = root / "verified.json"
        if not os.path.lexists(completed):
            _require(saved["tree"] == tree, "fixture_changed")
        relation = boot.compare_boot_observations(saved["boot"], current)
        if relation == "same":
            return {**metadata, "status": "restart_required"}
        _require(relation == "changed", "boot_unconfirmed")
        result = {
            **metadata,
            "status": "verified",
            "receipt_sha256": args.receipt_sha256,
            "boot_relation": relation,
        }
        if os.path.lexists(completed):
            # A repeated verification only reads the bound terminal result.
            # Never reopen the mutable runtime or write a second control file.
            expected = {
                **result,
                "tree_sha256": tree,
                "facts": {
                    "execution_result": "unknown",
                    "resource_evidence": "system_restarted",
                    "dispatches": 0,
                    "before": 2,
                    "after": 0,
                    "rechecks": 2,
                    "healthy_continuation": True,
                },
            }
            _require(
                saved["tree"] != tree and json.loads(completed.read_bytes()) == expected,
                "verification_changed",
            )
            return expected
        result["facts"] = _exercise(root, prepare=False)
        result["tree_sha256"] = _tree(root)
        _write(completed, result)
        return result


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="command-runtime workspace-reboot-probe", allow_abbrev=False
    )
    parser.add_argument("--case", choices=("prepare", "verify"), required=True)
    parser.add_argument("--fixture-id")
    parser.add_argument("--receipt-sha256")
    args = parser.parse_args(argv)
    if args.case == "prepare":
        if args.fixture_id is not None or args.receipt_sha256 is not None:
            parser.error("prepare creates a new private fixture")
    elif not (
        re.fullmatch("[a-f0-9]{32}", args.fixture_id or "")
        and re.fullmatch("[a-f0-9]{64}", args.receipt_sha256 or "")
    ):
        parser.error("verify requires the original --fixture-id and --receipt-sha256")
    if os.name != "nt":
        print(json.dumps({"status": "not_applicable"}))
        return 0
    try:
        result = _run(args)
    except Exception as exc:
        reason = (
            str(exc)
            if type(exc) is RuntimeError and re.fullmatch("[a-z_]+", str(exc))
            else type(exc).__name__
        )
        print(json.dumps({"status": "blocked", "reason": reason}))
        return 1
    print(json.dumps(result))
    return 0 if args.case == "prepare" or result["status"] == "verified" else 1
