"""035：编辑并重发最后一条 user query。"""

from __future__ import annotations

from collections.abc import Generator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar
from uuid import uuid4

import pytest
from agent.context import BuildResult, CompactionRecord, PriorSummary, assemble_messages
from agent.conversation_engine.context import AssembledRequest, ContextBuilder
from agent.conversation_engine.skills import TurnSkills
from agent.sessions import Event

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    AgentError,
    AttachmentRef,
    Conversation,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    Message,
    NaiveContextManager,
    PersonaCatalog,
    PromptBuilder,
    Session,
    TextDelta,
    ToolRegistry,
    ToolResult,
    ToolRunPolicy,
    TurnDone,
)
from llm_providers import (
    LanguageModel,
    LLMStreamEvent,
    LLMTextDelta,
    LLMToolCallDelta,
    LLMTurnDone,
    ModelRequest,
    ModelResponse,
)
from memory import MemoryContext


@dataclass
class _ScriptedLLMClient:
    script: list[list[LLMStreamEvent]] = field(default_factory=list)
    turn_idx: int = 0
    received: list[list[dict[str, Any]]] = field(default_factory=list)
    context_window: int = 128000

    def generate(self, request: ModelRequest) -> ModelResponse:  # pragma: no cover
        return ModelResponse(text="")

    def stream(
        self,
        request: ModelRequest,
    ) -> Iterator[LLMStreamEvent]:
        self.received.append(request.messages)
        if self.turn_idx >= len(self.script):
            yield LLMTurnDone(stop_reason="end_turn")
            return
        events = self.script[self.turn_idx]
        self.turn_idx += 1
        yield from events


class _FailingLLMClient:
    context_window = 128000

    def generate(self, request: ModelRequest) -> ModelResponse:  # pragma: no cover
        return ModelResponse(text="")

    def stream(
        self,
        request: ModelRequest,
    ) -> Iterator[LLMStreamEvent]:
        raise RuntimeError("llm init failed")
        yield  # pragma: no cover


class _EchoTool:
    tool_access = "query"
    name: ClassVar[str] = "echo"
    description: ClassVar[str] = "test echo"
    parameters_schema: ClassVar[dict[str, Any]] = {"type": "object"}

    def invoke(self, args: dict[str, Any]) -> ToolResult:
        return ToolResult(text=str(args.get("message", "")))


def _conversation(
    tmp_path: Path,
    *,
    session: Session | None = None,
    store: JsonlSessionStore | None = None,
    llm: LanguageModel,
    llm_factory: Any | None = None,
    tool_registry: ToolRegistry | None = None,
    tool_run_policy: ToolRunPolicy | None = None,
    message_renderer: Any | None = None,
    memory: Any | None = None,
    context_manager: Any | None = None,
) -> Conversation:
    catalog = PersonaCatalog(external_dir=tmp_path / "personas")
    persona_id = BUILTIN_DEFAULT_PERSONA_ID
    store = store or JsonlSessionStore(base_dir=tmp_path / "sessions")
    session = session or Session.new(
        title="t",
        persona="default",
        model="deepseek/deepseek-chat",
        persona_id=persona_id,
    )
    if not (tmp_path / "sessions" / f"{session.session_id}.jsonl").exists():
        store.create(session)
    builder = MarkdownPromptBuilder(persona_id=persona_id, catalog=catalog)

    def builder_factory(pid: str) -> PromptBuilder:
        return MarkdownPromptBuilder(persona_id=pid, catalog=catalog)

    return Conversation(
        session=session,
        store=store,
        llm_client=llm,
        llm_client_factory=llm_factory,
        context_manager=context_manager or NaiveContextManager(),
        prompt_builder=builder,
        prompt_builder_factory=builder_factory,
        catalog=catalog,
        tool_registry=tool_registry,
        tool_run_policy=tool_run_policy,
        message_renderer=message_renderer,
        memory=memory,
    )


class _RecordingMemory:
    def __init__(self) -> None:
        self.retrieve_kwargs: list[dict[str, Any]] = []

    def retrieve(self, query: str, **kwargs: Any) -> MemoryContext:
        del query
        self.retrieve_kwargs.append(kwargs)
        return MemoryContext.empty()

    def observe(self, fragment: object) -> None:
        del fragment


