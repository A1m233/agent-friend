"""Capture an isolated QQ turn at Conversation and Responses request-builder boundaries.

Verify via scripts/test/run.ps1 <this file>::test_capture (or run.sh on Unix).
Set AF_190_WRITE_CAPTURE=1 only to regenerate the adjacent review artifacts.
The command and final response are scripted. No SDK, model, command or repair is run.
"""

from __future__ import annotations

import copy
import difflib
import errno
import hashlib
import json
import os
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from agent.approvals import ApprovalBroker
from agent.command_runtime import tools as command_tools
from agent.command_runtime.workspace import session_workspace_path
from agent.paths import command_workspaces_dir
from agent.system_prompt import IM_QQ_SURFACE
from agent.time_provider import CallableTimeProvider
from agent.tools.factory import make_default_registry
from llm_providers.responses.request import prepare_request
from llm_providers.spec import ProviderSpec, ResponsesRoute

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    Session,
)
from llm_providers import LLMTextDelta, LLMToolCallDelta, LLMTurnDone, ModelRequest

HERE = Path(__file__).resolve().parent
SOURCE = "66cc3c104a9113743d5efc25a91b6e31f87377c7"
NOW = datetime(2026, 12, 3, 6, 0, tzinfo=UTC)
SESSION = "00000000-0000-4000-8000-000000000190"
RUN = "10000000-0000-4000-8000-000000000190"
USER = "20000000-0000-4000-8000-000000000190"
CALL = "call_workspace_fixture_190"
QUESTION = "请在当前会话工作目录生成一个内容为 ready 的 ready.txt。"
ARGS = {
    "cmd": "echo ready > ready.txt",
    "access": {"filesystem": "read_write", "network": "disabled"},
}
RELATIVE = "fixture/private"
ERROR = "session_workspace_usage_unavailable"
MESSAGE = (
    "会话工作目录有不可读取的产物，无法完整核算用量。本次命令未启动；"
    "请用户先通过该操作的工作区恢复入口处理，再按原参数重试。"
)


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)


class Recorder:
    context_window = 128_000
    spec = ProviderSpec(
        model="openai/fixture-190",
        api_key="",
        context_window=context_window,
        responses=ResponsesRoute(model="fixture-190", api_base="https://offline.invalid/v1"),
    )

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def stream(self, request: ModelRequest) -> Iterator[Any]:
        neutral = copy.deepcopy(
            {
                "messages": request.messages,
                "tools": request.tools,
                "settings": dict(request.settings),
                "cache_key": request.cache_key,
            }
        )
        wire = prepare_request(self.spec, request.messages, request.tools, request.settings)
        self.calls.append({"model_request": neutral, "responses_body": copy.deepcopy(wire)})
        if len(self.calls) == 1:
            yield LLMToolCallDelta(
                index=0,
                tool_call_id=CALL,
                tool_name="exec_command",
                args_json_delta=json.dumps(ARGS, ensure_ascii=False),
            )
            yield LLMTurnDone(stop_reason="tool_calls")
        else:
            assert len(self.calls) == 2
            yield LLMTextDelta(text="命令未启动。")
            yield LLMTurnDone(stop_reason="end_turn")

    def generate(self, _: ModelRequest) -> Any:
        raise AssertionError("unexpected non-streaming call")


def capture(root: Path, *, candidate: bool) -> list[dict[str, Any]]:
    store = JsonlSessionStore(base_dir=root / "sessions")
    session = Session.new(
        "Synthetic workspace capture",
        "default",
        "openai/fixture-190",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        session_id=SESSION,
        created_at=NOW,
    )
    store.create(session)
    catalog = PersonaCatalog(external_dir=root / "personas")
    broker = ApprovalBroker()
    broker.register_surface_run(SESSION, RUN, IM_QQ_SURFACE)
    # Only the fields used before budget checking exist. A dispatch attempt fails the test.
    fixture_runtime = SimpleNamespace(available=True, execution_root=root / "commands")
    registry = make_default_registry(
        session_store=store,
        approval_broker=broker,
        command_runtime=fixture_runtime,
        stderr_warn=False,
    )
    model = Recorder()
    conv = Conversation(
        session=session,
        store=store,
        llm_client=model,
        catalog=catalog,
        context_manager=NaiveContextManager(),
        tool_registry=registry,
        time_provider=CallableTimeProvider(lambda: NOW),
        prompt_builder=MarkdownPromptBuilder(
            persona_id=BUILTIN_DEFAULT_PERSONA_ID, catalog=catalog
        ),
    )
    workspace = session_workspace_path(command_workspaces_dir(), SESSION)
    private = workspace / RELATIVE
    private.mkdir(parents=True, exist_ok=True)
    real_scandir = os.scandir
    real_projection = command_tools._command_runtime_error_result
    observations: list[str] = []

    def fixture_scandir(path: Any = ".") -> Any:
        if isinstance(path, (str, os.PathLike)) and Path(path) == private:
            observations.append("scandir_permission_denied")
            raise PermissionError(errno.EACCES, "fixture access denied", os.fspath(private))
        return real_scandir(path)

    def project(exc: Any, *, fallback_status: str) -> Any:
        result = real_projection(exc, fallback_status=fallback_status)
        assert exc.code == ERROR and fallback_status == "denied"
        assert isinstance(exc.__cause__, PermissionError)
        relative = Path(exc.__cause__.filename).relative_to(workspace).as_posix()
        assert relative == RELATIVE
        observations.append("pre_launch_projection")
        if not candidate:
            return result
        payload = json.loads(result.text)
        payload["message"] = MESSAGE
        payload["workspace"] = {
            "reason": "access_denied",
            "relative_path": relative,
            "recovery_state": "requires_confirmation",
        }
        return replace(result, text=json.dumps(payload, ensure_ascii=False, sort_keys=True))

    with (
        patch("agent.conversation.datetime", FixedDateTime),
        patch.object(os, "scandir", fixture_scandir),
        patch.object(command_tools, "_command_runtime_error_result", project),
    ):
        list(conv.stream(QUESTION, surface=IM_QQ_SURFACE, run_id=RUN, user_event_id=USER))
    assert observations == ["scandir_permission_denied", "pre_launch_projection"]
    assert len(model.calls) == 2 and not (workspace / "ready.txt").exists()
    return model.calls


