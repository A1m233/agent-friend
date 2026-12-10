"""Exercise the public image and attachment consumers with disposable assets only."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4


def sources(agent: Path) -> list[Path]:
    return [
        agent / name
        for name in (
            "session_files/service.py",
            "session_files/errors.py",
            "session_files/inputs.py",
            "tools/builtin/session_files/tool.py",
            "attachments/store.py",
            "image_reading/service.py",
            "filesystem/service.py",
            "filesystem/models.py",
            "filesystem/policy.py",
            "command_runtime/screenshot_output.py",
            "command_runtime/image_output.py",
            "tools/builtin/view_image/tool.py",
            "skills/service.py",
            "skills/builtin_assets/screenshot/scripts/take_screenshot.ps1",
        )
    ]


def require(ok: object, name: str) -> None:
    if not ok:
        raise RuntimeError("workspace_consumer_" + name)


class Consumers:
    def __init__(self, root: Path, sessions: Any, workspace: Any, sid: str, recovery: Any) -> None:
        from agent.attachments import AttachmentStore
        from agent.session_files import SessionFileService
        from agent.sessions import Event
        from agent.skills.models import SkillSelection
        from agent.skills.service import SkillCatalogService
        from PIL import Image

        self.sid = sid
        self.scope = workspace.plan(sid).path
        self.assets = AttachmentStore(root / "consumer-assets")
        self.files = SessionFileService(
            sessions,
            self.assets,
            workspace.workspaces_root,
            workspace_manager=workspace,
            workspace_recovery=recovery,
        )
        self.skills = SkillCatalogService(
            personal_root=root / "consumer-skills",
            shared_root=root / "consumer-shared",
            watcher_enabled=False,
        )
        self.skills.initialize()
        self.skill = self.skills.begin_turn((SkillSelection("builtin/screenshot"),))
        require(
            not self.skill.activation_issues and len(self.skill.activations) == 1,
            "screenshot_skill",
        )
        self.refs: list[str] = []
        self.uploads: list[Any] = []
        self.delivery: str | None = None
        for index, color in enumerate(("green", "blue")):
            image = io.BytesIO()
            Image.new("RGB", (3, 2), color).save(image, format="PNG")
            _, ref = self.assets.import_image_bytes(
                image.getvalue(), display_name=f"fixture-{index}.png"
            )
            self.uploads.append(ref)
            event = Event(
                uuid=str(uuid4()),
                type="user_message",
                ts=datetime.now(UTC),
                payload={"content": "qualification image", "attachments": [ref.to_dict()]},
            )
            sessions.append_event(sid, event)
            self.refs.append(self.files.files(sid, message_id=event.uuid)[0].file_ref)
        self.cached = self.files.prepare(sid, self.refs[0])

    def bind_recovery(self, recovery: Any, *, reopened_sessions: Any = None) -> None:
        from agent.filesystem import FilesystemService, ProtectedPathPolicy
        from agent.image_reading import ImageReadingService
        from agent.session_files import SessionFileService
        from agent.tools.builtin.view_image import ViewImageTool

        if reopened_sessions is not None:
            self.files = SessionFileService(
                reopened_sessions,
                self.assets,
                recovery.manager.workspaces_root,
                workspace_recovery=recovery,
            )
        self.viewer = ViewImageTool(
            FilesystemService(
                ProtectedPathPolicy(
                    product_roots=(), personal_skill_roots=(), builtin_skill_roots=()
                ),
                workspace_recovery=recovery,
            ),
            ImageReadingService(self.assets),
            self.files,
        )

    def blocked_attachments(self) -> dict[str, object]:
        from agent.attachments import AttachmentError
        from agent.session_files import SessionFileError
        from agent.session_files.inputs import SessionFileInputs
        from agent.tools.builtin.session_files import SessionFilesTool
        from agent.tools.protocol import IMAGE_INPUT_SUPPORTED_ARG

        files = {file.file_ref: file for file in self.files.files(self.sid)}
        require(set(files) == set(self.refs), "attachment_list")
        result = self.viewer.invoke(
            {
                "file_ref": self.refs[0],
                "__agent_friend_current_session_id": self.sid,
                IMAGE_INPUT_SUPPORTED_ARG: True,
            }
        )
        require(not result.is_error and len(result.images) == 1, "view_original")
        original = self.assets.verify(result.images[0].asset_id)
        require(
            hashlib.sha256(original.read_bytes()).hexdigest() == self.uploads[0].sha256,
            "original_bytes",
        )
        cached = self.files.prepare(self.sid, self.refs[0])
        require(cached == self.cached, "cache_reuse")
        expected = {
            "error": "session_workspace_access_denied_recoverable",
            "message": "未创建附件副本，原件仍保留。请用户到桌面端“设置 → 系统权限 → 会话工作区”核对并恢复访问，恢复后再试。",
        }
        try:
            self.files.prepare(self.sid, self.refs[1])
        except SessionFileError as error:
            code = str(error)
            require(code == expected["error"], "new_copy_error")
        else:
            raise RuntimeError("workspace_consumer_unexpected_attachment_publication")
        explicit = SessionFilesTool(self.files).invoke(
            {
                "action": "prepare",
                "file_ref": self.refs[1],
                "__agent_friend_current_session_id": self.sid,
            }
        )
        require(
            explicit.is_error
            and json.loads(explicit.text) == expected
            and (explicit.meta or {}).get("error_kind") == code,
            "explicit_attachment_failure",
        )
        try:
            SessionFileInputs(self.files, self.sid).prepare(files[self.refs[1]].source_message_ref)
        except AttachmentError as error:
            require(
                {"error": error.code, "message": str(error)} == expected,
                "automatic_attachment_failure",
            )
        else:
            raise RuntimeError("workspace_consumer_automatic_attachment_published")
        return {
            "listed": 2,
            "original_image_verified": True,
            "cache_reused": True,
            "new_copy_error": code,
            "automatic_and_explicit": expected,
        }

    def restored_attachment(self) -> dict[str, str]:
        data = self.files.prepare(self.sid, self.refs[1])
        target = Path(data["workspace"]) / data["relative_path"]
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        require(digest == self.uploads[1].sha256 and data["read_only_copy"], "restored_copy")
        return {"sha256": digest, "relative_path": data["relative_path"]}

    def screenshot_request(self) -> dict[str, Any]:
        from agent.command_runtime.tools import COMMAND_SKILL_SNAPSHOT_ARG

        return {
            "cmd": "pwsh.exe -NoProfile -ExecutionPolicy Bypass -File scripts/take_screenshot.ps1 -Region 0,0,64,64",
            "skill": {"entry": "scripts/take_screenshot.ps1", "workdir": "."},
            COMMAND_SKILL_SNAPSHOT_ARG: self.skill,
        }

    def read_screenshot(self, result: dict[str, Any], context: Any) -> dict[str, Any]:
        from agent.filesystem.tools import FILESYSTEM_LEDGER_ARG
        from agent.tools.protocol import IMAGE_INPUT_SUPPORTED_ARG

        scope_id = result["output_directory"]["filesystem_scope_id"]
        directory = context.filesystem_authorizations.scope(scope_id).root
        require(directory.is_relative_to(self.scope), "screenshot_directory")
        images = list(directory.glob("*.png"))
        require(len(images) == 1, "one_screenshot")
        viewed = self.viewer.invoke(
            {
                "filesystem_scope_id": result["output_directory"]["filesystem_scope_id"],
                "__agent_friend_current_session_id": self.sid,
                "path": images[0].name,
                FILESYSTEM_LEDGER_ARG: context.filesystem_authorizations,
                IMAGE_INPUT_SUPPORTED_ARG: True,
            }
        )
        if viewed.is_error:
            return {
                "png_count": len(images),
                "actual_read": "failed",
                "viewer_error": (viewed.meta or {}).get("error_kind")
                or viewed.text.split(":", 1)[0][:80],
            }
        require(len(viewed.images) == 1, "view_screenshot")
        image = json.loads(viewed.text)
        require((image["width"], image["height"]) == (64, 64), "screenshot_region")
        self.delivery = viewed.images[0].asset_id
        data = self.assets.verify(self.delivery).read_bytes()
        require(data == images[0].read_bytes(), "delivery_bytes")
        return {
            "actual_read": "verified",
            "decoded_dimensions": [64, 64],
            "sha256": hashlib.sha256(data).hexdigest(),
            "byte_count": len(data),
        }

    def assets_survive(self, *, screenshot: bool = True) -> bool:
        if screenshot:
            require(self.delivery is not None, "screenshot_not_delivered")
        ids = [ref.asset_id for ref in self.uploads]
        if self.delivery is not None:
            ids.append(self.delivery)
        return all(self.assets.verify(asset).is_file() for asset in ids)


def maa_argv() -> list[str]:
    executable = shutil.which("maa.exe")
    require(executable is not None, "maa_not_installed")
    return [
        str(executable),
        "run",
        "maa-daily-reward-scan",
        "--dry-run",
        "--batch",
        "--profile",
        "mumu",
    ]


def maa_config_roots(argv: list[str]) -> list[dict[str, str]]:
    query = subprocess.run(
        [argv[0], "dir", "config", "--batch"],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    root = Path(query.stdout.strip()).resolve(strict=True)
    files = (root / "tasks/maa-daily-reward-scan.toml", root / "profiles/mumu.toml")
    require(all(p.is_file() for p in files), "maa_task_profile_missing")
    return [{"path": str(p), "access": "read_only"} for p in files]


def maa_result(data: dict[str, Any]) -> dict[str, Any]:
    output = (data.get("stdout", "") + data.get("stderr", "")).strip()
    evidence: dict[str, Any] = {
        "output_length": len(output),
        "output_sha256": hashlib.sha256(output.encode()).hexdigest(),
        "exit_code": data.get("exit_code"),
    }
    if data.get("exit_code") == 0:
        evidence["program_result"] = "dry_run_exited"
        evidence["task_plan_verified"] = "RewardScan" in output
    elif "network error" in output.lower() and "os error 10013" in output:
        evidence["program_result"] = "maa_network_denied"
        evidence["task_plan_verified"] = False
    elif re.search(r"\bnetwork error\b[^\r\n]*\bos error 11001\b", output, re.I):
        evidence["program_result"] = "maa_name_resolution_failed"
        evidence["task_plan_verified"] = False
    else:
        evidence["program_result"] = "maa_failed"
        evidence["task_plan_verified"] = False
    if data.get("exit_code") != 0:
        notes = [
            line.strip()
            for line in output.splitlines()
            if re.search(
                r"(?i)error|failed|denied|not found|not exist|No such|could not|cannot", line
            )
        ]
        detail = " ".join(notes[-4:])
        for key in ("TEMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
            if os.environ.get(key):
                detail = re.sub(re.escape(os.environ[key]), "<local>", detail, flags=re.I)
        evidence["error_detail"] = re.sub(r"[A-Za-z]:[\\/][^\s]+", "<local-path>", detail)[:400]
    return evidence