class _CompactOnceContextManager:
    def __init__(self, covered_through_uuid: str) -> None:
        self._covered_through_uuid = covered_through_uuid
        self._calls = 0

    def build_messages(self, **kwargs: Any) -> BuildResult:
        self._calls += 1
        runtime = kwargs.pop("runtime", None)
        del runtime
        return BuildResult(
            messages=assemble_messages(**kwargs),
            new_compaction=(
                CompactionRecord(
                    summary="seed summary",
                    covered_through_uuid=self._covered_through_uuid,
                    checkpoint_version=1,
                )
                if self._calls == 1
                else None
            ),
        )


def test_edit_resend_preserves_later_model_change(tmp_path: Path) -> None:
    store = JsonlSessionStore(base_dir=tmp_path / "sessions")
    session = Session.new(
        title="t",
        persona="default",
        model="deepseek/deepseek-v4-flash",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
    )
    store.create(session)
    _append(store, session, _event("user_message", {"content": "old question"}))
    _append(
        store,
        session,
        _event("assistant_message", {"content": "old answer", "partial": False}),
    )
    _append(
        store,
        session,
        _event(
            "model_change",
            {"from": "deepseek/deepseek-v4-flash", "to": "kimi/kimi-k2.6"},
        ),
    )
    llm = _ScriptedLLMClient(
        script=[[LLMTextDelta(text="new answer"), LLMTurnDone(stop_reason="end_turn")]]
    )
    conv = _conversation(tmp_path, session=session, store=store, llm=llm)

    list(conv.edit_resend_latest("new question", expected_user_content="old question"))

    assert session.current_model == "kimi/kimi-k2.6"
    active_changes = [event for event in session.active_events if event.type == "model_change"]
    assert len(active_changes) == 1
    assistants = [event for event in session.active_events if event.type == "assistant_message"]
    assert assistants[-1].meta["model"] == "kimi/kimi-k2.6"


def test_memory_scope_freezes_business_boundary_independently_of_model_override(
    tmp_path: Path,
) -> None:
    memory = _RecordingMemory()
    conv = _conversation(
        tmp_path,
        llm=_ScriptedLLMClient(),
        memory=memory,
    )

    context = conv.execution().context
    context.build_openai_messages_first_turn(
        "no checkpoint",
        prior_summary_override=None,
        recall_boundary_override=None,
    )
    context.build_openai_messages_first_turn(
        "prefix checkpoint",
        prior_summary_override=PriorSummary(
            summary="prefix",
            covered_through_uuid="model-only-message",
            scope="model",
        ),
        recall_boundary_override="prefix-assistant",
    )

    empty_scope = memory.retrieve_kwargs[0]["automatic_recall_scope"]
    prefix_scope = memory.retrieve_kwargs[1]["automatic_recall_scope"]
    assert empty_scope.current_session_id == conv.session.session_id
    assert empty_scope.recall_through_event_uuid is None
    assert prefix_scope.current_session_id == conv.session.session_id
    assert prefix_scope.recall_through_event_uuid == "prefix-assistant"


def test_valid_business_checkpoint_is_used_when_model_view_cannot_restore_it(
    tmp_path: Path,
) -> None:
    memory = _RecordingMemory()
    conv = _conversation(tmp_path, llm=_ScriptedLLMClient(), memory=memory)
    user = _event("user_message", {"content": "prior user"})
    assistant = _event("assistant_message", {"content": "prior answer"})
    checkpoint = _event(
        "compaction",
        {"summary": "earlier", "covered_through_uuid": assistant.uuid, "checkpoint_version": 1},
    )
    for event in (user, assistant, checkpoint):
        conv.session.append(event)
    conv.execution().context.build_openai_messages_first_turn(
        "next", history_override=[], prior_summary_override=None
    )
    assert (
        memory.retrieve_kwargs[0]["automatic_recall_scope"].recall_through_event_uuid
        == assistant.uuid
    )


