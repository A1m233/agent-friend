"""Observe the production steering path at the v1 scripted model boundary."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import runpy
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent.conversation_events import TextDelta, ToolCallRequest, ToolCallResult, TurnDone
from agent.runtime.steering import InputTicket, RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.system_prompt import DESKTOP_CHAT_SURFACE, IM_QQ_SURFACE
from agent.time_provider import CallableTimeProvider

from agent import (
    Conversation,
    JsonlSessionStore,
    NaiveContextManager,
    PersonaCatalog,
    Session,
    ToolRegistry,
)

DIRECTORY = Path(__file__).resolve().parent
V1 = DIRECTORY.parent / "prompt-v1"
# Only the synthetic calculator, model recorder, clock, IDs and data are reused.
# No candidate Conversation subclass is involved in this capture.
fixture = SimpleNamespace(**runpy.run_path(str(V1 / "capture.py")))
FIRST = "30000000-0000-4000-8000-000000000186"


def source_identity() -> dict:
    """Bind the result to its working-tree steering sources on top of the Git anchor."""
    root = next(p for p in DIRECTORY.parents if (p / "pyproject.toml").is_file())
    paths = [
        "agent/src/agent/conversation.py",
        "agent/src/agent/conversation_events.py",
        "agent/src/agent/steering/conversation.py",
        "agent/src/agent/runtime/steering.py",
        "agent/src/agent/session_requests/user_input.py",
        "agent/src/agent/sessions/model_history.py",
        "agent/src/agent/sessions/session.py",
        "agent/src/agent/sessions/steering.py",
        "agent/src/agent/tool_runtime/executor.py",
        "agent/src/agent/approvals/broker.py",
        "llm_providers/src/llm_providers/errors.py",
    ]
    return {
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
        "source_sha256": {p: hashlib.sha256((root / p).read_bytes()).hexdigest() for p in paths},
    }


class Ingress:
    def __init__(self, case: str, inputs: RunInputBuffer, store: JsonlSessionStore) -> None:
        self.case = case
        self.inputs = inputs
        self.store = store
        self.tickets: list[InputTicket] = []
        self.confirmed_during_tool = False

    def offer(self) -> None:
        assert not self.tickets
        for index, text in enumerate(fixture.CASES[self.case], 1):
            surface = IM_QQ_SURFACE if self.case == "qq" else DESKTOP_CHAT_SURFACE
            user = UserInput(
                f"20000000-0000-4000-8000-{index:012d}",
                text,
                source={"kind": "qq" if self.case == "qq" else "desktop"},
                surface=surface,
            )
            ticket = self.inputs.offer(user)
            assert ticket is not None
            self.tickets.append(ticket)

    def receive(self) -> None:
        # Called from the independent calculator worker, including while the real
        # approval broker still owns its original proposal. The owner must be able
        # to persist/ack without waiting for this thread to return a tool result.
        self.offer()
        ids = [ticket.wait(3).message_id for ticket in self.tickets]
        events = self.store.load(fixture.SESSION).events
        assert [e.uuid for e in events if e.type == "user_input_received"] == [FIRST, *ids]
        assert not any(e.type == "tool_call_result" for e in events)
        assert not any(
            e.type == "input_applied" and ids[0] in e.payload.get("message_ids", ()) for e in events
        )
        self.confirmed_during_tool = True


def run_case(tmp: Path, case: str) -> tuple[list[dict], dict]:
    tmp.mkdir()
    model = fixture.Recorder(case, candidate=False)
    calculator = fixture.FixtureCalculator(case)
    store = JsonlSessionStore(base_dir=tmp / "sessions")
    session = Session.new(
        title="Synthetic capture",
        persona="default",
        persona_id=fixture.BUILTIN_DEFAULT_PERSONA_ID,
        model="deepseek/deepseek-chat",
        session_id=fixture.SESSION,
        created_at=fixture.NOW,
    )
    store.create(session)
    buffers = RunInputBuffer(fixture.SESSION, fixture.RUN)
    ingress = Ingress(case, buffers, store)
    if case in ("approval", "tool", "qq"):
        calculator.candidate = ingress  # v1 calculator's fixture callback: receive() during invoke
    catalog = PersonaCatalog(external_dir=tmp / "personas")
    conv = Conversation(
        session=session,
        store=store,
        llm_client=model,
        catalog=catalog,
        context_manager=NaiveContextManager(),
        tool_registry=ToolRegistry([calculator]),
        time_provider=CallableTimeProvider(lambda: fixture.NOW),
        prompt_builder=fixture.MarkdownPromptBuilder(
            persona_id=fixture.BUILTIN_DEFAULT_PERSONA_ID, catalog=catalog
        ),
    )
    initial = buffers.offer(
        UserInput(FIRST, fixture.QUESTION, surface=DESKTOP_CHAT_SURFACE, source={"kind": "desktop"})
    )
    assert initial is not None
    done = []
    results = []
    visible = []
    with patch("agent.conversation.datetime", fixture.FixedDateTime):
        for event in conv.stream(
            fixture.QUESTION,
            user_event_id=FIRST,
            surface=DESKTOP_CHAT_SURFACE,
            run_id=fixture.RUN,
            input_buffer=buffers,
        ):
            if isinstance(event, TextDelta):
                visible.append(event.text)
                if case == "sample" and event.text == fixture.PREFIX:
                    ingress.offer()
            if isinstance(event, ToolCallRequest) and case == "before_dispatch":
                ingress.offer()
            if isinstance(event, ToolCallResult):
                results.append(event)
            if isinstance(event, TurnDone):
                done.append(event)
    assert len(done) == 1 and done[0].status == "completed"
    assert initial.wait(0).message_id == FIRST
    ids = [ticket.wait(0).message_id for ticket in ingress.tickets]
    assert len(ids) == len(fixture.CASES[case])
    assert calculator.executions == int(case not in ("sample", "before_dispatch"))
    assert ingress.confirmed_during_tool == (case in ("approval", "tool", "qq"))
    assert len(model.calls) == 2
    assert fixture.OLD_TAIL not in visible
    if case == "before_dispatch":
        assert len(results) == 1
        result = results[0]
        assert result.tool_call_id == fixture.CALL and result.is_error and not result.executed
        assert result.error_code == "superseded_before_dispatch"
    stored = store.load(fixture.SESSION).events
    assert [e.uuid for e in stored if e.type == "user_input_received"] == [FIRST, *ids]
    checkpoints = [e.payload["message_ids"] for e in stored if e.type == "input_applied"]
    assert checkpoints == [[FIRST], ids]
    return model.calls, {
        "model_requests": len(model.calls),
        "tool_executions": calculator.executions,
        "followup_receipts": len(ids),
        "confirmed_while_tool_pending": ingress.confirmed_during_tool,
        "applied_batches": checkpoints,
    }


def test_production_matches_confirmed_v1(tmp_path, monkeypatch):
    source = source_identity()
    monkeypatch.setenv("AGENT_FRIEND_DATA_DIR", str(tmp_path / "app-data"))
    monkeypatch.setenv("AGENT_FRIEND_LOG_DIR", str(tmp_path / "app-logs"))
    expected_sha = json.loads((V1 / "checksums.json").read_text("utf-8"))["sha256"][
        "candidate.json"
    ]
    candidate = V1 / "candidate.json"
    expected = json.loads(candidate.read_text("utf-8")) if candidate.exists() else None
    output = os.environ.get("AF_CAPTURE_OUTPUT")
    folder = Path(output) if output else None
    report, actual = {}, {}
    for case in fixture.CASES:
        requests, checks = run_case(tmp_path / case, case)
        actual[case] = requests
        report[case] = checks
        if folder and expected:
            diff = "".join(
                difflib.unified_diff(
                    fixture.encode(expected[case]).splitlines(True),
                    fixture.encode(requests).splitlines(True),
                    fromfile=case + "/candidate",
                    tofile=case + "/production",
                    n=0,
                )
            )
            if diff:
                folder.mkdir(parents=True, exist_ok=True)
                (folder / f"mismatch-{case}.diff").write_text(diff, encoding="utf-8", newline="\n")
    encoded = fixture.encode(actual)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    assert source == source_identity(), (
        "The tested sources changed during capture. Repeat this capture."
    )
    if folder:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "production.json").write_text(encoded, encoding="utf-8", newline="\n")
        (folder / "verification.json").write_text(
            fixture.encode(
                {
                    "source": source,
                    "actual_sha256": digest,
                    "expected_sha256": expected_sha,
                    "matches_candidate": expected == actual if expected else digest == expected_sha,
                    "cases": report,
                }
            ),
            encoding="utf-8",
            newline="\n",
        )
    if expected is not None:
        assert not [case for case in fixture.CASES if actual[case] != expected[case]], (
            "production request differs from reviewed v1"
        )
    assert digest == expected_sha
