"""Reproduce the synthetic request comparison using scripts/test/run.{ps1,sh} <this file>.

Set AF_CAPTURE_OUTPUT to a local directory to regenerate; by default check the saved
hashes and diff, and both full JSON files if present. Both behaviors share the context
builder, prompt resources, tool renderer, provider-neutral request and scripted responses.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from agent.approvals import ApprovalBroker
from agent.command_runtime.models import (
    CommandApprovalDecision,
    CommandApprovalDetails,
    PendingCommandApproval,
)
from agent.conversation_events import TurnDone
from agent.messages import Message
from agent.system_prompt import DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE
from agent.time_provider import CallableTimeProvider
from agent.tools.builtin.calculate import CalculateTool

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    Session,
    ToolRegistry,
    ToolResult,
)
from llm_providers import LLMTextDelta, LLMToolCallDelta, LLMTurnDone, ModelRequest

BASE = "ea6f362c0898279df2e7b2b3e195f1d024fe09ad"
NOW = datetime(2026, 11, 29, 8, 0, tzinfo=UTC)
SESSION = "00000000-0000-4000-8000-000000000186"
RUN = "10000000-0000-4000-8000-000000000186"
CALL = "call_calculate_186"
QUESTION = "请算出 12 加 7，并说明计算过程。"
PREFIX = "我先把两个数列出来。"
OLD_TAIL = "第一个是 12，第二个是 7。"
ABORT = "用户补充了新信息，本次工具调用在派发前中止，尚未执行。"
CASES = {
    "sample": ("只给我最后的数字。",),
    "tool": ("请使用中文。", "结果用阿拉伯数字写。", "末尾标上单位“本”。"),
    "approval": ("批准原操作后，把结果写成一行。",),
    "qq": ("我现在在 QQ，请把这次的结果回到这里。",),
    "before_dispatch": ("不用算这两个数，改算 8 加 3。",),
}


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return NOW.replace(tzinfo=None) if tz is None else NOW.astimezone(tz)


class Recorder:
    context_window = 128_000

    def __init__(self, case: str, candidate: bool) -> None:
        self.case = case
        self.candidate = candidate
        self.calls: list[dict[str, Any]] = []

    def stream(self, request: ModelRequest) -> Iterator[Any]:
        self.calls.append(
            copy.deepcopy(
                {
                    "messages": request.messages,
                    "tools": request.tools,
                    "settings": dict(request.settings),
                    "cache_key": request.cache_key,
                }
            )
        )
        if len(self.calls) == 1 and self.case == "sample":
            yield LLMTextDelta(text=PREFIX)
            # The candidate fixture closes this synthetic emission at the cutoff.
            if not self.candidate:
                yield LLMTextDelta(text=OLD_TAIL)
        elif len(self.calls) == 1:
            yield LLMToolCallDelta(
                index=0,
                tool_call_id=CALL,
                tool_name="calculate",
                args_json_delta='{"operation":"evaluate","expression":"12+7"}',
            )
            yield LLMTurnDone(stop_reason="tool_calls")
            return
        else:
            yield LLMTextDelta(text="19")
        yield LLMTurnDone(stop_reason="end_turn")

    def generate(self, request: ModelRequest) -> Any:
        raise AssertionError("unexpected non-streaming request")


class Candidate(Conversation):
    """Isolated continuation candidate; use the production builder for every request."""

    case: str
    received: list[Message]

    def receive(self) -> None:
        assert not self.received
        self.received = [
            Message(
                role="user",
                content=text,
                timestamp=NOW,
                uuid=f"20000000-0000-4000-8000-{index:012d}",
            )
            for index, text in enumerate(CASES[self.case], 1)
        ]

    def _build_openai_messages_continuation_stream(self, **kwargs: Any) -> Any:
        assert self.received
        self._session_model_history.append(self.received)
        self.received = []
        if self.case == "qq":
            self._prompt_surface_override = IM_QQ_SURFACE
        return (yield from super()._build_openai_messages_continuation_stream(**kwargs))

    def _run_tool_loop_body(self, **kwargs: Any) -> Iterator[Any]:
        for event in super()._run_tool_loop_body(**kwargs):
            if isinstance(event, TurnDone) and self.case == "sample":
                # Fixture boundary: the scripted response yielded only the visible
                # prefix. The production loop has already recorded that assistant item.
                # Continue within stream() before the outer Conversation releases its run.
                self.receive()
                messages = yield from self._build_openai_messages_continuation_stream()
                specs = self._current_tool_specs()
                prepared = self._prepare_run_continuation(messages, tools=specs, settings={})
                list(
                    self._iter_traced_model_stream(
                        prepared, tools=specs, call_kind="tool_continuation", turn_idx=1
                    )
                )
            yield event

    def _execute_tool_calls(self, tool_calls: list[dict[str, Any]], **kwargs: Any) -> Iterator[Any]:
        if self.case == "before_dispatch":
            self.receive()
            for call in tool_calls:
                call.update(
                    execution_disposition="rejected_before_execution",
                    error_code="superseded_before_dispatch",
                )
        yield from super()._execute_tool_calls(tool_calls, **kwargs)

    @staticmethod
    def _rejected_tool_result(call: dict[str, Any]) -> ToolResult:
        if call.get("error_code") == "superseded_before_dispatch":
            return ToolResult(
                text=ABORT,
                is_error=True,
                meta={
                    "error_kind": "superseded_before_dispatch",
                    "executed": False,
                    "authorization_requested": False,
                },
            )
        return Conversation._rejected_tool_result(call)


class FixtureCalculator(CalculateTool):
    """Use the real read-only calculator; scripts synchronize input at tool boundaries."""

    def __init__(self, case: str) -> None:
        self.case = case
        self.candidate: Candidate | None = None
        self.executions = 0
        self.broker = ApprovalBroker()

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        if self.case == "approval":
            proposal = PendingCommandApproval.create(
                session_id=SESSION,
                run_id=RUN,
                tool_call_id=CALL,
                reason="合成计算示例",
                details=CommandApprovalDetails(
                    cmd="calculate 12+7",
                    argv=("calculate", "12+7"),
                    workdir="/fixture",
                    cwd_source="explicit",
                    mode="buffered",
                    timeout_seconds=5,
                    filesystem_access="read_only",
                    additional_roots=(),
                    host_derived_roots=(),
                    network_access="disabled",
                    interactive=False,
                ),
            )

            def resolve(event: dict[str, object]) -> None:
                if event.get("status") == "pending":
                    if self.candidate is not None:
                        self.candidate.receive()
                    assert self.broker.decide(
                        proposal.request_id,
                        CommandApprovalDecision(True),
                        session_id=SESSION,
                        run_id=RUN,
                        expected_version=proposal.version,
                    )

            self.broker.add_listener(resolve)
            assert self.broker.request(proposal, timeout_seconds=5).approved
        elif self.candidate is not None:
            self.candidate.receive()
        self.executions += 1
        return super().invoke(args)


def capture(root: Path, case: str, *, candidate: bool) -> list[dict[str, Any]]:
    root.mkdir(parents=True)
    store = JsonlSessionStore(base_dir=root / "sessions")
    session = Session.new(
        title="Synthetic capture",
        persona="default",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        model="deepseek/deepseek-chat",
        session_id=SESSION,
        created_at=NOW,
    )
    store.create(session)
    catalog = PersonaCatalog(external_dir=root / "personas")
    model = Recorder(case, candidate)
    calculator = FixtureCalculator(case)
    conv = (Candidate if candidate else Conversation)(
        session=session,
        store=store,
        llm_client=model,
        catalog=catalog,
        context_manager=NaiveContextManager(),
        tool_registry=ToolRegistry([calculator]),
        time_provider=CallableTimeProvider(lambda: NOW),
        prompt_builder=MarkdownPromptBuilder(
            persona_id=BUILTIN_DEFAULT_PERSONA_ID, catalog=catalog
        ),
    )
    if isinstance(conv, Candidate):
        conv.case, conv.received, calculator.candidate = case, [], conv
    with patch("agent.conversation.datetime", FixedDateTime):
        list(
            conv.stream(
                QUESTION,
                surface=DESKTOP_CHAT_SURFACE,
                run_id=RUN,
                user_event_id="30000000-0000-4000-8000-000000000186",
            )
        )
        if case == "sample" and not candidate:
            list(
                conv.stream(
                    CASES[case][0],
                    surface=DESKTOP_CHAT_SURFACE,
                    run_id="10000000-0000-4000-8000-000000000187",
                    user_event_id="20000000-0000-4000-8000-000000000001",
                )
            )
    assert len(model.calls) == 2
    should_execute = case != "sample" and not (candidate and case == "before_dispatch")
    assert calculator.executions == int(should_execute)
    if candidate:
        messages = model.calls[-1]["messages"]
        rows = [(i, m["content"]) for i, m in enumerate(messages) if m["role"] == "user"]
        # Preserve independent user turns and their order through actual model rendering.
        indices = [next(i for i, content in rows if text in content) for text in CASES[case]]
        assert indices == sorted(set(indices))
        if case != "sample":
            tool_index, tool = next(
                (i, m)
                for i, m in enumerate(messages)
                if m["role"] == "tool" and m["tool_call_id"] == CALL
            )
            assert tool_index < indices[0]
            assert (
                (ABORT in tool["content"])
                if case == "before_dispatch"
                else ("19" in tool["content"])
            )
        else:
            assert any(PREFIX in (m.get("content") or "") for m in messages)
            assert all(OLD_TAIL not in (m.get("content") or "") for m in messages)
    return model.calls


def encode(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def test_capture(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "app-data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "app-logs"))
    actual: dict[str, str] = {}
    for candidate in (False, True):
        key = "candidate" if candidate else "baseline"
        results = {
            case: capture(tmp_path / key / case, case, candidate=candidate) for case in CASES
        }
        actual[key + ".json"] = encode(results)
    baseline, candidate = (json.loads(actual[name + ".json"]) for name in ("baseline", "candidate"))
    for case in CASES:
        assert baseline[case][0] == candidate[case][0], case
    actual["changes.diff"] = "".join(
        difflib.unified_diff(
            actual["baseline.json"].splitlines(True),
            actual["candidate.json"].splitlines(True),
            fromfile="baseline.json",
            tofile="candidate.json",
            n=1,
        )
    )
    actual["checksums.json"] = encode(
        {
            "source_revision": BASE,
            "sha256": {k: hashlib.sha256(v.encode()).hexdigest() for k, v in actual.items()},
        }
    )
    output = os.environ.get("AF_CAPTURE_OUTPUT")
    if output:
        folder = Path(output)
        folder.mkdir(parents=True, exist_ok=True)
        for name, data in actual.items():
            (folder / name).write_text(data, encoding="utf-8", newline="\n")
    else:
        for name, data in actual.items():
            archived = Path(__file__).parent / name
            if name in {"baseline.json", "candidate.json"} and not archived.exists():
                continue  # A clean checkout reproduces these via the recorded SHA-256.
            assert archived.read_text(encoding="utf-8") == data, name