def test_new_compaction_advances_memory_scope_only_on_the_next_turn(tmp_path: Path) -> None:
    store = JsonlSessionStore(base_dir=tmp_path / "sessions")
    session = Session.new(
        title="t",
        persona="default",
        model="deepseek/deepseek-chat",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
    )
    store.create(session)
    _append(store, session, _event("user_message", {"content": "seed question"}))
    seed_assistant = _event(
        "assistant_message",
        {"content": "seed answer", "partial": False},
    )
    _append(store, session, seed_assistant)
    memory = _RecordingMemory()
    conv = _conversation(
        tmp_path,
        session=session,
        store=store,
        llm=_ScriptedLLMClient(
            script=[
                [LLMTurnDone(stop_reason="end_turn")],
                [LLMTurnDone(stop_reason="end_turn")],
            ]
        ),
        memory=memory,
        context_manager=_CompactOnceContextManager(seed_assistant.uuid),
    )

    list(conv.stream("first after seed"))
    list(conv.stream("second after seed"))

    first_scope = memory.retrieve_kwargs[0]["automatic_recall_scope"]
    second_scope = memory.retrieve_kwargs[1]["automatic_recall_scope"]
    assert first_scope.recall_through_event_uuid is None
    assert second_scope.recall_through_event_uuid == seed_assistant.uuid


def _event(
    type_: str,
    payload: dict[str, Any],
    *,
    meta: dict[str, Any] | None = None,
) -> Event:
    return Event(
        type=type_,  # type: ignore[arg-type]
        uuid=str(uuid4()),
        ts=datetime.now(UTC),
        payload=payload,
        meta=meta or {},
    )


def _append(store: JsonlSessionStore, session: Session, event: Event) -> None:
    store.append_event(session.session_id, event)
    session.append(event)


def test_session_active_events_hide_rewritten_tail() -> None:
    session = Session.new(title="t", persona="default", model="m")
    old_user = _event("user_message", {"content": "old"})
    old_assistant = _event("assistant_message", {"content": "old answer", "partial": False})
    marker = Event(
        type="turn_rewrite",
        uuid=str(uuid4()),
        ts=datetime.now(UTC),
        payload={
            "reason": "edit_resend_latest",
            "target_user_uuid": old_user.uuid,
            "inactive_event_uuids": [old_user.uuid, old_assistant.uuid],
            "replacement_text_sha256": "x",
        },
    )
    new_user = _event("user_message", {"content": "new"})
    new_assistant = _event("assistant_message", {"content": "new answer", "partial": False})
    session.events.extend([old_user, old_assistant, marker, new_user, new_assistant])

    assert [ev.uuid for ev in session.active_events] == [
        session.session_id,
        new_user.uuid,
        new_assistant.uuid,
    ]
    assert [(m.role, m.content) for m in session.messages] == [
        ("user", "new"),
        ("assistant", "new answer"),
    ]


