"""Re-render approved v1 through the implemented tool, without sending a provider request.

Run scripts/test/run.ps1 <this file>::test_implemented_capture on Windows.
Set AF_190_WRITE_IMPLEMENTED=1 to write the implementation evidence after all comparisons pass.
"""

from __future__ import annotations

import difflib
import errno
import hashlib
import json
import os
import platform
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

import capture
import pytest
from agent.approvals import ApprovalBroker
from agent.command_runtime import CommandRuntime
from agent.paths import command_workspaces_dir, workspace_state_dir
from agent.session_workspaces.manager import WorkspaceManager
from agent.session_workspaces.recovery import WorkspaceRecoveryService
from agent.time_provider import CallableTimeProvider
from agent.tools.factory import make_default_registry

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    Session,
)

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
APPROVED = "ddc11b369703f8159c006cec7f550b6cdad17593af27574893ea2dd114743700"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def render(root: Path) -> tuple[bytes, dict[str, object]]:
    store = JsonlSessionStore(base_dir=root / "sessions")
    session = Session.new(
        "Synthetic workspace capture",
        "default",
        "openai/fixture-190",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        session_id=capture.SESSION,
        created_at=capture.NOW,
    )
    store.create(session)
    catalog = PersonaCatalog(external_dir=root / "personas")
    broker = ApprovalBroker()
    broker.register_surface_run(capture.SESSION, capture.RUN, capture.IM_QQ_SURFACE)
    runtime = CommandRuntime(
        None,
        codex_home=root / "codex-home",
        execution_root=root / "commands",
        lifecycle_dir=root / "lifecycle",
        diagnostics_path=root / "diagnostics.json",
        exec_server_command=[
            sys.executable,
            str(REPO / "agent/tests/fixtures/fake_exec_server.py"),
        ],
    )
    manager = WorkspaceManager(command_workspaces_dir(), workspace_state_dir())
    recovery = WorkspaceRecoveryService(manager, runtime)
    try:
        assert recovery.available
        scope = manager.ensure(manager.plan(capture.SESSION))
        private = scope.path / capture.RELATIVE
        private.mkdir(parents=True)
        registry = make_default_registry(
            session_store=store,
            approval_broker=broker,
            command_runtime=runtime,
            workspace_manager=manager,
            workspace_recovery=recovery,
            stderr_warn=False,
        )
        model = capture.Recorder()
        conversation = Conversation(
            session=session,
            store=store,
            llm_client=model,
            catalog=catalog,
            context_manager=NaiveContextManager(),
            tool_registry=registry,
            time_provider=CallableTimeProvider(lambda: capture.NOW),
            prompt_builder=MarkdownPromptBuilder(
                persona_id=BUILTIN_DEFAULT_PERSONA_ID, catalog=catalog
            ),
        )
        scans = 0
        scandir = os.scandir

        def fixture_scandir(path: Any = ".") -> Any:
            nonlocal scans
            if isinstance(path, (str, os.PathLike)) and Path(path) == private:
                scans += 1
                raise PermissionError(errno.EACCES, "fixture access denied", os.fspath(private))
            return scandir(path)

        with (
            patch("agent.conversation.datetime", capture.FixedDateTime),
            patch.object(os, "scandir", fixture_scandir),
            patch.object(
                runtime, "start_process", side_effect=AssertionError("unexpected launch")
            ) as launch,
            patch.object(
                broker, "request", side_effect=AssertionError("unexpected approval")
            ) as approval,
        ):
            list(
                conversation.stream(
                    capture.QUESTION,
                    surface=capture.IM_QQ_SURFACE,
                    run_id=capture.RUN,
                    user_event_id=capture.USER,
                )
            )
        launch.assert_not_called()
        approval.assert_not_called()
        assert not runtime.snapshots() and not (scope.path / "ready.txt").exists()
        assert len(model.calls) == 2
        journal = json.loads((manager.state_directory / "workspace-recoveries.json").read_bytes())
        (fault,) = journal["faults"].values()
        assert fault["scope_key"] == scope.key and fault["binding"] == asdict(scope.binding)
        assert fault["first_failure"]["kind"] == "access_denied"
        assert fault["first_failure"]["relative_path"] == capture.RELATIVE
        assert not journal["operations"] and not journal["requests"]
        assert scans >= 2
        return capture.encode(model.calls).encode("utf-8"), {
            "scandir_permission_errors": scans,
            "registered_bound_faults": 1,
            "approval_requests": 0,
            "command_starts": 0,
            "recovery_operations": 0,
            "model_requests": len(model.calls),
        }
    finally:
        recovery.close()
        runtime.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows owns the implemented recovery entry")
