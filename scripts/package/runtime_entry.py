"""Frozen production runtime entry point for the Windows desktop package."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from importlib.resources import files
from pathlib import Path
from typing import Any, ClassVar, Protocol

from runtime_config import (
    ALL_CREDENTIAL_NAMES,
    OPTIONAL_CREDENTIAL_NAMES,
    REQUIRED_CREDENTIAL_NAMES,
    CredentialSeedError,
    KeyringSource,
    decrypt_credential_seed,
    install_credential_seed,
)

try:
    from agent_friend_build_identity import BUILD_IDENTITY_JSON
except ImportError:
    BUILD_IDENTITY_JSON = ""


class _CredentialStore(Protocol):
    def get(self, name: str) -> Any: ...

    def status(self, name: str) -> Any: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...


def _smoke_session_files() -> dict[str, Any]:
    """Exercise durable upload -> workspace -> restart -> readonly cleanup offline."""
    import asyncio
    from collections.abc import AsyncIterator
    from datetime import UTC, datetime
    from uuid import uuid4

    from agent.attachments import AttachmentStore
    from agent.session_files import SessionFileService
    from agent.sessions import Event, JsonlSessionStore, Session, SessionManager
    from agent.tools import ToolRegistry
    from agent.tools.builtin.session_files import SessionFilesTool

    data = b"%PDF-1.7\nFrozen session file smoke"

    async def chunks() -> AsyncIterator[bytes]:
        yield data

    with tempfile.TemporaryDirectory(prefix="session-file-smoke-") as directory:
        root = Path(directory).resolve(strict=True)
        sessions = JsonlSessionStore(root / "sessions")
        session = Session.new(title="smoke", persona="default", model="fake", session_id="smoke")
        sessions.create(session)
        assets = AttachmentStore(root / "assets")
        _, ref = asyncio.run(assets.import_stream(chunks(), display_name="report.pdf"))
        sessions.append_event(
            "smoke",
            Event(
                type="user_message",
                uuid=str(uuid4()),
                ts=datetime.now(UTC),
                payload={"content": "read", "attachments": [ref.to_dict()]},
            ),
        )
        service = SessionFileService(
            JsonlSessionStore(root / "sessions"), assets, root / "workspace"
        )
        registry = ToolRegistry([SessionFilesTool(service)])
        context = {"__agent_friend_current_session_id": "smoke"}
        listing = registry.invoke("session_files", {"action": "list", **context})
        file_ref = json.loads(listing.text)["files"][0]["file_ref"]
        result = registry.invoke(
            "session_files", {"action": "prepare", "file_ref": file_ref, **context}
        )
        if result.is_error:
            raise RuntimeError(result.text)
        prepared = json.loads(result.text)
        path = Path(prepared["workspace"]) / prepared["relative_path"]
        if path.read_bytes() != data or path.samefile(assets.verify(ref.asset_id)):
            raise RuntimeError("session file copy identity mismatch")
        SessionManager(store=sessions, command_workspaces_root=root / "workspace").delete("smoke")
        if path.exists() or assets.verify(ref.asset_id).read_bytes() != data:
            raise RuntimeError("session file cleanup changed canonical asset")
    return {"restart": True, "verified_copy": True, "readonly_cleanup": True}


def _runtime_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def _smoke_workspace_maintenance() -> dict[str, Any]:
    """Run packaged native APIs on disposable files under the ordinary host identity."""
    if os.name != "nt":
        return {"status": "not_applicable"}
    from agent.session_workspaces import native
    from agent.session_workspaces.safe_cleanup import remove_workspace

    actor = native.current_identity()
    if actor.elevated:
        raise RuntimeError("workspace maintenance doctor requires an unelevated host")
    with tempfile.TemporaryDirectory(prefix="af-frozen-workspace-") as tmp:
        # Production launches a fresh copy of the runtime outside the bridge.
        # Exercise its dispatcher, imports and structured worker failure together.
        launcher = [sys.executable]
        if not getattr(sys, "frozen", False):
            launcher.extend(["-I", "-B", str(Path(__file__).resolve())])
        dispatch = subprocess.run(
            [*launcher, "workspace-maintenance", "--request", str(Path(tmp) / "request.json")],
            cwd=tmp,
            env={
                **{
                    key: os.environ[key]
                    for key in (
                        "SystemRoot",
                        "WINDIR",
                        "PATH",
                        "TEMP",
                        "TMP",
                        "USERPROFILE",
                        "APPDATA",
                        "LOCALAPPDATA",
                    )
                    if key in os.environ
                },
                "AGENT_FRIEND_DATA_DIR": str(Path(tmp) / "data"),
                "AGENT_FRIEND_LOG_DIR": str(Path(tmp) / "logs"),
                "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            check=False,
        )
        try:
            outcome = json.loads(dispatch.stdout)
        except (ValueError, UnicodeError) as error:
            raise RuntimeError(
                f"workspace maintenance process returned no valid worker response "
                f"(exit {dispatch.returncode})"
            ) from error
        if not (
            dispatch.returncode == 1
            and outcome.get("status") == "failed"
            and outcome.get("phase") == "request"
            and outcome.get("inspected") == 0
            and outcome.get("changed") == []
            and outcome.get("first_error", {}).get("code") == "workspace_original_identity_required"
        ):
            raise RuntimeError(
                "workspace maintenance process did not return the expected identity refusal"
            )
        root = Path(tmp) / "command-workspaces" / ("session-" + "e" * 64)
        root.mkdir(parents=True)
        private = root / "private"
        private.mkdir(mode=0o700)
        (private / "body.bin").write_bytes(b"fixture")
        with native.pin_root(root) as workspace:
            binding = workspace.binding
            with native.pin_relative(
                workspace, "private", directory=True, access="maintain"
            ) as item:
                baseline = native.read_descriptor(item)
                changed = native.grant_host_access(
                    item,
                    expected=item.binding,
                    original_actor_sid=actor.sid,
                    host_sid=actor.sid,
                    capability="count",
                )
                second = native.grant_host_access(
                    item,
                    expected=item.binding,
                    original_actor_sid=actor.sid,
                    host_sid=actor.sid,
                    capability="count",
                )
                after = native.read_descriptor(item)
                if (
                    not changed
                    or second
                    or baseline.owner != after.owner
                    or baseline.control != after.control
                ):
                    raise RuntimeError("frozen workspace object grant was not verified")
            # The historical count grant is used for cleanup traversal only.
            with native.pin_relative(workspace, "private", directory=True) as parent:
                child = native.named_binding(parent, "body.bin", directory=False)
                with native.pin_relative(parent, "body.bin", directory=False) as file:
                    if file.binding != child or file.path.stat().st_size != 7:
                        raise RuntimeError("frozen workspace child identity mismatch")
        cleanup = remove_workspace(root, binding)
        if cleanup.status != "complete" or cleanup.removed_count != 3:
            raise RuntimeError("frozen workspace fixture cleanup failed")
    return {
        "status": "verified",
        "scope": "single_host_identity",
        "standalone_dispatch": "ordinary_identity_rejected",
        "raw_descriptor": True,
        "count_grant_idempotent": True,
        "enumeration_verified": True,
        "bound_cleanup": True,
    }


def _build_identity() -> dict[str, Any]:
    if not BUILD_IDENTITY_JSON:
        raise RuntimeError("frozen runtime build identity is unavailable")
    value = json.loads(BUILD_IDENTITY_JSON)
    if not isinstance(value, dict):
        raise RuntimeError("frozen runtime build identity is invalid")
    return value


def _print_build_identity() -> int:
    try:
        identity = _build_identity()
    except (RuntimeError, json.JSONDecodeError) as error:
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, "identity": identity}, ensure_ascii=False))
    return 0


def _smoke_diagnostic_evidence() -> dict[str, Any]:
    """Exercise bounded reads and durable failure/repair capture in the frozen runtime."""
    import io

    from agent.command_runtime.sandbox_evidence import SandboxEvidence
    from agent.sessions.diagnostic_export import export_prefix

    lines = [
        {"type": "session_meta", "uuid": "meta", "payload": {}},
        {"type": "user_message", "uuid": "old", "payload": {"content": "old-private"}},
        {"type": "user_message", "uuid": "new", "payload": {"content": "new"}},
        {"type": "tool_call_result", "uuid": "result", "payload": {"content": "ok"}},
    ]
    raw = b"\n".join(json.dumps(line).encode() for line in lines) + b"\n"
    projection = export_prefix(io.BytesIO(raw), len(raw), 1)
    if "old-private" in json.dumps(projection) or projection["coverage"]["includedTurns"] != 1:
        raise RuntimeError("diagnostic range smoke failed")
    with tempfile.TemporaryDirectory(prefix="diagnostic-smoke-") as directory:
        root = Path(directory)
        args = (root / "logs" / "health.json", root / "home", None, "smoke", "smoke")
        evidence = SandboxEvidence(*args)
        evidence.finish(evidence.begin("start"), "orchestrator_helper_incomplete")
        repair = evidence.begin("repair")
        evidence.repair_started(repair)
        evidence.finish(repair, persist_success=True)
        retained = SandboxEvidence(*args).snapshot()["incidents"]
        if len(retained) != 2 or not retained[-1].get("relatedIncidents"):
            raise RuntimeError("diagnostic incident persistence smoke failed")
    return {"range": True, "failure_retention": True, "repair_link": True}


def _smoke_image_reading() -> dict[str, Any]:
    """Decode all shipped image formats and persist/read a tool snapshot without network."""
    import io

    from agent.attachments import AttachmentStore
    from agent.image_reading import ImageReadingService
    from PIL import Image

    with tempfile.TemporaryDirectory(prefix="image-smoke-") as directory:
        store = AttachmentStore(Path(directory))
        service = ImageReadingService(store)
        formats = []
        for format_name in ("PNG", "JPEG", "WEBP"):
            buffer = io.BytesIO()
            Image.new("RGB", (3, 2), "red").save(buffer, format=format_name)
            snapshot = service.snapshot(buffer.getvalue(), display_name="smoke")
            with store.open(snapshot.image.asset_id) as source:
                if source.read() != buffer.getvalue() or (snapshot.width, snapshot.height) != (
                    3,
                    2,
                ):
                    raise RuntimeError("frozen image snapshot mismatch")
            formats.append(format_name)
        return {"formats": formats, "snapshot_roundtrip": True}


def _smoke_skill_catalog() -> dict[str, Any]:
    """Exercise packaged builtin resources and the native hot-reload watcher."""
    from agent.skills import SkillCatalogService, SkillSelection
    from agent.skills.first_party_updates.store import package_snapshot_digest

    marker = "agent-friend frozen Skill watcher activation smoke"
    with tempfile.TemporaryDirectory(prefix="agent-friend-skill-smoke-") as temp_dir:
        root = Path(temp_dir)
        personal_root = root / "personal"
        service = SkillCatalogService(
            personal_root=personal_root,
            shared_root=root / "shared",
            watcher_enabled=True,
        )
        try:
            initial = service.initialize()
            for name in ("doc", "spreadsheet"):
                office_skill = next(
                    (record for record in initial.entries if record.id == f"builtin/{name}"),
                    None,
                )
                if office_skill is None:
                    raise RuntimeError(f"packaged builtin {name} was not discovered")
                manifest = json.loads(
                    (office_skill.package_root.parent / "manifest.json").read_text("utf-8")
                )
                if (
                    package_snapshot_digest(office_skill.package_root)
                    != manifest["skills"][name]["snapshot_sha256"]
                ):
                    raise RuntimeError(f"packaged builtin {name} resources differ from manifest")
                turn = service.begin_turn(
                    (SkillSelection(office_skill.id, office_skill.version),), model_window=100_000
                )
                if len(turn.activations) != 1 or turn.activation_issues:
                    raise RuntimeError(f"packaged builtin {name} could not activate")
            builtin = next(
                (record for record in initial.entries if record.id == "builtin/skill-creator"),
                None,
            )
            if builtin is None:
                raise RuntimeError("packaged builtin skill-creator was not discovered")
            required_resources = (
                builtin.package_root / "SKILL.md",
                builtin.package_root / "license.txt",
                builtin.package_root / "scripts" / "quick_validate.py",
            )
            missing = [
                str(path.relative_to(builtin.package_root))
                for path in required_resources
                if not path.is_file()
            ]
            if missing:
                raise RuntimeError(
                    f"packaged builtin Skill resources are missing: {','.join(missing)}"
                )

            installer = next(
                (record for record in initial.entries if record.id == "builtin/skill-installer"),
                None,
            )
            if installer is None:
                raise RuntimeError("packaged builtin skill-installer was not discovered")
            installer_entry = installer.package_root / "scripts" / "install-skill-from-github.py"
            if not installer_entry.is_file():
                raise RuntimeError("packaged skill-installer entry is missing")
            installer_scripts = str(installer_entry.parent)
            sys.path.insert(0, installer_scripts)
            try:
                installer_namespace = runpy.run_path(
                    str(installer_entry),
                    run_name="agent_friend_packaged_skill_installer_probe",
                )
            finally:
                sys.path.remove(installer_scripts)
            validator = installer_namespace.get("_validate_relative_path")
            install_error = installer_namespace.get("InstallError")
            if not callable(validator) or not isinstance(install_error, type):
                raise RuntimeError("packaged skill-installer validation API is unavailable")
            try:
                validator("../outside")
            except Exception as exc:
                if not isinstance(exc, install_error) or "relative path inside the repo" not in str(
                    exc
                ):
                    raise RuntimeError(
                        "packaged skill-installer validation raised an unexpected error"
                    ) from exc
            else:
                raise RuntimeError("packaged skill-installer validation path did not fail closed")

            managed_module = sys.modules.get("managed_install")
            if managed_module is None:
                raise RuntimeError("packaged skill-installer managed helper is unavailable")
            managed_root = root / "managed-installs"
            managed_source = root / "managed-source"
            managed_source.mkdir()
            managed_entry = managed_source / "SKILL.md"
            managed_entry.write_text(
                "---\n"
                "name: frozen-managed-smoke\n"
                "description: Validate the packaged managed installer.\n"
                "---\n\n"
                "version one\n",
                encoding="utf-8",
            )
            stage_candidate = installer_namespace.get("stage_candidate")
            commit_candidate = installer_namespace.get("commit_candidate")
            make_record = installer_namespace.get("make_record")
            load_records = installer_namespace.get("load_records")
            package_digest = installer_namespace.get("package_digest")
            remove_candidate = installer_namespace.get("remove_candidate")
            if not all(
                callable(value)
                for value in (
                    stage_candidate,
                    commit_candidate,
                    make_record,
                    load_records,
                    package_digest,
                    remove_candidate,
                )
            ):
                raise RuntimeError("packaged managed installer API is incomplete")
            candidate, digest = stage_candidate(
                managed_source,
                managed_root,
                "frozen-managed-smoke",
            )
            record = make_record(
                repository="fixture/repo",
                path="skills/frozen-managed-smoke",
                ref="main",
                content_sha256=digest,
            )
            commit_candidate(
                root=managed_root,
                skill_name="frozen-managed-smoke",
                candidate=candidate,
                record=record,
                expected_mode="absent",
                expected_record=None,
                expected_current_sha256=None,
            )
            remove_candidate(candidate)
            managed_target = managed_root / "frozen-managed-smoke"
            if (
                load_records(managed_root).get("frozen-managed-smoke") != record
                or package_digest(managed_target) != digest
            ):
                raise RuntimeError("packaged managed installer did not commit its first install")

            managed_entry.write_text(
                "---\n"
                "name: frozen-managed-smoke\n"
                "description: Validate the packaged managed installer.\n"
                "---\n\n"
                "version two\n",
                encoding="utf-8",
            )
            replacement, replacement_digest = stage_candidate(
                managed_source,
                managed_root,
                "frozen-managed-smoke",
            )
            replacement_record = make_record(
                repository="fixture/repo",
                path="skills/frozen-managed-smoke",
                ref="main",
                content_sha256=replacement_digest,
            )
            original_writer = managed_module._write_records

            def fail_lock_write(_root: Path, _records: object) -> None:
                raise managed_module.ManagedInstallError(
                    "lock_write_failed", "injected frozen smoke failure"
                )

            managed_module._write_records = fail_lock_write
            try:
                try:
                    commit_candidate(
                        root=managed_root,
                        skill_name="frozen-managed-smoke",
                        candidate=replacement,
                        record=replacement_record,
                        expected_mode="managed",
                        expected_record=record,
                        expected_current_sha256=digest,
                    )
                except Exception as exc:
                    if getattr(exc, "code", None) != "lock_write_failed":
                        raise RuntimeError(
                            "packaged managed installer returned an unexpected rollback error"
                        ) from exc
                else:
                    raise RuntimeError("packaged managed installer failure injection did not fail")
            finally:
                managed_module._write_records = original_writer
                remove_candidate(replacement)
            if (
                load_records(managed_root).get("frozen-managed-smoke") != record
                or package_digest(managed_target) != digest
            ):
                raise RuntimeError(
                    "packaged managed installer did not restore the previous version"
                )

            service.start()
            package = personal_root / "frozen-watcher-smoke"
            package.mkdir(parents=True)
            (package / "SKILL.md").write_text(
                "---\n"
                "name: frozen-watcher-smoke\n"
                "description: Validate the packaged Skill watcher.\n"
                "---\n\n"
                f"{marker}\n",
                encoding="utf-8",
            )

            deadline = time.monotonic() + 5
            live = None
            while time.monotonic() < deadline:
                live = next(
                    (
                        record
                        for record in service.snapshot.entries
                        if record.name == "frozen-watcher-smoke"
                    ),
                    None,
                )
                if live is not None:
                    break
                time.sleep(0.05)
            if live is None:
                raise RuntimeError("packaged Skill watcher did not refresh the catalog")

            turn = service.begin_turn((SkillSelection(live.id, live.version),))
            if (
                len(turn.activations) != 1
                or turn.activation_issues
                or marker not in turn.activations[0].contents
            ):
                raise RuntimeError("hot-loaded Skill could not be version-pinned and activated")
            from agent.skills.lifecycle import apply_skill_update
            from agent.skills.package_snapshot import package_digest
            from agent.skills.update_receipts import PendingSkillUpdate
            from agent.tool_runtime import ToolRunContext
            from agent.tools.protocol import ToolResult

            context = ToolRunContext.create("frozen same-turn Skill update")
            old = context.bind_skill(turn.activations[0])
            receipt_path = root / "update-receipt.json"
            pending = PendingSkillUpdate(
                live.id, package, receipt_path, "frozen-probe", package_digest(package)
            )
            try:
                (package / "SKILL.md").write_text(
                    (package / "SKILL.md").read_text(encoding="utf-8")
                    + "\nUpdated in this turn.\n",
                    encoding="utf-8",
                )
                receipt_path.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "nonce": "frozen-probe",
                            "root": str(personal_root),
                            "skill_name": package.name,
                            "status": "committed",
                            "old_sha256": pending.before_digest,
                            "new_sha256": package_digest(package),
                        }
                    ),
                    encoding="utf-8",
                )
                update = pending.consume()
                result = apply_skill_update(
                    ToolResult("{}", meta={"_skill_update": update}),
                    service=service,
                    snapshot=turn,
                    context=context,
                    runtime_capabilities="frozen smoke",
                )
                active = context.skill_activations[live.id]
                if (
                    result.is_error
                    or active.package_version == old.package_version
                    or "Updated in this turn." not in active.contents
                ):
                    raise RuntimeError("packaged Skill same-turn reload failed")
                if "Updated in this turn." in (old.resource_root / "SKILL.md").read_text(
                    encoding="utf-8"
                ):
                    raise RuntimeError("packaged Skill reload mutated the old binding")
            finally:
                context.close_commands()
            return {
                "builtin": builtin.name,
                "builtin_resources": len(required_resources),
                "office_skills": ["doc", "spreadsheet"],
                "installer": installer.name,
                "installer_validation": "fail-closed",
                "installer_managed_transaction": "rollback-ok",
                "same_turn_update_activation": "reloaded-with-version-isolation",
                "catalog_generation": turn.catalog.generation,
                "watcher_status": service.watcher_state.status,
                "activated": turn.activations[0].record.name,
            }
        finally:
            service.stop()


def _smoke_model_connections() -> dict[str, Any]:
    from unittest.mock import patch
    from uuid import UUID

    import httpx
    from llm_providers.connections import (
        ConnectionDefinition,
        CustomModel,
        ModelDirectory,
        model_reference,
    )

    from llm_providers import LLMClient, ModelRequest

    identity, model_id = str(UUID(int=121)), str(UUID(int=122))
    connection = ConnectionDefinition(
        identity,
        "Frozen fixture",
        "https://fixture.invalid/v1",
        "responses",
        (CustomModel(model_id, "fixture", 8192),),
    )
    directory = ModelDirectory([connection])
    reference = model_reference(identity, model_id)
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if (
            request.url.host != "fixture.invalid"
            or request.url.path != "/v1/responses"
            or body.get("stream") is not False
            or body.get("store") is not False
        ):
            raise AssertionError("unexpected frozen connection request")
        calls.append(1)
        return httpx.Response(
            200,
            json={
                "id": "frozen-response",
                "object": "response",
                "created_at": 1,
                "model": "fixture",
                "status": "completed",
                "output": [
                    {
                        "id": "final",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "phase": "final_answer",
                        "content": [
                            {"type": "output_text", "text": '{"ok":true}', "annotations": []}
                        ],
                    }
                ],
            },
        )

    real_client = httpx.AsyncClient

    class Client(real_client):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(transport=httpx.MockTransport(handle), **kwargs)

    with patch.object(httpx, "AsyncClient", Client):
        result = LLMClient(
            directory.build_spec(directory.default_config(reference), api_key="fixture")
        ).generate(ModelRequest(messages=[{"role": "user", "content": "fixture"}]))
    if json.loads(result.text) != {"ok": True} or len(calls) != 1:
        raise AssertionError("frozen model connection failed")
    return {"protocol": "responses", "nonstream_json": True, "external_requests": 0}


def _smoke_tool_schema_validation() -> dict[str, Any]:
    """Exercise frozen jsonschema through the production registry boundary."""

    from agent.tools import ToolRegistry, ToolResult

    class _SchemaSmokeTool:
        tool_access = "query"
        name = "schema_smoke"
        description = "Frozen runtime schema validation smoke."
        parameters_schema: ClassVar[dict[str, Any]] = {
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
            "additionalProperties": False,
        }

        def invoke(self, args: dict[str, Any]) -> ToolResult:
            return ToolResult(text=json.dumps({"accepted": args["value"]}))

    registry = ToolRegistry([_SchemaSmokeTool()])
    accepted = registry.invoke("schema_smoke", {"value": 7})
    rejected = registry.invoke("schema_smoke", {"value": "wrong", "extra": True})
    rejected_payload = json.loads(rejected.text)
    if accepted.is_error or not rejected.is_error:
        raise RuntimeError("production ToolRegistry did not enforce its input schema")
    if rejected_payload.get("error") != "invalid_arguments":
        raise RuntimeError("schema rejection did not preserve the model-visible error code")
    return {
        "accepted": json.loads(accepted.text).get("accepted") == 7,
        "rejected_rule": rejected_payload.get("rule"),
    }


def _smoke_scheduled_tasks() -> dict[str, Any]:
    """Exercise the frozen Scheduled Task tool, SQLite store, and recovery boundary."""

    from datetime import UTC, datetime, timedelta

    from agent.scheduled_tasks import (
        ScheduledOccurrenceOutcome,
        ScheduledTaskService,
        ScheduledTaskStore,
    )
    from agent.session_requests import SessionRequestStore
    from agent.tools.builtin.scheduled_task_manage import ScheduledTaskManageTool

    now = datetime(2026, 1, 1, tzinfo=UTC)
    with tempfile.TemporaryDirectory(prefix="agent-friend-scheduled-task-smoke-") as temp_dir:
        store = ScheduledTaskStore(Path(temp_dir) / "scheduled-tasks.db")
        service = ScheduledTaskService(store, clock=lambda: now)
        tool = ScheduledTaskManageTool(
            service,
            default_persona_id=None,
            default_persona_name="default",
            default_model_id="doctor/model",
        )
        created = tool.invoke(
            {
                "operation": "create",
                "target_session_id": "frozen-fixed-session",
                "name": "Frozen scheduled task smoke",
                "instruction": "Exercise deterministic frozen scheduling.",
                "schedule": {
                    "kind": "fixed_interval",
                    "interval": 1,
                    "unit": "hour",
                },
                "__agent_friend_runtime_now": now.isoformat(),
            }
        )
        if created.is_error:
            raise RuntimeError(f"frozen Scheduled Task create failed: {created.text}")
        task_id = str(json.loads(created.text)["task"]["id"])
        due_at = now + timedelta(hours=1, seconds=5)
        created_occurrences = store.create_due_occurrences(due_at)
        if len(created_occurrences) != 1:
            raise RuntimeError("frozen Scheduled Task did not create one due occurrence")
        claim = store.claim_pending(due_at)[0]
        store.mark_submitted(
            claim.occurrence.id,
            now=due_at,
            skill_source=None,
            skill_version=None,
        )
        requests = SessionRequestStore(Path(temp_dir) / "requests.db")
        run_id = claim.occurrence.run_id
        if not run_id or claim.occurrence.session_id != "frozen-fixed-session":
            raise RuntimeError("frozen Scheduled Task lost the selected session")
        requests.admit(
            run_id, "frozen-fixed-session", "frozen-user", {"text": "deterministic smoke"}
        )
        requests.recover(lambda _session, _run: None)
        receipt = requests.get(run_id)
        if receipt is None or receipt["outcome"] != "interrupted":
            raise RuntimeError("frozen session request recovery did not interrupt pending input")
        recovered = store.recover_startup(due_at + timedelta(seconds=1))
        occurrence = store.get_occurrence(claim.occurrence.id)
        history = tool.invoke({"operation": "history", "task_id": task_id})
        if history.is_error or occurrence.outcome is not ScheduledOccurrenceOutcome.INTERRUPTED:
            raise RuntimeError("frozen Scheduled Task recovery did not fail closed")
        history_payload = json.loads(history.text)
        if history_payload["occurrences"][0]["outcome"] != "interrupted":
            raise RuntimeError("frozen Scheduled Task history lost the recovery outcome")
        return {
            "task_id": bool(task_id),
            "scheduled_occurrence": len(created_occurrences),
            "interrupted_runs": recovered["interrupted_runs"],
            "history_outcome": "interrupted",
        }


def _smoke_filesystem_tools() -> dict[str, Any]:
    """Exercise frozen filesystem imports plus deterministic read/write/copy paths."""
    from agent.filesystem import (
        ApprovalAction,
        FilesystemAuthorizationLedger,
        FilesystemService,
        ProtectedPathPolicy,
    )

    with tempfile.TemporaryDirectory(prefix="agent-friend-filesystem-smoke-") as temp_dir:
        root = Path(temp_dir).resolve()
        service = FilesystemService(ProtectedPathPolicy(product_roots=(), personal_skill_roots=()))
        ledger = FilesystemAuthorizationLedger()
        scope = ledger.grant_scope(
            root=root,
            root_kind="directory",
            permissions=frozenset({"search_metadata", "read_text", "create", "edit"}),
        )
        created = service.write_text(
            ledger,
            scope_id=scope.scope_id,
            relative_path="source.txt",
            content="alpha\nbeta\n",
        )
        read = service.read_text(
            ledger,
            scope_id=scope.scope_id,
            relative_path="source.txt",
        )
        patched = service.apply_patch(
            ledger,
            scope_id=scope.scope_id,
            relative_path="source.txt",
            expected_sha256=str(read["sha256"]),
            patch=(
                "*** Begin Patch\n*** Update File: source.txt\n@@\n alpha\n-beta\n+gamma\n"
                "*** End Patch\n"
            ),
        )
        binary = root / "source.bin"
        binary.write_bytes(bytes(range(256)))
        copied = service.copy(
            ledger,
            source_scope_id=scope.scope_id,
            source_path="source.bin",
            destination_scope_id=scope.scope_id,
            destination_path="copy.bin",
        )
        delete_action = ApprovalAction(
            action_id="doctor-delete",
            action="delete",
            target=(root / "copy.bin").resolve(),
        )
        ledger.grant_action(delete_action)
        service.delete(
            ledger,
            scope_id=scope.scope_id,
            relative_path="copy.bin",
            action_id=delete_action.action_id,
        )
        return {
            "created_sha256": created["sha256"],
            "patched_sha256": patched["sha256"],
            "binary_sha256": copied["sha256"],
            "deleted": not (root / "copy.bin").exists(),
        }


def _smoke_boot_observations() -> str:
    """Round-trip fresh machine-bound evidence without exposing either observation."""
    if sys.platform != "win32":
        return "not_applicable"
    from agent.command_runtime.lifecycle.boot import (
        capture_boot_observation,
        compare_boot_observations,
    )

    first = capture_boot_observation()
    second = capture_boot_observation()
    if first is None or second is None:
        raise RuntimeError("Windows kernel boot observation unavailable")
    if compare_boot_observations(first, second) != "same":
        raise RuntimeError("Windows kernel boot observations did not confirm the same boot")
    return "same"


def _smoke_sandbox_recovery() -> dict[str, Any]:
    """Exercise frozen coordinator imports and no-replay behavior without UAC."""
    from agent.command_runtime.recovery import SandboxRecovery

    attempts = 0
    repairs = 0

    def repair(check: Any) -> None:
        nonlocal repairs
        check()
        repairs += 1

    def action() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError("known pre-start fixture rejection")
        return "continued"

    recovery = SandboxRecovery(
        ready=lambda: True,
        idle=lambda: True,
        repair=repair,
        retryable=lambda exc: isinstance(exc, ValueError),
    )
    try:
        if recovery.run(action) != "continued" or attempts != 2 or repairs != 1:
            raise RuntimeError("frozen sandbox continuation failed")
        try:
            recovery.run(lambda: (_ for _ in ()).throw(ConnectionError("unknown start")))
        except ConnectionError:
            pass
        else:
            raise RuntimeError("ambiguous start was replayed")
        if repairs != 1:
            raise RuntimeError("ambiguous start triggered provisioning")
        return {
            "safe_continuation": True,
            "unknown_not_replayed": True,
            "boot_observations": _smoke_boot_observations(),
        }
    finally:
        recovery.close()


def _smoke_command_runtime() -> dict[str, Any]:
    """Exercise the packaged official exec-server without network or an LLM."""

    from agent.approvals import ApprovalBroker
    from agent.command_runtime import (
        CommandApprovalDecision,
        CommandRuntime,
        ExecCommandTool,
        TerminateCommandTool,
        verify_codex_executable,
    )
    from agent.command_runtime.runtime import sandbox_context
    from agent.command_runtime.tools import (
        COMMAND_RUN_CONTEXT_ARG,
        COMMAND_RUN_ID_ARG,
        COMMAND_SESSION_ID_ARG,
        COMMAND_SKILL_SNAPSHOT_ARG,
        COMMAND_SURFACE_ARG,
        COMMAND_TOOL_CALL_ID_ARG,
    )
    from agent.execution_environment import (
        EnvironmentStatus,
        ExecutionEnvironmentManager,
        PythonEnvironmentProvider,
    )
    from agent.skills.models import (
        ActivatedSkill,
        RenderedSkillCatalog,
        SkillCatalogSnapshot,
        SkillRecord,
        SkillTurnSnapshot,
    )
    from agent.tool_runtime import ToolRunContext

    executable_value = os.environ.get("AGENT_FRIEND_CODEX_EXECUTABLE", "").strip()
    if not executable_value:
        return {"status": "not-injected", "runtime_exercised": False}
    codex_home_value = os.environ.get("AGENT_FRIEND_COMMAND_RUNTIME_CODEX_HOME", "").strip()
    if not codex_home_value:
        raise RuntimeError("packaged command runtime CODEX_HOME was not injected")
    execution_root_value = os.environ.get("AGENT_FRIEND_COMMAND_RUNTIME_EXECUTION_ROOT", "").strip()
    if not execution_root_value:
        raise RuntimeError("packaged command runtime execution root was not injected")
    environment_root = os.environ.get("AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT", "").strip()
    if not environment_root:
        raise RuntimeError("packaged command runtime Python environment was not injected")
    base_root = Path(environment_root).resolve() / "python" / "base"
    executable = verify_codex_executable(Path(executable_value))
    from agent.command_runtime.vendor import probe_setup_helper

    helper_probe = probe_setup_helper(executable)
    if helper_probe["status"] not in {"ready", "not_applicable"}:
        raise RuntimeError(f"packaged sandbox helper cannot load: {helper_probe}")
    with tempfile.TemporaryDirectory(prefix="agent-friend-command-smoke-") as temp_dir:
        root = Path(temp_dir).resolve()
        provider = PythonEnvironmentProvider.from_runtime(
            data_root=root / "environment-data", environment_root=Path(environment_root)
        )
        runtime = CommandRuntime(
            executable,
            codex_home=Path(codex_home_value),
            execution_root=Path(execution_root_value),
            diagnostics_path=root / "command-runtime-diagnostics.json",
        )
        command_env = {
            key: value
            for key, value in os.environ.items()
            if key.upper()
            in {
                "PATH",
                "PATHEXT",
                "SYSTEMROOT",
                "SYSTEMDRIVE",
                "WINDIR",
                "COMSPEC",
                "TEMP",
                "TMP",
                "USERPROFILE",
                "HOMEDRIVE",
                "HOMEPATH",
                "APPDATA",
                "LOCALAPPDATA",
            }
        }
        sandbox = sandbox_context(
            workdir=root,
            writable=True,
            additional_roots=(),
            network_enabled=False,
        )
        manager = ExecutionEnvironmentManager([provider])
        try:
            if os.name == "nt":
                # Exercise the exact repair verifier in the frozen runtime. A
                # failed check must not silently reprovision shared accounts.
                with runtime._recovery.bypass():
                    runtime._probe_windows_sandbox()
            process = runtime.start_process(
                argv=(
                    os.environ["COMSPEC"],
                    "/D",
                    "/S",
                    "/C",
                    "if defined SystemDrive (echo frozen-command-ok) else exit /b 17",
                ),
                workdir=root,
                env=command_env,
                mode="buffered",
                session_id="doctor",
                run_id="doctor-buffered",
                tool_call_id="doctor-buffered",
                sandbox=sandbox,
            )
            finished = runtime.wait(
                process.process_id,
                session_id="doctor",
                run_id="doctor-buffered",
                timeout_seconds=30,
            )
            if not finished.terminal():
                runtime.terminate(
                    process.process_id,
                    session_id="doctor",
                    run_id="doctor-buffered",
                    reason="timeout",
                )
                raise RuntimeError("packaged buffered command did not finish")
            if finished.exit_code != 0 or b"frozen-command-ok" not in finished.stdout_tail:
                raise RuntimeError(
                    "packaged buffered command failed: "
                    + finished.stderr_tail.decode("utf-8", errors="replace")
                )

            host_user = runtime.start_process(
                argv=(
                    os.environ["COMSPEC"],
                    "/D",
                    "/S",
                    "/C",
                    "echo frozen-host-user-ok",
                ),
                workdir=root,
                env=dict(os.environ),
                mode="buffered",
                session_id="doctor",
                run_id="doctor-host-user",
                tool_call_id="doctor-host-user",
                sandbox=None,
            )
            host_user = runtime.wait(
                host_user.process_id,
                session_id="doctor",
                run_id="doctor-host-user",
                timeout_seconds=30,
            )
            if (
                host_user.exit_code != 0
                or host_user.sandbox_type != "none"
                or b"frozen-host-user-ok" not in host_user.stdout_tail
            ):
                raise RuntimeError(
                    "packaged host-user command failed: "
                    + json.dumps(host_user.to_dict(), ensure_ascii=False)
                )

            streaming = runtime.start_process(
                argv=(os.environ["COMSPEC"], "/D", "/Q"),
                workdir=root,
                env=command_env,
                mode="streaming",
                session_id="doctor",
                run_id="doctor-streaming",
                tool_call_id="doctor-streaming",
                sandbox=sandbox,
            )
            runtime.write(
                streaming.process_id,
                session_id="doctor",
                run_id="doctor-streaming",
                chunk=b"echo frozen-streaming-ok\r\nexit\r\n",
            )
            streaming_finished = runtime.wait(
                streaming.process_id,
                session_id="doctor",
                run_id="doctor-streaming",
                timeout_seconds=30,
            )
            if (
                not streaming_finished.terminal()
                or streaming_finished.exit_code != 0
                or b"frozen-streaming-ok" not in streaming_finished.pty_tail
            ):
                raise RuntimeError("packaged streaming command or stdin failed")

            denied_path = root / "denied.txt"
            denied = runtime.start_process(
                argv=(
                    os.environ["COMSPEC"],
                    "/D",
                    "/S",
                    "/C",
                    f"echo forbidden>{denied_path.name}",
                ),
                workdir=root,
                env=command_env,
                mode="buffered",
                session_id="doctor",
                run_id="doctor-read-only",
                tool_call_id="doctor-read-only",
                sandbox=sandbox_context(
                    workdir=root,
                    writable=False,
                    additional_roots=(),
                    network_enabled=False,
                ),
            )
            denied_finished = runtime.wait(
                denied.process_id,
                session_id="doctor",
                run_id="doctor-read-only",
                timeout_seconds=30,
            )
            if denied_finished.exit_code == 0 or denied_path.exists():
                raise RuntimeError("packaged read-only sandbox allowed a write")

            # Warm global validation separately, leaving the command's own session untouched.
            warm = manager.snapshot_for_tool("doctor-warmup", "warmup", timeout_seconds=300)
            manager.release_run("doctor-warmup", "warmup")
            warm_python = warm.provider("python")
            if warm_python is None or warm_python.status is not EnvironmentStatus.READY:
                raise RuntimeError(f"managed Python warmup failed: {warm.public_summary()}")
            default_context = ToolRunContext.create("")
            default_broker = ApprovalBroker()
            default_tool = ExecCommandTool(
                runtime,
                default_broker,
                session_workspaces_root=root / "session-workspaces",
                execution_environment_manager=manager,
            )
            default_results: list[Any] = []
            default_thread = threading.Thread(
                target=lambda: default_results.append(
                    default_tool.invoke(
                        {
                            "argv": [
                                "python",
                                "-I",
                                "-B",
                                "-c",
                                "import sys, pypdf; from pathlib import Path; "
                                "Path('session-cwd.txt').write_text('frozen-session-cwd-ok'); "
                                "print(sys.executable)",
                            ],
                            "access": {"filesystem": "read_write"},
                            "reason": "verify the frozen session-managed command directory",
                            COMMAND_SESSION_ID_ARG: "doctor-default-cwd",
                            COMMAND_RUN_ID_ARG: "doctor-default-cwd",
                            COMMAND_TOOL_CALL_ID_ARG: "doctor-default-cwd",
                            COMMAND_SURFACE_ARG: "desktop_chat",
                            COMMAND_RUN_CONTEXT_ARG: default_context,
                        }
                    )
                ),
                daemon=True,
            )
            default_thread.start()
            try:
                deadline = time.monotonic() + 10
                default_pending = ()
                while time.monotonic() < deadline:
                    default_pending = default_broker.pending(kind="command")
                    if default_pending:
                        break
                    time.sleep(0.01)
                if not default_pending:
                    raise RuntimeError("packaged default-cwd command did not request approval")
                default_request = default_pending[0]
                if default_request.details.cwd_source != "session_managed":
                    raise RuntimeError("packaged command did not select the session-managed cwd")
                managed = default_request.details.managed_command
                if (
                    managed is None
                    or base_root not in managed.read_only_roots
                    or managed.writable_roots
                ):
                    raise RuntimeError("packaged Python command did not select the read-only base")
                if not default_broker.decide(
                    default_request.request_id,
                    CommandApprovalDecision(allow=True),
                    session_id="doctor-default-cwd",
                    run_id="doctor-default-cwd",
                    expected_kind="command",
                ):
                    raise RuntimeError("packaged default-cwd command approval was rejected")
                default_thread.join(timeout=40)
                if default_thread.is_alive() or not default_results:
                    raise RuntimeError("packaged default-cwd command did not finish")
                default_payload = json.loads(default_results[0].text)
                default_marker = Path(default_request.details.workdir) / "session-cwd.txt"
                if (
                    default_payload.get("status") != "exited"
                    or default_payload.get("exit_code") != 0
                    or default_payload.get("sandbox_type") in {None, "none"}
                    or default_payload.get("execution_environment", {}).get("environment_revision")
                    != 0
                    or Path(default_payload.get("stdout", "").strip()) != base_root / "python.exe"
                    or not default_marker.is_file()
                ):
                    raise RuntimeError(
                        "packaged session-managed cwd command failed: "
                        + json.dumps(default_payload, ensure_ascii=False)
                    )
            finally:
                default_context.close_commands()

            # The approved command above has prepared this managed Python's ordinary sandbox
            # read/execute access. The frozen worker must still qualify its own executable.
            workspace_maintenance: dict[str, Any] = {"status": "source-mode"}
            if getattr(sys, "frozen", False):
                from capability_smoke.workspace_maintenance import run_workspace_smoke

                workspace_maintenance = run_workspace_smoke(
                    executable, Path(codex_home_value), base_root / "python.exe", command_env
                )
                workspace_maintenance["buildIdentity"] = _build_identity()
            read_only_context = ToolRunContext.create("")
            read_only_broker = ApprovalBroker()
            read_only_tool = ExecCommandTool(
                runtime,
                read_only_broker,
                session_workspaces_root=root / "session-workspaces",
            )
            read_only_results: list[Any] = []
            read_only_thread = threading.Thread(
                target=lambda: read_only_results.append(
                    read_only_tool.invoke(
                        {
                            "cmd": "echo forbidden>session-cwd-denied.txt",
                            "reason": "verify a fresh session-managed cwd remains read-only",
                            COMMAND_SESSION_ID_ARG: "doctor-default-cwd-read-only",
                            COMMAND_RUN_ID_ARG: "doctor-default-cwd-read-only",
                            COMMAND_TOOL_CALL_ID_ARG: "doctor-default-cwd-read-only",
                            COMMAND_SURFACE_ARG: "desktop_chat",
                            COMMAND_RUN_CONTEXT_ARG: read_only_context,
                        }
                    )
                ),
                daemon=True,
            )
            read_only_thread.start()
            try:
                deadline = time.monotonic() + 10
                read_only_pending = ()
                while time.monotonic() < deadline:
                    read_only_pending = read_only_broker.pending(kind="command")
                    if read_only_pending:
                        break
                    time.sleep(0.01)
                if not read_only_pending:
                    raise RuntimeError(
                        "packaged read-only default-cwd command did not request approval"
                    )
                read_only_request = read_only_pending[0]
                if read_only_request.details.cwd_source != "session_managed":
                    raise RuntimeError(
                        "packaged read-only command did not select the session-managed cwd"
                    )
                if not read_only_broker.decide(
                    read_only_request.request_id,
                    CommandApprovalDecision(allow=True),
                    session_id="doctor-default-cwd-read-only",
                    run_id="doctor-default-cwd-read-only",
                    expected_kind="command",
                ):
                    raise RuntimeError(
                        "packaged read-only default-cwd command approval was rejected"
                    )
                read_only_thread.join(timeout=40)
                if read_only_thread.is_alive() or not read_only_results:
                    raise RuntimeError("packaged read-only default-cwd command did not finish")
                read_only_payload = json.loads(read_only_results[0].text)
                read_only_marker = (
                    Path(read_only_request.details.workdir) / "session-cwd-denied.txt"
                )
                if read_only_payload.get("exit_code") == 0 or read_only_marker.exists():
                    raise RuntimeError(
                        "packaged fresh session-managed read-only sandbox allowed a write: "
                        + json.dumps(read_only_payload, ensure_ascii=False)
                    )
            finally:
                read_only_context.close_commands()

            package = root / "skill-package"
            package.mkdir()
            skill_md = package / "SKILL.md"
            skill_md.write_text(
                "---\nname: frozen-smoke\ndescription: frozen smoke\n---\n",
                encoding="utf-8",
            )
            skill_script = package / "run.cmd"
            skill_script.write_text("@echo skill-original\n", encoding="utf-8")
            record = SkillRecord(
                id="skill_frozen_smoke",
                source="personal",
                name="frozen-smoke",
                description="frozen smoke",
                entry_path=skill_md,
                canonical_entry_path=skill_md,
                package_root=package,
                version="f" * 64,
                frontmatter={},
            )
            activation = ActivatedSkill(
                record=record,
                contents=skill_md.read_text(encoding="utf-8"),
                version=record.version,
            )
            catalog = SkillCatalogSnapshot(
                generation=1,
                fingerprint="c" * 64,
                entries=(record,),
            )
            turn_snapshot = SkillTurnSnapshot(
                catalog=catalog,
                rendered_catalog=RenderedSkillCatalog(
                    content="",
                    fingerprint=catalog.fingerprint,
                    budget_profile="frozen-smoke",
                ),
                activations=(activation,),
            )
            context = ToolRunContext.create("")
            broker = ApprovalBroker()
            tool = ExecCommandTool(runtime, broker)
            result_box: list[Any] = []
            invoke_args = {
                "cmd": "run.cmd",
                "skill": {"skill_id": record.id, "entry": "run.cmd", "workdir": "."},
                "reason": "verify the frozen governed Skill command path",
                COMMAND_SESSION_ID_ARG: "doctor",
                COMMAND_RUN_ID_ARG: "doctor-skill",
                COMMAND_TOOL_CALL_ID_ARG: "doctor-skill",
                COMMAND_SURFACE_ARG: "desktop_chat",
                COMMAND_RUN_CONTEXT_ARG: context,
                COMMAND_SKILL_SNAPSHOT_ARG: turn_snapshot,
            }
            skill_thread = threading.Thread(
                target=lambda: result_box.append(tool.invoke(invoke_args)),
                daemon=True,
            )
            skill_thread.start()
            try:
                deadline = time.monotonic() + 10
                pending = ()
                while time.monotonic() < deadline:
                    pending = broker.pending(kind="command")
                    if pending:
                        break
                    time.sleep(0.01)
                if not pending:
                    raise RuntimeError("packaged Skill command did not request approval")
                request = pending[0]
                if request.details.skill is None:
                    raise RuntimeError("packaged Skill command lost its structured binding")
                skill_script.write_text("@echo skill-replaced\n", encoding="utf-8")
                if not broker.decide(
                    request.request_id,
                    CommandApprovalDecision(allow=True),
                    session_id="doctor",
                    run_id="doctor-skill",
                    expected_kind="command",
                ):
                    raise RuntimeError("packaged Skill command approval was rejected")
                skill_thread.join(timeout=40)
                if skill_thread.is_alive() or not result_box:
                    raise RuntimeError("packaged Skill command did not finish")
                skill_payload = json.loads(result_box[0].text)
                skill_output = str(skill_payload.get("stdout", ""))
                if (
                    skill_payload.get("status") != "exited"
                    or skill_payload.get("exit_code") != 0
                    or "skill-original" not in skill_output
                    or "skill-replaced" in skill_output
                ):
                    raise RuntimeError(
                        "packaged Skill Tool path did not preserve snapshot identity: "
                        + json.dumps(
                            {"tool_result": skill_payload, "diagnostics": runtime.diagnostics()},
                            ensure_ascii=True,
                        )
                    )
                skill_fingerprint = request.details.skill.fingerprint
            finally:
                context.close_commands()

            child_script = root / "child.cmd"
            child_marker = root / "escaped-child.txt"
            child_script.write_text(
                "@echo off\nping -n 6 127.0.0.1 >nul\necho escaped>escaped-child.txt\n",
                encoding="utf-8",
            )
            long_process = runtime.start_process(
                argv=(
                    os.environ["COMSPEC"],
                    "/D",
                    "/S",
                    "/C",
                    'start "" /B cmd.exe /D /S /C child.cmd & ping -n 30 127.0.0.1 >nul',
                ),
                workdir=root,
                env=command_env,
                mode="streaming",
                session_id="doctor",
                run_id="doctor-cancel",
                tool_call_id="doctor-cancel",
                sandbox=sandbox,
            )
            time.sleep(0.5)
            cancel_context = ToolRunContext.create("")
            cancel_context.register_command_handle(
                long_process.process_id,
                lambda reason: runtime.terminate(
                    long_process.process_id,
                    session_id="doctor",
                    run_id="doctor-cancel",
                    reason=reason,
                    wait_for_terminal_seconds=0,
                ),
            )
            termination = TerminateCommandTool(runtime).invoke(
                {
                    "process_id": long_process.process_id,
                    COMMAND_SESSION_ID_ARG: "doctor",
                    COMMAND_RUN_ID_ARG: "doctor-cancel",
                    COMMAND_TOOL_CALL_ID_ARG: "doctor-terminate",
                    COMMAND_RUN_CONTEXT_ARG: cancel_context,
                }
            )
            termination_payload = json.loads(termination.text)
            cancel_context.close_commands()
            if (
                termination.is_error
                or termination_payload.get("status") != "cancelled"
                or termination_payload.get("terminal_reason") != "agent_requested"
            ):
                raise RuntimeError("packaged Agent termination Tool failed: " + termination.text)
            time.sleep(6)
            if child_marker.exists():
                raise RuntimeError("packaged command cancellation left a child process running")
            return {
                "versioned_payload": executable.name,
                "windows_repair_probe": os.name == "nt",
                "sandbox_type": finished.sandbox_type,
                "buffered_output": "frozen-command-ok",
                "host_user": True,
                "streaming_input": True,
                "read_only_write_denied": True,
                "session_managed_cwd": True,
                "managed_python_sandboxed": True,
                "managed_python_revision": 0,
                "restricted_workspace_maintenance": workspace_maintenance,
                "session_managed_read_only": True,
                "skill_snapshot_fingerprint": skill_fingerprint,
                "skill_tool_path": True,
                "cancelled": True,
                "agent_termination_tool": True,
                "child_tree_cleaned": True,
            }
        finally:
            manager.close()
            runtime.close()


def _stop_desktop_launch_fixture(directory: Path, *, timeout_ms: int = 5000) -> None:
    """Wait for the owned fixture's OS exit, not its pre-exit file marker."""
    import ctypes
    from ctypes import wintypes

    marker = directory / "started.json"
    if not marker.exists():
        (directory / "stop").touch()
        return
    pid = int(json.loads(marker.read_text(encoding="utf-8"))["pid"])
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE only
    error = ctypes.get_last_error() if not handle else 0
    try:
        (directory / "stop").touch()
        if not handle:
            if error == 87:  # ERROR_INVALID_PARAMETER: fixture has already exited
                return
            raise ctypes.WinError(error)
        result = kernel.WaitForSingleObject(handle, timeout_ms)
        if result == 258:  # WAIT_TIMEOUT
            raise TimeoutError("desktop launch fixture did not exit after stop")
        if result != 0:  # WAIT_OBJECT_0
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if handle:
            kernel.CloseHandle(handle)