def test_content_policy_failure_sanitizes_only_the_last_model_call(
    tmp_path: Path,
) -> None:
    run_id = "rejected-run"
    session = Session.new(title="t", persona="default", model="m")
    store = JsonlSessionStore(base_dir=tmp_path / "sessions")
    store.create(session)
    events = [
        _event("user_message", {"content": "rejected question"}, meta={"run_id": run_id}),
        _event(
            "assistant_message",
            {"content": "first search", "partial": False},
            meta={"run_id": run_id},
        ),
        _event(
            "tool_call_request",
            {
                "tool_call_id": "safe-call",
                "tool_name": "web_search",
                "args": {"query": "safe"},
            },
            meta={"run_id": run_id},
        ),
        _event(
            "tool_call_result",
            {
                "tool_call_id": "safe-call",
                "tool_name": "web_search",
                "content": "safe search payload",
                "is_error": False,
            },
            meta={"run_id": run_id},
        ),
        _event(
            "assistant_message",
            {"content": "second search", "partial": False},
            meta={"run_id": run_id},
        ),
        _event(
            "tool_call_request",
            {
                "tool_call_id": "rejected-call",
                "tool_name": "web_search",
                "args": {"query": "risky"},
            },
            meta={"run_id": run_id},
        ),
        _event(
            "tool_call_result",
            {
                "tool_call_id": "rejected-call",
                "tool_name": "web_search",
                "content": "rejected search payload",
                "is_error": False,
            },
            meta={"run_id": run_id},
        ),
        _event(
            "run_error",
            {
                "code": "content_policy",
                "message": "blocked",
                "run_id": run_id,
                "sanitize_failed_model_call": True,
            },
        ),
    ]
    for event in events:
        _append(store, session, event)

    assert any(message.content == "rejected search payload" for message in session.messages)
    assert [(message.role, message.content) for message in session.llm_messages] == [
        ("user", "rejected question"),
        ("assistant", "first search"),
        ("tool", "safe search payload"),
        ("assistant", "上一轮因模型安全限制未能完成，受限内容不再重放。"),
    ]

    fake = _ScriptedLLMClient(script=[[LLMTurnDone(stop_reason="end_turn")]])
    conv = _conversation(tmp_path, session=session, store=store, llm=fake)
    list(conv.stream("fresh question"))

    sent = "\n".join(str(message.get("content", "")) for message in fake.received[0])
    assert "fresh question" in sent
    assert "rejected question" in sent
    assert "safe search payload" in sent
    assert "second search" not in sent
    assert "rejected search payload" not in sent
    assert "受限内容不再重放" in sent


def test_content_policy_failure_on_first_model_call_does_not_replay_user_input() -> None:
    run_id = "first-call-rejected"
    session = Session.new(title="t", persona="default", model="m")
    session.events.extend(
        [
            _event(
                "user_message",
                {"content": "blocked raw user input"},
                meta={"run_id": run_id},
            ),
            _event(
                "run_error",
                {
                    "code": "content_policy",
                    "message": "blocked",
                    "run_id": run_id,
                    "sanitize_failed_model_call": True,
                },
            ),
        ]
    )

    assert [(message.role, message.content) for message in session.messages] == [
        ("user", "blocked raw user input")
    ]
    assert [(message.role, message.content) for message in session.llm_messages] == [
        ("assistant", "上一轮因模型安全限制未能完成，受限内容不再重放。")
    ]


def test_legacy_bad_request_after_tool_result_sanitizes_last_transaction() -> None:
    run_id = "legacy-bad-request"
    session = Session.new(title="t", persona="default", model="m")
    session.events.extend(
        [
            _event("user_message", {"content": "question"}, meta={"run_id": run_id}),
            _event(
                "assistant_message",
                {"content": "searching", "partial": False},
                meta={"run_id": run_id},
            ),
            _event(
                "tool_call_result",
                {
                    "tool_call_id": "legacy-call",
                    "tool_name": "web_search",
                    "content": "legacy rejected payload",
                    "is_error": False,
                },
                meta={"run_id": run_id},
            ),
            _event(
                "run_error",
                {"code": "bad_request", "message": "bad request", "run_id": run_id},
            ),
        ]
    )

    assert [(message.role, message.content) for message in session.llm_messages] == [
        ("user", "question"),
        ("assistant", "上一轮工具结果未被模型接受，相关内容不再重放。"),
    ]


def test_malformed_tool_call_sanitizes_false_execution_claim() -> None:
    run_id = "run-malformed"
    session = Session.new(title="t", persona="default", model="m")
    session.events.extend(
        [
            _event("user_message", {"content": "开始执行"}, meta={"run_id": run_id}),
            _event(
                "assistant_message",
                {"content": "我来执行", "partial": False},
                meta={"run_id": run_id},
            ),
            _event(
                "run_error",
                {
                    "code": "malformed_tool_call",
                    "message": "工具没有执行",
                    "run_id": run_id,
                    "sanitize_failed_model_call": True,
                },
            ),
        ]
    )

    assert [(message.role, message.content) for message in session.llm_messages] == [
        ("user", "开始执行"),
        ("assistant", "上一轮工具参数连续无效，宿主没有执行工具或发起授权。"),
    ]


