"""Skill bodies and append-only provider inputs across real Conversation turns."""

from __future__ import annotations

import json
from collections.abc import Iterator
from copy import deepcopy
from itertools import pairwise
from pathlib import Path
from typing import Any

from agent.conversation_events import TextDelta
from agent.messages import Message
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.skills import ActivatedSkill, SkillSelection, render_activated_skill
from llm_providers.chat_request import chat_replay_messages
from llm_providers.responses.request import convert_messages

from llm_providers import (
    LLMContextWindowError,
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
)

from .test_conversation_steering import Model
from .test_skill_conversation import _conversation, _RecordingLLM, _write_skill


class _SkillReads(_RecordingLLM):
    """One entry per model response. None ends the current user turn."""

    def __init__(self, *reads: str | None) -> None:
        super().__init__()
        self._reads = iter(reads)

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.received.append(deepcopy(request.messages))
        skill_id = next(self._reads, None)
        if skill_id is None:
            yield LLMTextDelta("ok")
            yield LLMTurnDone(stop_reason="end_turn")
            return
        yield LLMToolCallDelta(
            index=0,
            tool_call_id=f"read-{len(self.received)}",
            tool_name="skill_read",
            args_json_delta=json.dumps({"skill_id": skill_id, "reason": "Test workflow"}),
        )
        yield LLMTurnDone(stop_reason="tool_use")


def _assert_prefixes(requests: list[list[dict[str, Any]]]) -> None:
    for previous, current in pairwise(requests):
        assert len(current) > len(previous)
        assert current[: len(previous)] == previous
        for project in (chat_replay_messages, convert_messages):
            prefix = project(previous)
            assert project(current)[: len(prefix)] == prefix


def _copies(messages: list[dict[str, Any]], body: str) -> int:
    return sum(str(item.get("content") or "").count(body) for item in messages)


def test_new_turns_reactivate_once_each_and_keep_both_tool_pairs(tmp_path: Path) -> None:
    conversation, _, service, skill = _conversation(tmp_path)
    body = service.snapshot.by_id()[skill.id].entry_path.read_bytes().decode("utf-8")
    llm = _SkillReads(None, skill.id, None, skill.id)
    conversation._llm_client = llm

    list(conversation.stream("请用 test-skill 处理任务"))
    list(conversation.stream("继续"))
    list(conversation.stream("可以，接着做"))

    assert [_copies(req, body) for req in llm.received] == [1, 1, 2, 2, 3]
    _assert_prefixes(llm.received)
    for index in (1, 3):
        before, after = llm.received[index : index + 2]
        suffix = after[len(before) :]
        call, result = suffix[:2]
        assert call["role"] == "assistant"
        assert call["tool_calls"][0]["function"]["name"] == "skill_read"
        assert result["role"] == "tool"
        assert result["tool_call_id"] == call["tool_calls"][0]["id"]
        assert "<name>test-skill</name>" in result["content"]
        assert "<source>personal</source>" in result["content"]
        assert "FIRST VERSION" not in result["content"]
        assert any(item["role"] == "user" and body in item["content"] for item in suffix[2:])


def test_same_turn_reread_and_adding_another_skill_only_append_missing_bodies(
    tmp_path: Path,
) -> None:
    conversation, _, service, skill = _conversation(tmp_path)
    _write_skill(service.personal_root, "other-skill", "SECOND BODY")
    other = next(item for item in service.refresh().entries if item.name == "other-skill")
    llm = _SkillReads(skill.id, skill.id, other.id)
    conversation._llm_client = llm

    list(conversation.stream("执行这项任务"))

    results = [e for e in conversation.session.events if e.type == "tool_call_result"]
    assert [e.payload["is_error"] for e in results] == [False, False, False]
    assert [_copies(req, "FIRST VERSION") for req in llm.received] == [0, 1, 1, 1]
    assert [_copies(req, "SECOND BODY") for req in llm.received] == [0, 0, 0, 1]
    _assert_prefixes(llm.received)
    binding = next(
        m["content"] for m in reversed(llm.received[-1]) if "<skill_bindings" in m["content"]
    )
    assert skill.id in binding and other.id in binding