def _smoke_desktop_applications() -> dict[str, Any]:
    """Exercise the staged native protocol through the frozen tool, with no user app."""
    from agent.approvals import ApprovalBroker
    from agent.command_runtime.models import CommandApprovalDecision
    from agent.command_runtime.tools import (
        COMMAND_EXECUTION_CHECKPOINT_ARG,
        COMMAND_RUN_ID_ARG,
        COMMAND_SESSION_ID_ARG,
        COMMAND_SURFACE_ARG,
        COMMAND_TOOL_CALL_ID_ARG,
    )
    from agent.desktop_applications import LaunchDesktopApplicationTool, NativeApplicationLauncher
    from agent.sessions.tool_execution_evidence import ToolExecutionEvidenceStore

    launcher_path = os.environ.get("AGENT_FRIEND_APP_LAUNCHER")
    fixture_path = os.environ.get("AGENT_FRIEND_APP_LAUNCH_FIXTURE")
    if not launcher_path or not fixture_path:
        raise RuntimeError("desktop application smoke inputs are unavailable")
    launcher = NativeApplicationLauncher(Path(launcher_path), build_identity=BUILD_IDENTITY_JSON)
    with tempfile.TemporaryDirectory(prefix="agent-friend-app-launch-smoke-") as temp_dir:
        directory = Path(temp_dir)
        broker = ApprovalBroker()

        def approve(request: dict[str, object]) -> None:
            if request["status"] == "pending":
                broker.decide(str(request["request_id"]), CommandApprovalDecision(True))

        broker.add_listener(approve)
        store = ToolExecutionEvidenceStore(directory / "evidence")
        tool = LaunchDesktopApplicationTool(launcher, broker, store)
        checkpoints: list[tuple[object, ...]] = []
        args = {
            "executable_path": fixture_path,
            "arguments": [str(directory), "", "space value", 'quote"value', "trailing\\"],
            "working_directory": str(directory),
            "reason": "本地冻结能力测试",
            COMMAND_SESSION_ID_ARG: "doctor",
            COMMAND_RUN_ID_ARG: "desktop-launch",
            COMMAND_TOOL_CALL_ID_ARG: "fixture",
            COMMAND_SURFACE_ARG: "desktop_chat",
            COMMAND_EXECUTION_CHECKPOINT_ARG: lambda *values: checkpoints.append(values),
        }
        marker = directory / "started.json"
        try:
            result = json.loads(tool.invoke(args).text)
            if result.get("status") != "accepted" or not checkpoints:
                raise RuntimeError(f"desktop fixture launch failed: {result}")
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            observed = json.loads(marker.read_text(encoding="utf-8"))
            if observed["arguments"] != args["arguments"][1:]:
                raise RuntimeError("frozen launcher argument roundtrip failed")
            if json.loads(tool.invoke(args).text)["launch_id"] != result["launch_id"]:
                raise RuntimeError("launch replay guard failed")
            if store.application_launch_diagnostics()["records"] == []:
                raise RuntimeError("launch diagnostics missing")
        finally:
            _stop_desktop_launch_fixture(directory)
    return {
        "staged_helper_identity": True,
        "explorer_dispatch": True,
        "argument_roundtrip": True,
        "durable_evidence": True,
        "readiness": "fixture_only",
    }