def test_edit_resend_latest_uses_prefix_context_and_appends_rewrite(tmp_path: Path) -> None:
    fake = _ScriptedLLMClient(
        script=[
            [LLMTextDelta(text="old answer"), LLMTurnDone(stop_reason="end_turn")],
            [LLMTextDelta(text="new answer"), LLMTurnDone(stop_reason="end_turn")],
        ]
    )
    conv = _conversation(tmp_path, llm=fake)

    list(conv.stream("old question"))
    list(conv.edit_resend_latest("new question", expected_user_content="old question"))

    assert [ev.type for ev in conv.session.events].count("turn_rewrite") == 1
    assert [(m.role, m.content) for m in conv.session.messages] == [
        ("user", "new question"),
        ("assistant", "new answer"),
    ]

    second_prompt = "\n".join(str(m.get("content", "")) for m in fake.received[1])
    assert "new question" in second_prompt
    assert "old question" not in second_prompt
    assert "old answer" not in second_prompt


def test_edit_resend_relocates_late_recovered_result_in_prefix(tmp_path: Path) -> None:
    store = JsonlSessionStore(base_dir=tmp_path / "sessions")
    session = Session.new(
        title="t",
        persona="default",
        model="deepseek/deepseek-chat",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
    )
    store.create(session)
    old_run = "old-run"
    for event in [
        _event("user_message", {"content": "old tool turn"}, meta={"run_id": old_run}),
        _event(
            "assistant_message",
            {"content": "", "partial": False},
            meta={"run_id": old_run},
        ),
        _event(
            "tool_call_request",
            {
                "tool_call_id": "provider-call",
                "event_tool_call_id": "event-call",
                "tool_name": "exec_command",
                "args": {},
            },
            meta={"run_id": old_run},
        ),
        _event("user_message", {"content": "later turn"}, meta={"run_id": "later-run"}),
        _event(
            "assistant_message",
            {"content": "later answer", "partial": False},
            meta={"run_id": "later-run"},
        ),
        _event(
            "tool_call_result",
            {
                "tool_call_id": "provider-call",
                "event_tool_call_id": "event-call",
                "tool_name": "exec_command",
                "content": "interrupted",
                "is_error": True,
                "result_origin": "host_reconciliation",
            },
            meta={"run_id": old_run},
        ),
        _event("user_message", {"content": "edit me"}, meta={"run_id": "target-run"}),
        _event(
            "assistant_message",
            {"content": "old target answer", "partial": False},
            meta={"run_id": "target-run"},
        ),
    ]:
        _append(store, session, event)
    fake = _ScriptedLLMClient(
        script=[[LLMTextDelta(text="replacement"), LLMTurnDone(stop_reason="end_turn")]]
    )
    conv = _conversation(tmp_path, session=session, store=store, llm=fake)

    list(conv.edit_resend_latest("edited", expected_user_content="edit me"))

    sent = fake.received[0]
    assistant_index = next(index for index, item in enumerate(sent) if item.get("tool_calls"))
    assert sent[assistant_index + 1]["role"] == "tool"
    assert sent[assistant_index + 1]["tool_call_id"] == "provider-call"
    assert sum(item.get("tool_call_id") == "provider-call" for item in sent) == 1


def test_edit_resend_uses_the_same_tool_budget_stop_semantics(tmp_path: Path) -> None:
    tool_use: list[LLMStreamEvent] = [
        LLMToolCallDelta(
            index=0,
            tool_call_id="edit-call",
            tool_name="echo",
            args_json_delta='{"message":"evidence"}',
        ),
        LLMTurnDone(stop_reason="tool_use"),
    ]
    fake = _ScriptedLLMClient(
        script=[
            [LLMTextDelta(text="old answer"), LLMTurnDone(stop_reason="end_turn")],
            tool_use,
            tool_use,
            [LLMTextDelta(text="bounded answer"), LLMTurnDone(stop_reason="end_turn")],
        ]
    )
    conv = _conversation(
        tmp_path,
        llm=fake,
        tool_registry=ToolRegistry([_EchoTool()]),
        tool_run_policy=ToolRunPolicy(max_model_continuations=1),
    )
    list(conv.stream("old question"))
    events = list(conv.edit_resend_latest("new question", expected_user_content="old question"))

    done = next(event for event in events if isinstance(event, TurnDone))
    assert done.stop_reason == "budget_exhausted"
    assert done.budget_dimension == "model_continuations"
    assert done.total_tool_calls == 2