def test_identical_explicit_selections_in_consecutive_turns_get_fresh_instructions(
    tmp_path: Path,
) -> None:
    conversation, llm, service, skill = _conversation(tmp_path)
    _write_skill(service.personal_root, "other-skill", "SECOND BODY")
    other = next(item for item in service.refresh().entries if item.name == "other-skill")
    selections = (skill, SkillSelection(other.id), skill)

    for text in ("first", "again"):
        list(conversation.stream(text, skill_selections=selections))

    _assert_prefixes(llm.received)
    for marker in ("FIRST VERSION", "SECOND BODY"):
        assert [_copies(req, marker) for req in llm.received] == [1, 2]


def test_failed_preselection_never_appears_as_active(tmp_path: Path) -> None:
    conversation, llm, _, skill = _conversation(tmp_path)
    stale = SkillSelection(skill.id, "0" * 64)
    list(conversation.stream("first", skill_selections=(stale,)))
    list(conversation.stream("next"))

    first, second = llm.received
    assert any("skill_version_mismatch" in item["content"] for item in first)
    assert _copies(second, "FIRST VERSION") == 0
    assert _copies(second, "<skill_activation_delta") == 0
    _assert_prefixes(llm.received)


def test_adopted_followup_adds_only_new_skill_after_its_user_input(tmp_path: Path) -> None:
    conversation, _, service, skill = _conversation(tmp_path)
    _write_skill(service.personal_root, "other-skill", "NEW INSTRUCTIONS")
    other = next(item for item in service.refresh().entries if item.name == "other-skill")
    model = Model(tools=False)
    conversation._llm_client = model
    inputs = RunInputBuffer(conversation.session.session_id, "run")
    inputs.offer(UserInput("first", "start", skills=(skill,)))
    for event in conversation.stream(
        "start", user_event_id="first", run_id="run", input_buffer=inputs, skill_selections=(skill,)
    ):
        if isinstance(event, TextDelta) and event.text == "visible prefix":
            inputs.offer(
                UserInput("second", "also check B", skills=(skill, SkillSelection(other.id)))
            )
    requests = [r.messages for r in model.requests]
    first, second = requests
    _assert_prefixes(requests)
    assert _copies(first, "FIRST VERSION") == _copies(second, "FIRST VERSION") == 1
    assert _copies(first, "NEW INSTRUCTIONS") == 0
    assert _copies(second, "NEW INSTRUCTIONS") == 1
    index = next(i for i, m in enumerate(second) if m.get("content") == "also check B")
    assert _copies(second[index + 1 :], "NEW INSTRUCTIONS") == 1


def test_existing_duplicate_bodies_remain_unchanged_when_reactivating(tmp_path: Path) -> None:
    conversation, llm, service, skill = _conversation(tmp_path)
    record = service.snapshot.by_id()[skill.id]
    original = record.entry_path.read_bytes().decode("utf-8")
    body = render_activated_skill(ActivatedSkill(record, original, record.version))
    legacy = [
        Message(
            role="user",
            content=f'<skill_bindings source="host">\n{body}\n</skill_bindings>',
            meta={
                "model_only": True,
                "trusted_host_context": True,
                "synthetic": "model_context_skill_bindings",
                "model_context_contributor": "skill_bindings",
            },
        ),
        Message(
            role="user",
            content=body,
            meta={
                "model_only": True,
                "trusted_host_context": True,
                "synthetic": "skill_instructions",
                "skill_activation_id": skill.id,
                "skill_activation_version": skill.expected_version,
                "skill_activation_state": "active",
            },
        ),
    ]
    history = conversation._session_model_history
    history.append(legacy)

    list(conversation.stream("重新执行", skill_selections=(skill,)))

    assert llm.received[0][1:3] == [m.to_openai() for m in legacy]
    assert history.snapshot()[:2] == legacy
    assert _copies(llm.received[0], original) == 3


def test_capacity_retry_keeps_one_frozen_body_without_committing_rejected_input(
    tmp_path: Path,
) -> None:
    conversation, _, service, skill = _conversation(tmp_path)

    class Retry(_RecordingLLM):
        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            if not self.received:
                self.received.append(deepcopy(request.messages))
                _write_skill(service.personal_root, "test-skill", "LATER VERSION")
                service.refresh()
                raise LLMContextWindowError("capacity")
            yield from super().stream(request)

    model = Retry()
    conversation._llm_client = model
    list(conversation.stream("start", skill_selections=(skill,)))
    rejected, accepted = model.received
    assert rejected == accepted
    assert _copies(accepted, "FIRST VERSION") == 1
    assert _copies(accepted, "LATER VERSION") == 0
    history = conversation._session_model_history.snapshot()
    assert sum(m.content.count("FIRST VERSION") for m in history) == 1