def _smoke_computer_driver() -> dict[str, Any]:
    """Start only the product driver and check stdio MCP discovery without desktop calls."""
    from agent.computer_use.vendor import DRIVER_VERSION, driver_executable

    if not getattr(sys, "frozen", False) and not os.environ.get(
        "AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT"
    ):
        return {"status": "not-configured", "source_mode": True}
    executable = driver_executable()
    if executable is None:
        raise RuntimeError("Cua Driver is missing or did not match the pinned Windows release")
    from agent.computer_use.transport import check_driver

    check_driver(executable)
    return {"version": DRIVER_VERSION, "stdio_discovery": True}


def _doctor() -> int:
    from unittest.mock import patch

    checks: dict[str, dict[str, Any]] = {}
    modules = (
        "agent",
        "agent_bridge",
        "llm_providers",
        "memory",
        "runtime_config",
        "voice_bridge",
        "keyring",
        "jsonschema",
        "onnxruntime",
        "qqbot_agent_sdk",
        "sqlite_vec",
        "tokenizers",
    )
    # The provider imports LiteLLM, which otherwise downloads pricing data at import.
    with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
        for name in modules:
            try:
                importlib.import_module(name)
            except Exception as exc:
                checks[f"module:{name}"] = {"ok": False, "error": str(exc)}
            else:
                checks[f"module:{name}"] = {"ok": True}

    resource_loaders = {
        "persona": lambda: files("agent.personas").joinpath("default.md"),
        "prompt": lambda: files("agent.prompt_sections").joinpath("project_identity.md"),
        "memory_prompt": lambda: (
            Path(importlib.import_module("memory").__file__).resolve().parent
            / "extraction"
            / "prompts"
            / "extract.md"
        ),
    }
    for name, load_resource in resource_loaders.items():
        try:
            resource = load_resource()
            content = resource.read_text(encoding="utf-8")
        except Exception as exc:
            checks[f"resource:{name}"] = {"ok": False, "error": str(exc)}
        else:
            checks[f"resource:{name}"] = {"ok": bool(content.strip())}

    try:
        from agent.tools.builtin.web_fetch.html import extract_static_html

        page = extract_static_html(
            """
            <html><body>
              <main><p>agent-friend frozen HTML extraction smoke</p></main>
              <a href="/evidence">Evidence link</a>
            </body></html>
            """,
            requested_url="https://example.com/start",
            final_url="https://example.com/start",
        )
        html_ok = (
            "frozen HTML extraction smoke" in page.text
            and len(page.links) == 1
            and page.links[0].url == "https://example.com/evidence"
        )
    except Exception as exc:
        checks["capability:web_fetch_static_html"] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    else:
        checks["capability:web_fetch_static_html"] = {
            "ok": html_ok,
            "content_chars": len(page.text),
            "link_count": len(page.links),
        }

    try:
        schema_details = _smoke_tool_schema_validation()
        schema_details["model_connections"] = _smoke_model_connections()
    except Exception as exc:
        checks["capability:tool_schema_validation"] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    else:
        checks["capability:tool_schema_validation"] = {"ok": True, **schema_details}

    try:
        from capability_smoke.responses_websocket import run_responses_websocket_smoke

        websocket_details = run_responses_websocket_smoke()
    except Exception as exc:
        checks["capability:responses_websocket"] = {"ok": False, "error_type": type(exc).__name__}
    else:
        checks["capability:responses_websocket"] = {"ok": True, **websocket_details}

    try:
        diagnostic_details = _smoke_diagnostic_evidence()
    except Exception as exc:
        checks["capability:diagnostic_evidence"] = {"ok": False, "error": str(exc)}
    else:
        checks["capability:diagnostic_evidence"] = {"ok": True, **diagnostic_details}

    try:
        image_details = _smoke_image_reading()
    except Exception as exc:
        checks["capability:image_reading"] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    else:
        checks["capability:image_reading"] = {"ok": True, **image_details}

    try:
        scheduled_task_details = _smoke_scheduled_tasks()
    except Exception as exc:
        checks["capability:scheduled_tasks"] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    else:
        checks["capability:scheduled_tasks"] = {"ok": True, **scheduled_task_details}

    try:
        skill_details = _smoke_skill_catalog()
    except Exception as exc:
        checks["capability:skill_catalog_hot_reload"] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    else:
        checks["capability:skill_catalog_hot_reload"] = {"ok": True, **skill_details}

    try:
        file_details = _smoke_session_files()
    except Exception as exc:
        checks["capability:session_files"] = {"ok": False, "error": str(exc)}
    else:
        checks["capability:session_files"] = {"ok": True, **file_details}

    try:
        workspace_details = _smoke_workspace_maintenance()
    except Exception as exc:
        checks["capability:workspace_maintenance"] = {"ok": False, "error": str(exc)}
    else:
        checks["capability:workspace_maintenance"] = {"ok": True, **workspace_details}

    try:
        filesystem_details = _smoke_filesystem_tools()
    except Exception as exc:
        checks["capability:governed_filesystem"] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    else:
        checks["capability:governed_filesystem"] = {
            "ok": bool(filesystem_details.get("deleted")),
            **filesystem_details,
        }

    try:
        from capability_smoke.product_info import run_product_info_smoke

        product_info_details = run_product_info_smoke()
    except Exception as exc:
        checks["capability:product_info"] = {"ok": False, "error_type": type(exc).__name__}
    else:
        checks["capability:product_info"] = {"ok": True, **product_info_details}

    try:
        from capability_smoke.qq_approvals import run_qq_approval_smoke

        qq_approval_details = run_qq_approval_smoke()
    except Exception as exc:
        checks["capability:qq_approvals"] = {"ok": False, "error_type": type(exc).__name__}
    else:
        checks["capability:qq_approvals"] = {"ok": True, **qq_approval_details}

    try:
        from capability_smoke.companionship import run_companionship_smoke

        companionship_details = run_companionship_smoke()
    except Exception as exc:
        checks["capability:autonomous_companionship"] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    else:
        checks["capability:autonomous_companionship"] = {"ok": True, **companionship_details}

    try:
        from capability_smoke.memory_maintenance import run_memory_maintenance_smoke

        memory_maintenance_details = run_memory_maintenance_smoke()
    except Exception as exc:
        checks["capability:memory_maintenance"] = {"ok": False, "error_type": type(exc).__name__}
    else:
        checks["capability:memory_maintenance"] = {"ok": True, **memory_maintenance_details}

    try:
        recovery_details = _smoke_sandbox_recovery()
    except Exception as exc:
        checks["capability:sandbox_recovery"] = {"ok": False, "error": str(exc)}
    else:
        checks["capability:sandbox_recovery"] = {"ok": True, **recovery_details}

    try:
        command_details = _smoke_command_runtime()
    except Exception as exc:
        checks["capability:governed_command_runtime"] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    else:
        checks["capability:governed_command_runtime"] = {"ok": True, **command_details}

    try:
        application_details = _smoke_desktop_applications()
    except Exception as exc:
        checks["capability:desktop_application_launch"] = {"ok": False, "error": str(exc)}
    else:
        checks["capability:desktop_application_launch"] = {"ok": True, **application_details}

    try:
        driver_details = _smoke_computer_driver()
    except Exception as exc:
        checks["capability:computer_use_driver"] = {"ok": False, "error": str(exc)}
    else:
        checks["capability:computer_use_driver"] = {"ok": True, **driver_details}

    try:
        managed_environment_details = _smoke_managed_execution_environment()
    except Exception as exc:
        checks["capability:managed_execution_python"] = {
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    else:
        checks["capability:managed_execution_python"] = {
            "ok": True,
            **managed_environment_details,
        }

    model_dir = os.environ.get("AGENT_FRIEND_MEMORY_MODEL_DIR", "").strip()
    if model_dir:
        model_path = Path(model_dir)
        checks["memory_model"] = {
            "ok": model_path.is_dir() and any(model_path.iterdir()),
            "path": str(model_path),
        }
        try:
            from memory.search.vector import (
                OnnxEmbeddingProvider,
                SqliteVecIndex,
                VectorFilters,
                VectorRecord,
            )

            provider = OnnxEmbeddingProvider(
                model_path / "onnx" / "model_quantized.onnx",
                model_path / "tokenizer.json",
            )
            vector = provider.embed(["打包运行时记忆检索自检"])[0]
            with tempfile.TemporaryDirectory(prefix="agent-friend-memory-smoke-") as temp_dir:
                index = SqliteVecIndex(Path(temp_dir) / "index.db", dimension=len(vector))
                try:
                    index.upsert(
                        "doctor",
                        [
                            VectorRecord(
                                evidence_id="packaged-smoke",
                                vector=vector,
                                owner_user_id="doctor",
                                persona_id="default",
                                kind="semantic",
                            )
                        ],
                    )
                    hits = index.search(
                        vector,
                        filters=VectorFilters(generation_id="doctor", owner_user_id="doctor"),
                        limit=1,
                    )
                finally:
                    index.close()
            checks["memory_native_query"] = {
                "ok": bool(hits and hits[0].evidence_id == "packaged-smoke"),
                "dimension": len(vector),
            }
        except Exception as exc:
            checks["memory_native_query"] = {"ok": False, "error": str(exc)}
    else:
        checks["memory_model"] = {"ok": True, "status": "not-configured"}

    ok = all(item["ok"] for item in checks.values())
    print(
        json.dumps(
            {"ok": ok, "runtime_root": str(_runtime_root()), "checks": checks},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if ok else 1


def _smoke_managed_execution_environment() -> dict[str, Any]:
    from agent.execution_environment import EnvironmentStatus, PythonEnvironmentProvider
    from agent.execution_environment.validation import verify_files

    configured_root = os.environ.get("AGENT_FRIEND_EXECUTION_ENVIRONMENT_ROOT", "").strip()
    if not configured_root:
        return {"status": "not-configured", "source_mode": True}
    with tempfile.TemporaryDirectory(prefix="agent-friend-managed-environment-doctor-") as value:
        temporary = Path(value)
        data_root = temporary / "data"
        payload_root = Path(configured_root).resolve() / "python"
        from agent.execution_environment.windows_read_access import prepare_read_access

        acl_probe = temporary / "acl-probe"
        acl_probe.mkdir()
        prepare_read_access([acl_probe])
        prepare_read_access([acl_probe])
        provider = PythonEnvironmentProvider.from_runtime(
            data_root=data_root,
            environment_root=Path(configured_root),
        )
        health = provider.prepare_global()
        if health.status is not EnvironmentStatus.READY:
            raise RuntimeError(health.error_code or "managed environment global health failed")
        environment = provider.prepare_session("doctor", health)
        if environment.status is not EnvironmentStatus.READY:
            raise RuntimeError(
                environment.error_code or "managed environment session prepare failed"
            )
        base_python = payload_root / "base" / "python.exe"
        if environment.executable_aliases["python"] != base_python or environment.writable_roots:
            raise RuntimeError("new managed Python session did not use the read-only base")
        script = data_root / "doctor-script.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(
            "import csv,json,sqlite3,ssl,tarfile,zipfile\n"
            "print(json.dumps({'managed': True}, sort_keys=True))\n",
            encoding="utf-8",
        )
        resolved = provider.resolve_command(environment, ("python", str(script)))
        if resolved is None:
            raise RuntimeError("managed Python alias did not resolve")
        script_result = subprocess.run(
            resolved.argv,
            env=resolved.environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=15,
            text=True,
            encoding="utf-8",
        )
        if json.loads(script_result.stdout) != {"managed": True}:
            raise RuntimeError("managed Python standard library smoke returned unexpected output")

        native_details = _smoke_pdf_native_tools(
            Path(configured_root), base_python, environment.environment, temporary
        )
        from capability_smoke.office import run_office_smoke

        office_details = run_office_smoke(base_python, environment.environment, temporary)

        wheel = temporary / "managed_fixture-1.0-py3-none-any.whl"
        _write_doctor_wheel(wheel)
        package = provider.resolve_command(
            environment,
            ("pip", "install", str(wheel)),
        )
        if package is None or package.requires_network:
            raise RuntimeError("managed local wheel command was not normalized offline")
        subprocess.run(
            package.argv,
            env=package.environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=30,
            text=True,
            encoding="utf-8",
        )
        writable_environment = provider.record_command_success(package)
        if writable_environment.executable_aliases["python"] == base_python:
            raise RuntimeError("managed package installation did not select a session environment")
        subprocess.run(
            [
                str(writable_environment.executable_aliases["python"]),
                "-I",
                "-B",
                "-c",
                "import managed_fixture",
            ],
            env=writable_environment.environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=15,
            text=True,
            encoding="utf-8",
        )
        independent = provider.prepare_session("doctor-independent", health)
        independent_python = independent.executable_aliases["python"]
        if independent_python != base_python:
            raise RuntimeError("independent managed Python session did not reuse the base")
        subprocess.run(
            [
                str(independent_python),
                "-I",
                "-B",
                "-c",
                "from importlib.util import find_spec; assert find_spec('managed_fixture') is None",
            ],
            env=independent.environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=15,
        )
        manifest = json.loads((payload_root / "identity.json").read_text(encoding="utf-8"))
        hashed, reused = verify_files(
            payload_root, manifest, provider.identity.identity, data_root / "validation"
        )
        if hashed or reused != len(manifest["files"]):
            raise RuntimeError(
                f"managed Python receipt did not cover the unchanged payload "
                f"(hashed={hashed}, reused={reused}, files={len(manifest['files'])})"
            )
        return {
            "status": environment.status.value,
            "runtime_version": environment.identity.runtime_version,
            "identity": environment.identity.identity[:16],
            "environment_revision": environment.revision,
            "local_wheel": True,
            "read_only_baseline": True,
            "private_wheel_isolated": True,
            "validation_receipt": {"hashed": hashed, "reused": reused},
            "pdf_native_tools": native_details,
            "office_files": office_details,
            "windows_read_access": os.name == "nt",
        }


def _smoke_pdf_native_tools(
    root: Path,
    python: Path,
    environment: dict[str, str],
    workdir: Path,
) -> dict[str, Any]:
    from agent.execution_environment.native import NativeTools

    native = NativeTools(root / "native")
    env = native.apply_environment(environment)
    env.update({"TEMP": str(workdir), "TMP": str(workdir), "TMPDIR": str(workdir)})
    script = (
        "from reportlab.pdfgen import canvas;import pypdf,pdfplumber;"
        "c=canvas.Canvas('probe.pdf');c.drawString(50,780,'agent-friend PDF smoke');"
        "c.showPage();c.save();assert len(pypdf.PdfReader('probe.pdf').pages)==1;"
        "p=pdfplumber.open('probe.pdf');assert 'agent-friend' in p.pages[0].extract_text();p.close()"
    )
    commands = [
        [str(python), "-I", "-B", "-c", script],
        [str(native.resolve("pdftoppm")), "-singlefile", "-png", "probe.pdf", "probe"],
        [str(native.resolve("pdfinfo")), "probe.pdf"],
        [
            str(native.resolve("pwsh")),
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "$ErrorActionPreference='Stop'; Add-Type -AssemblyName System.Drawing; "
            "$image=[System.Drawing.Bitmap]::new(2,2); "
            "$image.Save([IO.Path]::Combine($PWD.Path,'drawing.png')); $image.Dispose(); "
            "$PSVersionTable.PSVersion.ToString()",
        ],
    ]
    outputs = []
    for argv in commands:
        completed = subprocess.run(
            argv,
            env=env,
            cwd=workdir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=30,
        )
        outputs.append(completed.stdout.strip())
    from PIL import Image

    for filename in ("probe.png", "drawing.png"):
        with Image.open(workdir / filename) as image:
            image.verify()
    return {"pdf_render": True, "powershell_version": outputs[-1], "drawing": True}


def _write_doctor_wheel(path: Path) -> None:
    distribution = "managed_fixture-1.0.dist-info"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("managed_fixture/__init__.py", "VALUE = 'doctor'\n")
        bundle.writestr(
            f"{distribution}/METADATA",
            "Metadata-Version: 2.1\nName: managed-fixture\nVersion: 1.0\n",
        )
        bundle.writestr(
            f"{distribution}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: agent-friend-doctor\n"
            "Root-Is-Purelib: true\nTag: py3-none-any\n",
        )
        bundle.writestr(
            f"{distribution}/RECORD",
            "managed_fixture/__init__.py,,\n"
            f"{distribution}/METADATA,,\n"
            f"{distribution}/WHEEL,,\n"
            f"{distribution}/RECORD,,\n",
        )


def _seed_credentials(
    payload_path: Path,
    key_path: Path,
    *,
    store: _CredentialStore | None = None,
) -> int:
    credential_store = store or KeyringSource()
    try:
        credentials = decrypt_credential_seed(payload_path.read_bytes(), key_path.read_bytes())
        count = install_credential_seed(credentials, credential_store)
    except (CredentialSeedError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    cleared = sum(value is None for value in credentials.values())
    print(json.dumps({"ok": True, "installed": count, "cleared": cleared}, ensure_ascii=False))
    return 0


def _credential_status(
    *,
    require_operational: bool,
    store: _CredentialStore | None = None,
) -> int:
    credential_store = store or KeyringSource()
    missing: list[str] = []
    unreadable: list[str] = []
    for name in ALL_CREDENTIAL_NAMES:
        try:
            status = credential_store.status(name)
        except Exception:
            unreadable.append(name)
            continue
        if status.error and not status.configured:
            unreadable.append(name)
        elif not status.configured:
            missing.append(name)
    missing_required = [name for name in missing if name in REQUIRED_CREDENTIAL_NAMES]
    missing_optional = [name for name in missing if name in OPTIONAL_CREDENTIAL_NAMES]
    ok = not unreadable and (not require_operational or not missing_required)
    print(
        json.dumps(
            {
                "ok": ok,
                "configured": len(ALL_CREDENTIAL_NAMES) - len(missing) - len(unreadable),
                "total": len(ALL_CREDENTIAL_NAMES),
                "missing_required": missing_required,
                "missing_optional": missing_optional,
                "unreadable": unreadable,
            },
            ensure_ascii=False,
        )
    )
    return 0 if ok else 2


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="agent-friend-runtime")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("bridge", "voice"):
        subparsers.add_parser(command)
    subparsers.add_parser("doctor")
    subparsers.add_parser("build-identity")
    workspace_parser = subparsers.add_parser("workspace-maintenance")
    workspace_parser.add_argument("--request", type=Path, required=True)
    seed_parser = subparsers.add_parser("seed-credentials")
    seed_parser.add_argument("--payload", type=Path, required=True)
    seed_parser.add_argument("--key-file", type=Path, required=True)
    status_parser = subparsers.add_parser("credential-status")
    status_parser.add_argument("--require-operational", action="store_true")
    args, remaining = parser.parse_known_args(argv)
    if args.command not in {"bridge", "voice"} and remaining:
        parser.error(f"unrecognized arguments: {' '.join(remaining)}")
    args.args = remaining
    return args


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments and arguments[0] in {"doctor", "build-identity"}:
        # The frozen interpreter ignores PYTHONIOENCODING. The package runner reads
        # both pipes as UTF-8, including diagnostics emitted during argument parsing.
        for stream, errors in ((sys.stdout, "strict"), (sys.stderr, "backslashreplace")):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:
                reconfigure(encoding="utf-8", errors=errors)
    args = _parse_args(arguments)
    if args.command == "workspace-maintenance":
        os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
        from agent.session_workspaces.maintenance_worker import main as maintain_workspace

        return maintain_workspace([str(args.request)])
    if args.command == "doctor":
        return _doctor()
    if args.command == "build-identity":
        return _print_build_identity()
    if args.command == "seed-credentials":
        from runtime_config.maintenance import DataAccessError, data_access

        try:
            with data_access():
                return _seed_credentials(args.payload, args.key_file)
        except DataAccessError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 2
    if args.command == "credential-status":
        return _credential_status(require_operational=args.require_operational)
    if BUILD_IDENTITY_JSON:
        os.environ["AGENT_FRIEND_BUILD_IDENTITY_JSON"] = BUILD_IDENTITY_JSON
    if args.command == "bridge":
        from agent_bridge.__main__ import main as bridge_main

        return bridge_main(args.args)
    if args.command == "voice":
        from voice_bridge.__main__ import main as voice_main

        return voice_main(args.args)
    raise AssertionError(f"unhandled command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