def test_edit_resend_latest_preserves_attachments(tmp_path: Path) -> None:
    fake = _ScriptedLLMClient(
        script=[
            [LLMTurnDone(stop_reason="end_turn")],
            [LLMTurnDone(stop_reason="end_turn")],
        ]
    )
    conv = _conversation(tmp_path, llm=fake)
    attachment = AttachmentRef(
        asset_id="a" * 64,
        display_name="report.pdf",
        kind="document",
        media_type="application/pdf",
        size_bytes=10,
        sha256="a" * 64,
    )

    list(conv.stream("read", attachments=[attachment]))
    list(conv.edit_resend_latest("read carefully", expected_user_content="read"))

    user = next(message for message in conv.session.messages if message.role == "user")
    assert user.content == "read carefully"
    assert user.attachments == [attachment]
    for request in fake.received:
        visible_user = next(
            message
            for message in request
            if message["role"] == "user" and "report.pdf" in str(message["content"])
        )
        assert isinstance(visible_user["content"], str)
        assert "session_files" in visible_user["content"]
        assert "report.pdf" in visible_user["content"]


def test_edit_resend_latest_replaces_attachments_and_allows_attachment_only(
    tmp_path: Path,
) -> None:
    fake = _ScriptedLLMClient(
        script=[
            [LLMTurnDone(stop_reason="end_turn")],
            [LLMTurnDone(stop_reason="end_turn")],
        ]
    )
    conv = _conversation(tmp_path, llm=fake)
    original = AttachmentRef(
        asset_id="c" * 64,
        display_name="original.txt",
        kind="document",
        media_type="text/plain",
        size_bytes=10,
        sha256="c" * 64,
    )
    replacement = AttachmentRef(
        asset_id="d" * 64,
        display_name="replacement.txt",
        kind="document",
        media_type="text/plain",
        size_bytes=20,
        sha256="d" * 64,
    )

    list(conv.stream("old", attachments=[original]))
    target_uuid = next(
        event.uuid for event in reversed(conv.session.active_events) if event.type == "user_message"
    )
    list(
        conv.edit_resend_latest(
            "",
            attachments=[replacement],
            expected_user_uuid=target_uuid,
            expected_user_content="old",
        )
    )

    user = next(message for message in conv.session.messages if message.role == "user")
    assert user.content == ""
    assert user.attachments == [replacement]


def test_edit_resend_latest_explicit_empty_attachments_removes_original(
    tmp_path: Path,
) -> None:
    fake = _ScriptedLLMClient(
        script=[
            [LLMTurnDone(stop_reason="end_turn")],
            [LLMTurnDone(stop_reason="end_turn")],
        ]
    )
    conv = _conversation(tmp_path, llm=fake)
    original = AttachmentRef(
        asset_id="e" * 64,
        display_name="original.pdf",
        kind="document",
        media_type="application/pdf",
        size_bytes=10,
        sha256="e" * 64,
    )

    list(conv.stream("old", attachments=[original]))
    list(
        conv.edit_resend_latest(
            "text only",
            attachments=[],
            expected_user_content="old",
        )
    )

    user = next(message for message in conv.session.messages if message.role == "user")
    assert user.content == "text only"
    assert user.attachments == []


def test_edit_resend_latest_rejects_stale_user_uuid(tmp_path: Path) -> None:
    fake = _ScriptedLLMClient(script=[[LLMTurnDone(stop_reason="end_turn")]])
    conv = _conversation(tmp_path, llm=fake)
    list(conv.stream("old"))

    with pytest.raises(AgentError, match="最后一条用户消息已变化"):
        list(
            conv.edit_resend_latest(
                "new",
                expected_user_uuid="stale-user-uuid",
                expected_user_content="old",
            )
        )


