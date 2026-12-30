from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from agent.approvals import ApprovalBroker
from agent.approvals.automatic import AutomaticApprovals
from agent.approvals.risk import CatastrophicActionPolicy
from agent.command_runtime.models import CommandApprovalDecision
from agent.command_runtime.tools import (
    COMMAND_EXECUTION_CHECKPOINT_ARG,
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_SURFACE_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
)
from agent.desktop_applications import LaunchDesktopApplicationTool
from agent.sessions.tool_execution_evidence import (
    ToolExecutionEvidenceStore,
    render_interrupted_evidence,
)
from agent.tool_runtime.control import TOOL_INVOCATION_CONTROL_ARG, ToolInvocationControl
from agent.tools.registry import ToolRegistry

from .test_automatic_approvals import allow, deny


class FakeLauncher:
    error: str | None = None

    def __init__(self, status: str = "accepted") -> None:
        self.calls: list[dict[str, object]] = []
        self.status = status

    def validate(self) -> str | None:
        return self.error

    def launch(self, request: dict[str, object], control: ToolInvocationControl) -> dict[str, Any]:
        self.calls.append(request)
        return {"status": self.status}


@pytest.fixture
def harness(tmp_path: Path) -> tuple[Any, ...]:
    executable = tmp_path / "Some Application.exe"
    executable.write_bytes(b"fixture")
    broker = ApprovalBroker(risk_policy=CatastrophicActionPolicy())
    launcher = FakeLauncher()
    store = ToolExecutionEvidenceStore(tmp_path / "evidence")
    tool = LaunchDesktopApplicationTool(launcher, broker, store)  # type: ignore[arg-type]
    checkpoints = []
    args = {
        "executable_path": str(executable),
        "reason": "打开已确认的应用",
        "arguments": ["", 'a"b', "a b", "end\\"],
        COMMAND_SURFACE_ARG: "desktop_chat",
        COMMAND_SESSION_ID_ARG: "session",
        COMMAND_RUN_ID_ARG: "run",
        COMMAND_TOOL_CALL_ID_ARG: "call",
        COMMAND_EXECUTION_CHECKPOINT_ARG: lambda *values: checkpoints.append(values),
    }
    return tool, launcher, broker, store, args, checkpoints


def approve(broker: ApprovalBroker) -> None:
    def listener(request: dict[str, object]) -> None:
        if request["status"] == "pending":
            broker.decide(str(request["request_id"]), CommandApprovalDecision(True))

    broker.add_listener(listener)


def test_acceptance_is_not_readiness_and_duplicate_does_not_launch(
    harness: tuple[Any, ...],
) -> None:
    tool, launcher, broker, store, args, checkpoints = harness
    approve(broker)
    result = tool.invoke(args)
    value = json.loads(result.text)
    assert not result.is_error
    assert value["status"] == "accepted"
    assert value["readiness"] == "not_verified"
    assert value["lifecycle"] == "user_desktop"
    assert "process_id" not in value
    assert launcher.calls[0]["arguments"] == args["arguments"]
    assert len(checkpoints) == 1
    assert json.loads(tool.invoke(args).text)["launch_id"] == value["launch_id"]
    assert len(launcher.calls) == 1
    evidence = store.load("session", value["evidence_ref"])
    assert evidence.kind == "application_launch"
    rendered = render_interrupted_evidence(evidence)
    assert rendered is not None
    assert json.loads(rendered)["status"] == "accepted"


def test_unknown_is_durable_and_never_automatically_replayed(harness: tuple[Any, ...]) -> None:
    tool, launcher, broker, store, args, _ = harness
    launcher.status = "unknown"
    approve(broker)
    result = tool.invoke(args)
    assert result.is_error
    value = json.loads(result.text)
    assert value["status"] == "unknown"
    reconstructed = LaunchDesktopApplicationTool(launcher, broker, store)
    assert json.loads(reconstructed.invoke(args).text)["status"] == "unknown"
    assert len(launcher.calls) == 1