def test_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("TAVILY_API_KEY", "AMAP_WEBSERVICE_KEY", "QWEATHER_API_KEY", "QWEATHER_API_HOST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "logs"))
    old = capture(tmp_path / "baseline", candidate=False)
    new = capture(tmp_path / "candidate", candidate=True)
    assert old[0] == new[0]
    assert any(x["function"]["name"] == "exec_command" for x in old[0]["model_request"]["tools"])

    def content_locations(turn: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
        messages = [x for x in turn["model_request"]["messages"] if x.get("tool_call_id") == CALL]
        outputs = [
            x
            for x in turn["responses_body"]["input"]
            if x["type"] == "function_call_output" and x["call_id"] == CALL
        ]
        assert len(messages) == len(outputs) == 1 and messages[0]["role"] == "tool"
        assert messages[0]["content"] == outputs[0]["output"]
        return [(messages[0], "content"), (outputs[0], "output")]

    same = copy.deepcopy(new[1])
    for (original, k), (replacement, key) in zip(
        content_locations(old[1]), content_locations(same), strict=True
    ):
        previous, proposed = json.loads(original[k]), json.loads(replacement[key])
        assert previous == {
            "error": ERROR,
            "message": "无法确认会话命令目录用量；新的写入请求已拒绝",
            "process_status": "not_started",
            "semantic_status": "not_evaluated",
            "status": "denied",
        }
        assert proposed == {
            **previous,
            "message": MESSAGE,
            "workspace": {
                "reason": "access_denied",
                "relative_path": RELATIVE,
                "recovery_state": "requires_confirmation",
            },
        }
        replacement[key] = original[k]
    assert old[1] == same
    before, after = encode(old), encode(new)
    contents = {
        "baseline.json": before,
        "candidate.json": after,
        "changes.diff": "".join(
            difflib.unified_diff(
                before.splitlines(True),
                after.splitlines(True),
                fromfile="baseline.json",
                tofile="candidate.json",
                n=1,
            )
        ),
    }
    contents["manifest.json"] = encode(
        {
            "source_commit": SOURCE,
            "surface": IM_QQ_SURFACE,
            "user_turns": 1,
            "model_requests": 2,
            "fixture": "Fixed local session, builtin persona, default registry with session store and command tools. No optional service credentials or user history.",
            "boundary": "Complete Conversation ModelRequest model-visible fields and native Responses prepare_request output. Transport, SDK, API and real model are not invoked.",
            "injected": "Fixed clock, two scripted model responses, pre-dispatch fixture runtime, PermissionError for fixture/private. Only candidate replaces error text at the tool result projection.",
            "proposal": "Requires a separately implemented and verified workspace recovery entry. No repair or command ran in either capture.",
            "sha256": {k: hashlib.sha256(v.encode()).hexdigest() for k, v in contents.items()},
        }
    )
    private_paths = (Path.home(), tmp_path)
    for name, content in contents.items():
        for path in private_paths:
            for spelling in (str(path), path.as_posix()):
                assert spelling.casefold() not in content.casefold()
                assert (
                    json.dumps(spelling, ensure_ascii=False)[1:-1].casefold()
                    not in content.casefold()
                )
        path = HERE / name
        if os.environ.get("AF_190_WRITE_CAPTURE") == "1":
            path.write_bytes(content.encode("utf-8"))
        else:
            assert path.read_bytes() == content.encode("utf-8"), name