def test_edit_resend_latest_reinjects_image_evidence_boundary(tmp_path: Path) -> None:
    fake = _ScriptedLLMClient(
        script=[
            [LLMTurnDone(stop_reason="end_turn")],
            [LLMTurnDone(stop_reason="end_turn")],
        ]
    )
    conv = _conversation(tmp_path, llm=fake)
    image = AttachmentRef(
        asset_id="b" * 64,
        display_name="screenshot.png",
        kind="image",
        media_type="image/png",
        size_bytes=10,
        sha256="b" * 64,
    )

    list(conv.stream("look", attachments=[image]))
    list(conv.edit_resend_latest("look carefully", expected_user_content="look"))

    assert len(fake.received) == 2
    for messages in fake.received:
        assert any(
            message.get("role") == "system"
            and "<image_evidence_boundary>" in str(message.get("content", ""))
            for message in messages
        )


def test_stream_first_llm_failure_persists_user_turn(tmp_path: Path) -> None:
    conv = _conversation(
        tmp_path,
        llm=_FailingLLMClient(),
    )

    with pytest.raises(RuntimeError, match="llm init failed"):
        list(conv.stream("question before failure"))

    assert [ev.type for ev in conv.session.events] == [
        "session_meta",
        "user_message",
        "assistant_phase",
    ]
    assert [(m.role, m.content) for m in conv.session.messages] == [
        ("user", "question before failure"),
    ]


def test_stream_context_render_failure_persists_user_before_failure(tmp_path: Path) -> None:
    def fail_renderer(message: Message, client: LanguageModel) -> dict[str, Any]:
        del client
        if "evidence.png" in message.content:
            assert not message.attachments
            raise RuntimeError("attachment render failed")
        return message.to_openai()

    conv = _conversation(
        tmp_path,
        llm=_ScriptedLLMClient(),
        message_renderer=fail_renderer,
    )
    attachment = AttachmentRef(
        asset_id="a" * 64,
        display_name="evidence.png",
        kind="image",
        media_type="image/png",
        size_bytes=8,
        sha256="a" * 64,
    )

    with pytest.raises(RuntimeError, match="attachment render failed"):
        list(
            conv.stream(
                "question survives context failure",
                attachments=[attachment],
                user_event_id="stable-user-id",
            )
        )

    assert [ev.type for ev in conv.session.events] == [
        "session_meta",
        "user_message",
    ]
    user = conv.session.events[-1]
    assert user.uuid == "stable-user-id"
    assert user.payload == {
        "content": "question survives context failure",
        "attachments": [attachment.to_dict()],
    }


def test_stream_commits_user_before_first_cancel_check(tmp_path: Path) -> None:
    from agent.runtime.cancellation import CancellationToken, CancelReason, RunCancelled

    token = CancellationToken()
    assert token.cancel(CancelReason.EXPLICIT_REQUEST)
    conv = _conversation(
        tmp_path,
        llm=_ScriptedLLMClient(),
    )

    with pytest.raises(RunCancelled):
        list(
            conv.stream(
                "keep this cancelled question",
                user_event_id="cancelled-user-id",
                cancel_check=token.raise_if_cancelled,
            )
        )

    assert [ev.type for ev in conv.session.events] == [
        "session_meta",
        "user_message",
        "assistant_message",
    ]
    assert conv.session.events[1].uuid == "cancelled-user-id"
    assert conv.session.events[1].payload == {"content": "keep this cancelled question"}
    assert conv.session.events[2].payload == {
        "content": "",
        "partial": True,
        "interruption_reason": "explicit_request",
        "phase": "unknown",
    }


def test_stream_persist_before_build_does_not_duplicate_model_user_input(
    tmp_path: Path,
) -> None:
    fake = _ScriptedLLMClient(script=[[LLMTurnDone(stop_reason="end_turn")]])
    conv = _conversation(tmp_path, llm=fake)

    list(conv.stream("exactly once"))

    matching = [
        message
        for message in fake.received[0]
        if message.get("role") == "user" and message.get("content") == "exactly once"
    ]
    assert len(matching) == 1