def test_approval_denial_never_dispatches(harness: tuple[Any, ...]) -> None:
    tool, launcher, broker, _, args, checkpoints = harness
    broker.add_listener(
        lambda r: (
            broker.decide(r["request_id"], CommandApprovalDecision(False))
            if r["status"] == "pending"
            else None
        )
    )
    assert json.loads(tool.invoke(args).text)["status"] == "denied"
    assert not launcher.calls and not checkpoints


def test_target_changed_after_approval_is_not_launched(harness: tuple[Any, ...]) -> None:
    tool, launcher, broker, _, args, _ = harness

    def decide(request: dict[str, Any]) -> None:
        if request["status"] == "pending":
            Path(args["executable_path"]).write_bytes(b"changed executable")
            broker.decide(request["request_id"], CommandApprovalDecision(True))

    broker.add_listener(decide)
    assert json.loads(tool.invoke(args).text)["error_code"] == "approval_target_changed"
    assert not launcher.calls


@pytest.mark.parametrize("surface", ["im", "im:qq", "cli", "", "voice_call", "inner_world"])
def test_untrusted_surface_fails_without_approval(harness: tuple[Any, ...], surface: str) -> None:
    tool, launcher, _, _, args, _ = harness
    args[COMMAND_SURFACE_ARG] = surface
    assert json.loads(tool.invoke(args).text)["error_code"] == "approval_surface_unavailable"
    assert not launcher.calls


@pytest.mark.parametrize("surface", ["desktop_chat", "im:qq"])
@pytest.mark.parametrize(
    ("mode", "accept", "expected"),
    [
        ("per_request", True, ["pending", "approved"]),
        ("per_request", False, ["pending", "denied"]),
        ("session_auto", True, ["approved"]),
        ("auto_review", True, ["reviewing", "approved"]),
        ("fallback", True, ["reviewing", "pending", "approved"]),
        ("fallback", False, ["reviewing", "pending", "denied"]),
    ],
)
def test_same_application_same_approval_on_desktop_and_qq(
    harness: tuple[Any, ...], surface: str, mode: str, accept: bool, expected: list[str]
) -> None:
    tool, launcher, broker, _, args, checkpoints = harness
    args[COMMAND_SURFACE_ARG] = surface
    if surface == "im:qq":
        broker.register_surface_run("session", "run", surface)
    broker.automatic = AutomaticApprovals(
        policy=lambda: ("auto_review", 0), review=deny if mode == "fallback" else allow
    )
    observed: list[dict[str, Any]] = []

    def on_change(event: dict[str, Any]) -> None:
        observed.append(event)
        if event["status"] == "pending":
            broker.decide(event["request_id"], CommandApprovalDecision(accept))

    broker.add_listener(on_change)
    registry = ToolRegistry([tool])
    with broker.run_mode("session", "run", "auto_review" if mode == "fallback" else mode):
        result = registry.invoke(tool.name, args)
        assert [event["status"] for event in observed] == expected
        assert len({event["request_id"] for event in observed}) == 1
        assert observed[0]["details"]["executable_path"] == args["executable_path"]
        assert json.loads(result.text)["status"] == ("accepted" if accept else "denied")
        if accept:
            assert registry.invoke(tool.name, args).text == result.text
        assert len(launcher.calls) == len(checkpoints) == int(accept)
        assert len(observed) == len(expected)


@pytest.mark.parametrize("mode", ["auto_review", "full_access"])
def test_autonomous_launch_requires_host_authority(harness: tuple[Any, ...], mode: str) -> None:
    tool, launcher, broker, _, args, _ = harness
    args[COMMAND_SURFACE_ARG] = "inner_world"
    broker.automatic = AutomaticApprovals(policy=lambda: (mode, 9), review=allow)
    assert tool.invoke(args).is_error
    assert not launcher.calls
    broker.is_companionship = lambda sid: sid == "session"
    assert json.loads(tool.invoke(args).text)["approval_source"] == mode
    assert len(launcher.calls) == 1


