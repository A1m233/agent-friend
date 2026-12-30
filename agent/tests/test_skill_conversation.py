from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

import pytest
from agent.command_runtime.tools import (
    COMMAND_RUN_CONTEXT_ARG,
    COMMAND_RUN_ID_ARG,
    COMMAND_SESSION_ID_ARG,
    COMMAND_SKILL_SNAPSHOT_ARG,
    COMMAND_TOOL_CALL_ID_ARG,
)
from agent.skills import SkillCatalogService, SkillSelection
from agent.tool_runtime import ToolRunContext
from agent.tools import ToolRegistry
from agent.tools.builtin.skills import (
    SKILL_CATALOG_SNAPSHOT_ARG,
    SKILL_RUNTIME_CAPABILITIES_ARG,
    SkillReadTool,
)

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    Message,
    NaiveContextManager,
    PersonaCatalog,
    PromptBuilder,
    Session,
    SkillActivationStatus,
    ToolId,
)
from llm_providers import (
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
    ModelResponse,
)

from .execution_observer import assert_execution_released, observe_executions


@dataclass
class _RecordingLLM:
    context_window: int = 128_000
    received: list[list[dict[str, Any]]] = field(default_factory=list)

    def generate(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(text="")

    def stream(
        self,
        request: ModelRequest,
    ) -> Iterator[LLMStreamEvent]:
        self.received.append(request.messages)
        yield LLMTextDelta("ok")
        yield LLMTurnDone(stop_reason="end_turn")


def _write_skill(root: Path, name: str, body: str) -> Path:
    package = root / name
    package.mkdir(parents=True, exist_ok=True)
    entry = package / "SKILL.md"
    entry.write_text(
        f"---\nname: {name}\ndescription: Test workflow\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return entry


def _conversation(
    tmp_path: Path,
) -> tuple[Conversation, _RecordingLLM, SkillCatalogService, SkillSelection]:
    personal = tmp_path / "skills"
    _write_skill(personal, "test-skill", "FIRST VERSION")
    skill_service = SkillCatalogService(
        personal_root=personal,
        shared_root=tmp_path / "shared",
        watcher_enabled=False,
    )
    snapshot = skill_service.initialize()
    skill = next(item for item in snapshot.entries if item.name == "test-skill")

    persona_catalog = PersonaCatalog(external_dir=tmp_path / "personas")
    session = Session.new(
        title="t",
        persona="default",
        model="deepseek/deepseek-chat",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
    )
    store = JsonlSessionStore(tmp_path / "sessions")
    store.create(session)
    llm = _RecordingLLM()

    def builder_factory(persona_id: str) -> PromptBuilder:
        return MarkdownPromptBuilder(persona_id=persona_id, catalog=persona_catalog)

    registry = ToolRegistry([SkillReadTool(skill_service)])
    assert registry.identity("skill_read") == ToolId(namespace="skills", name="skill_read")
    conversation = Conversation(
        session=session,
        store=store,
        llm_client=llm,
        context_manager=NaiveContextManager(),
        prompt_builder=builder_factory(BUILTIN_DEFAULT_PERSONA_ID),
        prompt_builder_factory=builder_factory,
        catalog=persona_catalog,
        skill_service=skill_service,
        tool_registry=registry,
    )
    return conversation, llm, skill_service, SkillSelection(skill.id, skill.version)


def _reopen_conversation(
    tmp_path: Path,
    *,
    session: Session,
    store: JsonlSessionStore,
    skill_service: SkillCatalogService,
) -> tuple[Conversation, _RecordingLLM]:
    persona_catalog = PersonaCatalog(external_dir=tmp_path / "personas")
    llm = _RecordingLLM()

    def builder_factory(persona_id: str) -> PromptBuilder:
        return MarkdownPromptBuilder(persona_id=persona_id, catalog=persona_catalog)

    conversation = Conversation(
        session=session,
        store=store,
        llm_client=llm,
        context_manager=NaiveContextManager(),
        prompt_builder=builder_factory(BUILTIN_DEFAULT_PERSONA_ID),
        prompt_builder_factory=builder_factory,
        catalog=persona_catalog,
        skill_service=skill_service,
        tool_registry=ToolRegistry([SkillReadTool(skill_service)]),
    )
    return conversation, llm


def _single_skill_body_index(messages: list[dict[str, Any]], marker: str) -> int:
    contents = [str(message.get("content", "")) for message in messages]
    assert sum(content.count(marker) for content in contents) == 1
    index = next(i for i, content in enumerate(contents) if marker in content)
    assert messages[index]["role"] == "user"
    assert contents[index].startswith("<skill>")
    return index


def test_skill_context_order_persistence_and_general_projection(tmp_path: Path) -> None:
    conversation, llm, _, selection = _conversation(tmp_path)

    events = list(
        conversation.stream(
            "hello",
            user_event_id="user-1",
            skill_selections=(selection,),
            turn_context="EXISTING TURN CONTEXT",
        )
    )

    messages = llm.received[0]
    catalog_index = next(
        index for index, item in enumerate(messages) if "<skills_catalog>" in item["content"]
    )
    user_index = next(index for index, item in enumerate(messages) if item["content"] == "hello")
    skill_index = _single_skill_body_index(messages, "FIRST VERSION")
    assert "No governed filesystem search/read tools" in messages[skill_index]["content"]
    existing_context_index = next(
        index for index, item in enumerate(messages) if item["content"] == "EXISTING TURN CONTEXT"
    )
    assert catalog_index < user_index < skill_index
    assert skill_index < existing_context_index
    assert [event.type for event in conversation.session.events[1:7]] == [
        "skill_catalog_state",
        "user_message",
        "skill_context",
        "assistant_phase",
        "assistant_phase",
        "assistant_message",
    ]
    assert [message.content for message in conversation.session.messages] == ["hello", "ok"]
    skill_event = next(
        event for event in conversation.session.events if event.type == "skill_context"
    )
    assert skill_event.meta["content_persistence"] == "metadata_only"
    assert {"path", "contents", "rendered"}.isdisjoint(skill_event.payload)
    catalog_event = next(
        event for event in conversation.session.events if event.type == "skill_catalog_state"
    )
    assert catalog_event.meta["content_persistence"] == "metadata_only"
    assert "content" not in catalog_event.payload
    assert [event for event in events if isinstance(event, SkillActivationStatus)] == [
        SkillActivationStatus(
            status="activated",
            skill_id=selection.id,
            name="test-skill",
            source="personal",
            reason="由宿主从当前用户轮的显式选择中解析",
        )
    ]


def test_plain_query_does_not_activate_and_unchanged_catalog_is_not_appended(
    tmp_path: Path,
) -> None:
    conversation, llm, _, selection = _conversation(tmp_path)
    list(conversation.stream("first", skill_selections=(selection,)))
    list(conversation.stream("test-skill 是什么？"))

    assert sum(event.type == "skill_catalog_state" for event in conversation.session.events) == 1
    assert sum(event.type == "skill_context" for event in conversation.session.events) == 1
    current_index = next(
        index
        for index, item in enumerate(llm.received[-1])
        if item["content"] == "test-skill 是什么？"
    )
    assert all("<skill>" not in item["content"] for item in llm.received[-1][current_index + 1 :])


def test_changed_catalog_keeps_trusted_prior_state_in_uncompacted_context(
    tmp_path: Path,
) -> None:
    conversation, llm, service, _ = _conversation(tmp_path)
    list(conversation.stream("first catalog"))
    _write_skill(service.personal_root, "later-skill", "LATER VERSION")
    service.refresh()

    list(conversation.stream("compare catalogs"))

    catalogs = [
        item["content"] for item in llm.received[-1] if "<skills_catalog>" in item["content"]
    ]
    assert len(catalogs) == 2
    assert "later-skill" not in catalogs[0]
    assert "later-skill" in catalogs[1]


def test_update_result_applies_before_next_serial_tool_in_same_model_batch(tmp_path: Path) -> None:
    from agent.skills.package_snapshot import package_digest
    from agent.skills.update_receipts import SkillUpdateResult
    from agent.tools.protocol import ToolResult

    conversation, _, service, selection = _conversation(tmp_path)
    target = service.snapshot.by_id()[selection.id]
    seen: list[str] = []

    class UpdateAndRead:
        tool_access = "command"
        name: ClassVar[str] = "exec_command"
        description: ClassVar[str] = "Fixture command"
        parameters_schema: ClassVar[dict[str, Any]] = {
            "type": "object",
            "properties": {"cmd": {"type": "string"}},
            "required": ["cmd"],
            "additionalProperties": False,
        }
        execution_kind = "serial"

        def invoke(self, args: dict[str, Any]) -> ToolResult:
            if args["cmd"] == "update":
                old_version = package_digest(target.package_root)
                _write_skill(service.personal_root, "test-skill", "SECOND VERSION")
                return ToolResult(
                    "{}",
                    meta={
                        "_skill_update": SkillUpdateResult(
                            target.id, old_version, package_digest(target.package_root)
                        )
                    },
                )
            snapshot = args[COMMAND_SKILL_SNAPSHOT_ARG]
            seen.append(snapshot.activations[0].contents)
            return ToolResult("checked current binding")

    class UpdateLLM(_RecordingLLM):
        def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
            self.received.append(request.messages)
            if len(self.received) == 1:
                for index, cmd in enumerate(("update", "read")):
                    yield LLMToolCallDelta(
                        index=index,
                        tool_call_id=f"update-{index}",
                        tool_name="exec_command",
                        args_json_delta=json.dumps({"cmd": cmd}),
                    )
                yield LLMTurnDone(stop_reason="tool_use")
            else:
                yield LLMTextDelta("done")
                yield LLMTurnDone(stop_reason="end_turn")

    llm = UpdateLLM()
    conversation._llm_client = llm
    conversation._tool_registry = ToolRegistry([UpdateAndRead(), SkillReadTool(service)])
    list(
        conversation.stream(
            "update and continue", run_id="skill-update", skill_selections=(selection,)
        )
    )
    assert len(seen) == 1 and "SECOND VERSION" in seen[0]
    messages = llm.received[-1]
    assert messages[: len(llm.received[0])] == llm.received[0]
    added = messages[len(llm.received[0]) :]
    latest = next(m["content"] for m in added if "<skill_bindings" in str(m.get("content")))
    assert package_digest(target.package_root) in latest
    assert all("FIRST VERSION" not in str(m.get("content")) for m in added)
    skill_index = _single_skill_body_index(added, "SECOND VERSION")
    results = [m for m in added if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == ["update-0", "update-1"]
    assert added.index(results[-1]) < skill_index
    list(conversation.stream("unrelated question"))
    latest = [
        m["content"] for m in llm.received[-1] if "<skill_bindings" in str(m.get("content", ""))
    ][-1]
    assert "No Skill is active" in latest


@dataclass
class _SkillCallingLLM:
    skill_id: str
    context_window: int = 128_000
    received: list[list[dict[str, Any]]] = field(default_factory=list)
    received_tools: list[list[dict[str, Any]] | None] = field(default_factory=list)

    def generate(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(text="")

    def stream(
        self,
        request: ModelRequest,
    ) -> Iterator[LLMStreamEvent]:
        messages = request.messages
        self.received.append(messages)
        self.received_tools.append(request.tools)
        if len(self.received) == 1:
            yield LLMTextDelta("我会使用 test-skill，因为你指的是列表中的第 2 个 Skill。")
            yield LLMToolCallDelta(
                index=0,
                tool_call_id="skill-call-1",
                tool_name="skill_read",
                args_json_delta=json.dumps(
                    {
                        "skill_id": self.skill_id,
                        "reason": "当前任务与 Test workflow 匹配",
                    },
                    ensure_ascii=False,
                ),
            )
            yield LLMTurnDone(stop_reason="tool_use")
            return
        yield LLMTextDelta("test-skill 已成功加载，我会按它的说明继续。")
        yield LLMTurnDone(stop_reason="end_turn")


@pytest.mark.parametrize("autonomous", [False, True])
def test_model_can_implicitly_select_and_read_skill_in_tool_loop(
    tmp_path: Path, autonomous: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    personal = tmp_path / "skills"
    _write_skill(personal, "test-skill", "FIRST VERSION")
    skill_service = SkillCatalogService(
        personal_root=personal,
        shared_root=tmp_path / "shared",
        watcher_enabled=False,
    )
    snapshot = skill_service.initialize()
    skill = next(item for item in snapshot.entries if item.name == "test-skill")
    persona_catalog = PersonaCatalog(external_dir=tmp_path / "personas")
    session = Session.new(
        title="t",
        persona="default",
        model="deepseek/deepseek-chat",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
    )
    store = JsonlSessionStore(tmp_path / "sessions")
    store.create(session)
    llm = _SkillCallingLLM(skill.id)

    def builder_factory(persona_id: str) -> PromptBuilder:
        return MarkdownPromptBuilder(persona_id=persona_id, catalog=persona_catalog)

    conversation = Conversation(
        session=session,
        store=store,
        llm_client=llm,
        context_manager=NaiveContextManager(),
        prompt_builder=builder_factory(BUILTIN_DEFAULT_PERSONA_ID),
        prompt_builder_factory=builder_factory,
        catalog=persona_catalog,
        skill_service=skill_service,
        tool_registry=ToolRegistry([SkillReadTool(skill_service)]),
    )

    executions = observe_executions(conversation, monkeypatch)
    events = list(
        conversation.dispatch_system_turn(
            source_kind="companionship",
            system_prompt_addendum="继续自己的 Test workflow",
            presentation="none",
            tool_mode="normal",
        )
        if autonomous
        else conversation.stream("帮我完成这个 Test workflow")
    )

    assert len(llm.received) == 2
    assert llm.received_tools[0] is not None
    assert any(spec["function"]["name"] == "skill_read" for spec in llm.received_tools[0] or [])
    result_event = next(
        event for event in conversation.session.events if event.type == "tool_call_result"
    )
    assert result_event.payload["is_error"] is False
    activation = result_event.meta["extra"]["skill_activation"]
    assert activation["status"] == "activated"
    receipt = result_event.payload["content"]
    assert "<name>test-skill</name>" in receipt
    assert "<source>personal</source>" in receipt
    assert f"<skill_id>{skill.id}</skill_id>" in receipt
    assert f"<version>{skill.version}</version>" in receipt
    assert f"<package_version>{activation['package_version']}</package_version>" in receipt
    messages = llm.received[-1]
    result_index = next(i for i, m in enumerate(messages) if m["role"] == "tool")
    assert messages[result_index]["tool_call_id"] == "skill-call-1"
    assert messages[result_index]["content"] == receipt
    skill_index = _single_skill_body_index(messages, "FIRST VERSION")
    assert result_index < skill_index
    assert "No governed filesystem search/read tools" in messages[skill_index]["content"]
    assert any(getattr(event, "type", "") == "tool_call_result" for event in events)
    assert_execution_released(conversation, executions[-1])
    assert any(event.type == "user_message" for event in conversation.session.events) is (
        not autonomous
    )


def test_semantic_skill_activation_is_available_to_later_command_binding(
    tmp_path: Path,
) -> None:
    conversation, _, service, selection = _conversation(tmp_path)
    snapshot = service.begin_turn()
    driver = conversation.execution()
    driver.skills.snapshot = snapshot
    result = SkillReadTool(service).invoke(
        {
            "skill_id": selection.id,
            "reason": "test",
            SKILL_CATALOG_SNAPSHOT_ARG: snapshot.catalog,
            SKILL_RUNTIME_CAPABILITIES_ARG: "test capabilities",
        }
    )

    driver.skills.adopt_runtime_skill_activation(result)
    invocation_args = driver.calls.tool_args_with_invocation_context(
        "exec_command",
        {},
        current_turn_start_idx=None,
    )
    adopted = invocation_args[COMMAND_SKILL_SNAPSHOT_ARG]

    assert [item.record.id for item in adopted.activations] == [selection.id]
    driver.results.append_tool_call_result_event(
        {
            "id": "skill-call",
            "event_id": "skill-event",
            "name": "skill_read",
            "args": {},
        },
        result,
        0,
    )
    assert "_activated_skill" not in conversation.session.events[-1].meta["extra"]


def test_terminate_command_receives_hidden_current_run_ownership(tmp_path: Path) -> None:
    conversation, _, _, _ = _conversation(tmp_path)
    context = ToolRunContext.create("")
    driver = conversation.execution()
    driver.run.run_id = "run-a"

    file_args = driver.calls.tool_args_with_invocation_context(
        "session_files",
        {"action": "list", COMMAND_SESSION_ID_ARG: "foreign"},
        current_turn_start_idx=None,
    )
    assert file_args[COMMAND_SESSION_ID_ARG] == conversation.session.session_id

    invocation_args = driver.calls.tool_args_with_invocation_context(
        "terminate_command",
        {"process_id": "proc_fixture"},
        current_turn_start_idx=None,
        tool_run_context=context,
        tool_call_id="terminate-call",
    )

    assert invocation_args["process_id"] == "proc_fixture"
    assert invocation_args[COMMAND_SESSION_ID_ARG] == conversation.session.session_id
    assert invocation_args[COMMAND_RUN_ID_ARG] == "run-a"
    assert invocation_args[COMMAND_TOOL_CALL_ID_ARG] == "terminate-call"
    assert invocation_args[COMMAND_RUN_CONTEXT_ARG] is context


def test_explicit_name_is_host_activated_before_the_model(tmp_path: Path) -> None:
    conversation, llm, _, selection = _conversation(tmp_path)

    events = list(conversation.stream("请用 test-skill 处理这个任务"))

    assert len(llm.received) == 1
    _single_skill_body_index(llm.received[0], "FIRST VERSION")
    activation = next(event for event in events if isinstance(event, SkillActivationStatus))
    assert activation.status == "activated"
    assert activation.skill_id == selection.id
    assert not any(event.type == "tool_call_result" for event in events)


def test_host_provided_skill_snapshot_stays_frozen_after_catalog_refresh(tmp_path: Path) -> None:
    conversation, llm, service, selection = _conversation(tmp_path)
    frozen = service.begin_turn((selection,))
    _write_skill(service.personal_root, "test-skill", "SECOND VERSION")
    service.refresh()

    list(
        conversation.stream(
            "执行已计划任务",
            skill_selections=(selection,),
            skill_turn_snapshot=frozen,
        )
    )

    _single_skill_body_index(llm.received[0], "FIRST VERSION")
    assert not any("SECOND VERSION" in item.get("content", "") for item in llm.received[0])


def test_reactivation_reads_current_version_and_idempotency_checks_selection(
    tmp_path: Path,
) -> None:
    conversation, llm, service, selection = _conversation(tmp_path)
    list(conversation.stream("first", user_event_id="stable-id", skill_selections=(selection,)))
    first_call_count = len(llm.received)

    replay = list(
        conversation.stream("first", user_event_id="stable-id", skill_selections=(selection,))
    )
    assert len(llm.received) == first_call_count
    assert replay

    with pytest.raises(ValueError, match="不同 Skill"):
        list(conversation.stream("first", user_event_id="stable-id", skill_selections=()))

    record = next(item for item in service.snapshot.entries if item.id == selection.id)
    record.entry_path.write_text(
        "---\nname: test-skill\ndescription: Test workflow\n---\n\nSECOND VERSION\n",
        encoding="utf-8",
    )
    list(conversation.stream("again", skill_selections=(SkillSelection(selection.id),)))
    assert any("SECOND VERSION" in item["content"] for item in llm.received[-1])


def test_unknown_structured_selection_becomes_model_visible_load_error(tmp_path: Path) -> None:
    conversation, llm, _, _ = _conversation(tmp_path)

    events = list(conversation.stream("continue", skill_selections=(SkillSelection("missing"),)))

    assert any("<skill_load_error>" in item["content"] for item in llm.received[0])
    skill_event = next(
        event for event in conversation.session.events if event.type == "skill_context"
    )
    assert skill_event.payload["error_code"] == "skill_not_found"
    status = next(event for event in events if isinstance(event, SkillActivationStatus))
    assert status.status == "error"
    assert status.skill_id == "missing"
    assert status.error_code == "skill_not_found"


def test_restart_builds_business_baseline_without_persisted_skill_instructions(
    tmp_path: Path,
) -> None:
    conversation, _, service, selection = _conversation(tmp_path)
    list(conversation.stream("first", skill_selections=(selection,)))

    record = next(item for item in service.snapshot.entries if item.id == selection.id)
    record.entry_path.write_text(
        "---\nname: test-skill\ndescription: Test workflow\n---\n\nSECOND VERSION\n",
        encoding="utf-8",
    )
    service.refresh()

    store = JsonlSessionStore(tmp_path / "sessions")
    loaded = store.load(conversation.session.session_id)
    reopened, llm = _reopen_conversation(
        tmp_path,
        session=loaded,
        store=store,
        skill_service=service,
    )
    skill_event_count = sum(event.type == "skill_context" for event in loaded.events)

    list(reopened.stream("after restart"))

    messages = llm.received[0]
    current_user_index = next(
        index for index, item in enumerate(messages) if item["content"] == "after restart"
    )
    assert all("FIRST VERSION" not in item["content"] for item in messages)
    assert all("SECOND VERSION" not in item["content"] for item in messages)
    assert any("<skills_catalog>" in item["content"] for item in messages[:current_user_index])
    assert all("<skill>" not in item["content"] for item in messages[current_user_index + 1 :])
    assert sum(event.type == "skill_context" for event in loaded.events) == skill_event_count


def test_next_user_turn_appends_skill_expiry_without_rewriting_provider_prefix(
    tmp_path: Path,
) -> None:
    conversation, llm, _, selection = _conversation(tmp_path)

    list(conversation.stream("first", skill_selections=(selection,)))
    first_request = llm.received[0]
    list(conversation.stream("second"))
    second_request = llm.received[1]

    assert second_request[: len(first_request)] == first_request
    expiry_index = next(
        index
        for index, item in enumerate(second_request)
        if "<skill_activation_delta" in item["content"]
    )
    second_user_index = next(
        index for index, item in enumerate(second_request) if item["content"] == "second"
    )
    assert expiry_index < second_user_index
    assert selection.id in second_request[expiry_index]["content"]


def test_next_user_turn_appends_filesystem_scope_expiry_after_original_grant(
    tmp_path: Path,
) -> None:
    conversation, llm, _, _ = _conversation(tmp_path)
    conversation._session_model_history.append(
        [
            Message(
                role="user",
                content="scope grant for scope-1",
                meta={
                    "synthetic": "skill_filesystem_scope_delta",
                    "model_only": True,
                    "trusted_host_context": True,
                    "filesystem_scope_ids": ["scope-1"],
                    "filesystem_scope_state": "active",
                },
            )
        ]
    )

    list(conversation.stream("next user turn"))

    messages = llm.received[0]
    grant_index = next(
        index for index, item in enumerate(messages) if item["content"] == "scope grant for scope-1"
    )
    expiry_index = next(
        index for index, item in enumerate(messages) if "<filesystem_scope_delta" in item["content"]
    )
    user_index = next(
        index for index, item in enumerate(messages) if item["content"] == "next user turn"
    )
    assert grant_index < expiry_index < user_index


def test_edit_resend_deactivates_old_skill_without_implicit_reselection(tmp_path: Path) -> None:
    conversation, llm, _, selection = _conversation(tmp_path)
    list(conversation.stream("old question", skill_selections=(selection,)))

    list(
        conversation.edit_resend_latest(
            "new question",
            expected_user_content="old question",
        )
    )

    assert all("FIRST VERSION" not in item["content"] for item in llm.received[-1])
    assert sum(event.type == "skill_context" for event in conversation.session.events) == 1
    assert all(event.type != "skill_context" for event in conversation.session.active_events)