def test_edit_resend_latest_first_llm_failure_persists_rewrite_and_user(
    tmp_path: Path,
) -> None:
    store = JsonlSessionStore(base_dir=tmp_path / "sessions")
    session = Session.new(
        title="t",
        persona="default",
        model="deepseek/deepseek-chat",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
    )
    store.create(session)
    old_user = _event("user_message", {"content": "old question"})
    old_assistant = _event("assistant_message", {"content": "old answer", "partial": False})
    _append(store, session, old_user)
    _append(store, session, old_assistant)
    conv = _conversation(
        tmp_path,
        session=session,
        store=store,
        llm=_FailingLLMClient(),
    )

    with pytest.raises(RuntimeError, match="llm init failed"):
        list(conv.edit_resend_latest("new question", expected_user_content="old question"))

    assert [ev.type for ev in conv.session.events] == [
        "session_meta",
        "user_message",
        "assistant_message",
        "turn_rewrite",
        "user_message",
        "assistant_phase",
    ]
    assert [(m.role, m.content) for m in conv.session.messages] == [
        ("user", "new question"),
    ]


def test_edit_resend_latest_commits_new_branch_before_context_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = JsonlSessionStore(base_dir=tmp_path / "sessions")
    session = Session.new(
        title="t",
        persona="default",
        model="deepseek/deepseek-chat",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
    )
    store.create(session)
    _append(store, session, _event("user_message", {"content": "old question"}))
    _append(
        store,
        session,
        _event("assistant_message", {"content": "old answer", "partial": False}),
    )
    fake = _ScriptedLLMClient(
        script=[[LLMTextDelta(text="new answer"), LLMTurnDone(stop_reason="stop")]]
    )
    conv = _conversation(
        tmp_path,
        session=session,
        store=store,
        llm=fake,
    )
    original_build = ContextBuilder.build_openai_messages_first_turn_stream

    def assert_committed_before_build(
        *args: Any, **kwargs: Any
    ) -> Generator[Any, None, AssembledRequest]:
        assert [event.type for event in conv.session.events][-2:] == [
            "turn_rewrite",
            "user_message",
        ]
        assert [(message.role, message.content) for message in conv.session.messages] == [
            ("user", "new question"),
        ]
        return (yield from original_build(*args, **kwargs))

    monkeypatch.setattr(
        ContextBuilder,
        "build_openai_messages_first_turn_stream",
        assert_committed_before_build,
    )

    list(conv.edit_resend_latest("new question", expected_user_content="old question"))

    assert [(message.role, message.content) for message in conv.session.messages] == [
        ("user", "new question"),
        ("assistant", "new answer"),
    ]


def test_user_event_id_retry_rejects_different_content(tmp_path: Path) -> None:
    fake = _ScriptedLLMClient(script=[[LLMTextDelta(text="ok"), LLMTurnDone(stop_reason="stop")]])
    conv = _conversation(tmp_path, llm=fake)
    list(conv.stream("first", user_event_id="stable-message-id"))
    replay = list(conv.stream("first", user_event_id="stable-message-id"))

    assert any(isinstance(event, TextDelta) and event.text == "ok" for event in replay)
    assert len(fake.received) == 1

    with pytest.raises(ValueError, match="user_event_id_conflict"):
        list(conv.stream("different", user_event_id="stable-message-id"))


def test_edit_refuses_an_append_after_planning_without_touching_the_new_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JsonlSessionStore(tmp_path / "sessions")
    fake = _ScriptedLLMClient()
    conv = _conversation(tmp_path, store=store, llm=fake)
    list(conv.stream("original"))
    arrived = _event("user_message", {"content": "arrived meanwhile"})

    def append_before_publication() -> None:
        _append(store, conv.session, arrived)

    monkeypatch.setattr(
        TurnSkills, "skill_catalog_state_event", staticmethod(append_before_publication)
    )
    with pytest.raises(AgentError, match="历史已变化"):
        list(conv.edit_resend_latest("replacement", expected_user_content="original"))
    reopened = store.load(conv.session.session_id)
    assert [m.content for m in reopened.messages if m.role == "user"] == [
        "original",
        "arrived meanwhile",
    ]
    assert not any(event.type == "turn_rewrite" for event in reopened.events)
    assert len(fake.received) == 1