@pytest.mark.parametrize("change", ["target", "binding"])
def test_launch_revalidates_after_checkpoint(harness: tuple[Any, ...], change: str) -> None:
    tool, launcher, broker, store, args, _ = harness
    args[COMMAND_SURFACE_ARG] = "im:qq"
    bound = True
    broker.register_surface_run("session", "run", "im:qq", binding_current=lambda: bound)

    def checkpoint(*_: object) -> None:
        nonlocal bound
        if change == "target":
            Path(args["executable_path"]).write_bytes(b"replacement")
        else:
            bound = False

    args[COMMAND_EXECUTION_CHECKPOINT_ARG] = checkpoint
    approve(broker)
    value = json.loads(tool.invoke(args).text)
    assert value["error_code"] == "approval_target_changed"
    assert store.load("session", value["evidence_ref"]).process_status == "failed"
    assert not launcher.calls


def test_unavailable_helper_does_not_fallback(harness: tuple[Any, ...]) -> None:
    tool, launcher, _, _, args, _ = harness
    launcher.error = "launcher_unavailable"
    assert json.loads(tool.invoke(args).text)["error_code"] == "launcher_unavailable"
    assert not launcher.calls


def test_actual_registry_schema_rejects_shell_escape_hatches(harness: tuple[Any, ...]) -> None:
    tool, _, _, _, _, _ = harness
    from jsonschema import Draft7Validator

    registry = ToolRegistry([tool])
    schema = registry.get(tool.name).parameters_schema
    validator = Draft7Validator(schema)
    assert list(
        validator.iter_errors({"executable_path": "app.exe", "reason": "open", "detach": True})
    )
    assert list(
        validator.iter_errors(
            {"executable_path": "app.exe", "reason": "open", "arguments": "shell command"}
        )
    )


def test_application_approval_exposes_actual_application_and_lifetime(
    harness: tuple[Any, ...],
) -> None:
    tool, _, broker, _, args, _ = harness
    observed = []
    broker.add_listener(lambda request: observed.append(request))
    approve(broker)
    tool.invoke(args)
    request = observed[0]
    assert request["kind"] == "desktop_application"
    assert request["details"]["executable_path"] == args["executable_path"]
    assert request["details"]["lifecycle"] == "user_desktop"
    assert "mode" not in request["details"]


def test_cancel_in_approval_does_not_launch(harness: tuple[Any, ...]) -> None:
    tool, launcher, broker, _, args, _ = harness
    control = ToolInvocationControl()
    args[TOOL_INVOCATION_CONTROL_ARG] = control
    broker.add_listener(
        lambda r: control.cancel("user_cancelled") if r["status"] == "pending" else None
    )
    assert json.loads(tool.invoke(args).text)["status"] == "cancelled"
    assert not launcher.calls


def test_checkpoint_failure_never_dispatches(harness: tuple[Any, ...]) -> None:
    tool, launcher, broker, _, args, _ = harness
    approve(broker)
    del args[COMMAND_EXECUTION_CHECKPOINT_ARG]
    assert json.loads(tool.invoke(args).text)["error_code"] == "checkpoint_unavailable"
    assert not launcher.calls


def test_final_evidence_failure_reports_unknown_without_replay(
    harness: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.sessions.tool_execution_evidence import ToolExecutionEvidenceError

    tool, launcher, broker, store, args, _ = harness
    approve(broker)
    original = store.write

    def write(evidence: Any) -> None:
        if evidence.process_status == "accepted":
            raise ToolExecutionEvidenceError("disk full")
        original(evidence)

    monkeypatch.setattr(store, "write", write)
    assert json.loads(tool.invoke(args).text)["status"] == "unknown"
    assert json.loads(tool.invoke(args).text)["status"] == "unknown"
    assert len(launcher.calls) == 1


def test_adding_file_in_working_directory_does_not_invalidate_approval(
    harness: tuple[Any, ...],
) -> None:
    tool, launcher, broker, _, args, _ = harness

    def decide(request: dict[str, Any]) -> None:
        if request["status"] == "pending":
            Path(args["executable_path"]).with_name("unrelated.txt").write_text("new file")
            broker.decide(request["request_id"], CommandApprovalDecision(True))

    broker.add_listener(decide)
    assert json.loads(tool.invoke(args).text)["status"] == "accepted"
    assert len(launcher.calls) == 1