def test_implemented_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("TAVILY_API_KEY", "AMAP_WEBSERVICE_KEY", "QWEATHER_API_KEY", "QWEATHER_API_HOST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    approved = (HERE / "candidate.json").read_bytes()
    baseline = (HERE / "baseline.json").read_bytes()
    assert digest(approved) == APPROVED
    actual, facts = render(tmp_path / "implemented")

    def difference(before: bytes, after: bytes, old: str, new: str) -> bytes:
        return b"".join(
            difflib.diff_bytes(
                difflib.unified_diff,
                before.splitlines(True),
                after.splitlines(True),
                fromfile=old.encode(),
                tofile=new.encode(),
                n=1,
            )
        )

    delta = difference(approved, actual, "candidate.json", "implemented.json")
    assert not delta, delta.decode("utf-8")[:6000]
    assert actual == approved
    assert (
        difference(baseline, actual, "baseline.json", "candidate.json")
        == (HERE / "changes.diff").read_bytes()
    )
    files = {"implemented.json": actual, "candidate-to-implemented.diff": delta}
    source_paths = [
        Path(__file__),
        HERE / "capture.py",
        REPO / "agent/src/agent/conversation.py",
        REPO / "agent/src/agent/tools/factory.py",
        REPO / "agent/src/agent/command_runtime/tools.py",
        REPO / "agent/src/agent/command_runtime/runtime.py",
        *(
            REPO / "agent/src/agent/session_workspaces" / name
            for name in (
                "coordination.py",
                "manager.py",
                "recovery.py",
                "usage.py",
                "types.py",
            )
        ),
        REPO / "llm_providers/src/llm_providers/responses/request.py",
    ]
    receipt = {
        "fixture": "Original tool-contract-v1 capture constants, scripted Recorder, default registry and fixed QQ turn.",
        "boundary": "Two complete Conversation ModelRequests and Responses prepare_request bodies. No SDK, transport or external model.",
        "injections": "Fixed clock, scripted model, PermissionError only when scanning fixture/private. Test exec server configured for availability and never started. No tool result projection replaced.",
        "production_path": "ExecCommandTool preflight -> WorkspaceManager scan -> WorkspaceRecoveryService.note_failure -> persisted bound fault -> tool result -> Conversation.stream -> Responses prepare_request.",
        "platform": platform.system(),
        "python": platform.python_version(),
        "observed": facts,
        "approved_candidate_sha256": APPROVED,
        "baseline_to_implementation_is_approved_diff": True,
        "candidate_to_implementation_diff_bytes": len(delta),
        "sha256": {name: digest(data) for name, data in files.items()},
        "source_sha256": {
            p.relative_to(REPO).as_posix(): digest(p.read_bytes()) for p in source_paths
        },
    }
    if os.environ.get("AF_190_WRITE_IMPLEMENTED") == "1":
        for name, data in files.items():
            (HERE / name).write_bytes(data)
        (HERE / "implemented-manifest.json").write_bytes(capture.encode(receipt).encode("utf-8"))
    else:
        for name, data in files.items():
            assert (HERE / name).read_bytes() == data, name
        stored = json.loads((HERE / "implemented-manifest.json").read_bytes())
        assert stored["approved_candidate_sha256"] == APPROVED
        assert stored["sha256"] == receipt["sha256"] and stored["observed"] == facts
