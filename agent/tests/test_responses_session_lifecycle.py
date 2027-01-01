"""Exercise the real continuation owner through durable conversation boundaries."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from agent.conversation_events import ToolCallResult
from agent.image_reading import ImageReadingService
from agent.runtime.cancellation import CancellationToken, CancelReason, RunCancelled
from agent.runtime.steering import RunInputBuffer
from agent.session_requests.user_input import UserInput
from agent.sessions import Event
from agent.system_prompt import DESKTOP_CHAT_SURFACE
from llm_providers.connections import (
    ConnectionDefinition,
    CustomModel,
    ModelDirectory,
    model_reference,
)
from llm_providers.spec import ProviderSpec

from agent import (
    BUILTIN_DEFAULT_PERSONA_ID,
    AttachmentStore,
    JsonlSessionStore,
    MarkdownPromptBuilder,
    NaiveContextManager,
    PersonaCatalog,
    SessionManager,
    SessionPersistError,
    ToolRegistry,
    ToolResult,
)
from llm_providers import (
    LLMClient,
    LLMStreamEvent,
    LLMTextDelta,
    LLMTurnDone,
    ModelRequest,
    MultimodalInputAdapter,
    default_model_runtime_config,
)

from .test_generated_images import png
from .test_output_history_publication import _Probe

_CONNECTION = ConnectionDefinition(
    id="00000000-0000-4000-8000-000000000001",
    name="fixture",
    base_url="http://127.0.0.1:1/v1",
    protocol="responses",
    models=(
        CustomModel("00000000-0000-4000-8000-000000000002", "model", 128_000),
        CustomModel("00000000-0000-4000-8000-000000000003", "alternative", 128_000),
    ),
)
_DEFAULT, _OTHER = (model_reference(_CONNECTION.id, item.id) for item in _CONNECTION.models)


class _Gateway:
    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.channels: list[Mock] = []
        self.requests: list[ModelRequest] = []
        self.invoke_tool = False
        self.cancel_at_done: CancellationToken | None = None

    @property
    def previous(self) -> list[str | None]:
        return [frame.get("previous_response_id") for frame in self.frames]

    def channel(self) -> Mock:
        channel = Mock()
        channel.connected.return_value = True
        channel.open.side_effect = self.receive
        self.channels.append(channel)
        return channel

    def receive(self, spec: ProviderSpec, payload: bytes, witness: object, *_: object) -> MagicMock:
        self.frames.append(json.loads(payload))
        index = len(self.frames)
        output: dict[str, Any] = {"id": f"item-{index}", "status": "completed"}
        if self.invoke_tool:
            self.invoke_tool = False
            output.update(type="function_call", call_id="call", name="probe", arguments="{}")
        else:
            output.update(
                type="message",
                role="assistant",
                phase="final_answer",
                content=[{"type": "output_text", "text": "reply"}],
            )
        response = {
            "id": f"response-{index}",
            "model": spec.model,
            "status": "completed",
            "output": [output],
        }
        stream = MagicMock(request_witness=witness, request_id=None)
        stream.__iter__.return_value = [{"type": "response.completed", "response": response}]
        return stream


def _create(manager: SessionManager) -> str:
    return manager.create(
        persona="default", persona_id=BUILTIN_DEFAULT_PERSONA_ID, model=_DEFAULT
    ).session_id


_Runtime = tuple[SessionManager, _Gateway, JsonlSessionStore, _Probe]


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Runtime]:
    model = _Gateway()
    directory = ModelDirectory([_CONNECTION])
    stream = LLMClient.stream

    def record(client: LLMClient, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        model.requests.append(request)
        if request.control.responses_run is None:
            yield LLMTextDelta(text="auxiliary")
            yield LLMTurnDone(stop_reason="end_turn")
            return
        events = stream(client, request)
        try:
            for event in events:
                if isinstance(event, LLMTurnDone) and model.cancel_at_done is not None:
                    model.cancel_at_done.cancel(CancelReason.EXPLICIT_REQUEST)
                yield event
        finally:
            close = getattr(events, "close", None)
            if callable(close):
                close()

    monkeypatch.setattr(LLMClient, "stream", record)
    monkeypatch.setattr("llm_providers.responses.exchange.SocketChannel", model.channel)
    monkeypatch.setattr(
        "llm_providers.responses.stream.open_responses_stream",
        Mock(side_effect=AssertionError("unexpected HTTP request")),
    )
    assets = AttachmentStore(tmp_path / "assets")
    adapter = MultimodalInputAdapter(open_asset=assets.open)

    class ImageProbe(_Probe):
        def invoke(self, args: dict[str, Any]) -> ToolResult:
            self.calls += 1
            image = ImageReadingService(assets).snapshot(png(), display_name="sample.png").image
            return ToolResult("snapshot", images=(image,))

    probe = ImageProbe()
    store = JsonlSessionStore(tmp_path / "sessions")
    catalog = PersonaCatalog(external_dir=tmp_path / "personas")
    manager = SessionManager(
        store=store,
        llm_client_factory=lambda config: LLMClient(
            directory.build_spec(config, api_key="fixture"), network_retries=0
        ),
        prompt_builder_factory=lambda pid: MarkdownPromptBuilder(persona_id=pid, catalog=catalog),
        context_manager_factory=NaiveContextManager,
        tool_registry=ToolRegistry([probe]),
        message_renderer=adapter.render_message,
        message_budget_renderer=adapter.render_budget_message,
    )
    try:
        yield manager, model, store, probe
    finally:
        manager.close()


def test_resident_transport_survives_tools_and_reconstructed_turns(runtime: _Runtime) -> None:
    manager, model, _, probe = runtime
    sid = _create(manager)
    other = _create(manager)
    model.invoke_tool = True
    for session_id in (sid, sid, other, sid):
        conversation = manager.start_conversation(manager.open(session_id))
        list(conversation.stream("question", surface=DESKTOP_CHAT_SURFACE))
    assert probe.calls == 1
    for old, new in ((1, 2), (2, 4)):
        left, right = model.requests[old], model.requests[new]
        assert right.messages[: len(left.messages)] == left.messages
        assert right.messages[len(left.messages)]["content"] == "reply"
    assert model.previous == [None, "response-1", "response-2", None, "response-3"]
    assert [str(frame["input"]).count("data:image/") for frame in model.frames] == [0, 1, 0, 0, 0]
    first, tool, second, unrelated, third = [r.control.responses_run for r in model.requests]
    assert first is tool and first is not None
    assert second is not None and second is not first
    assert third is not None and third is not second
    assert first.session is second.session is third.session
    assert unrelated is not None and unrelated.session is not first.session
    assert not manager.release_idle_runtime(sid, manager.resident_states()[other])
    model.channels[0].close.assert_not_called()
    assert manager.release_idle_runtime(sid, manager.resident_states()[sid])
    model.channels[0].close.assert_called_once()
    model.channels[1].close.assert_not_called()
    list(manager.start_conversation(manager.open(sid)).stream("after eviction"))
    assert model.previous[-1] is None
    assert str(model.frames[-1]["input"]).count("data:image/") == 1
    keys = [frame["prompt_cache_key"] for frame in model.frames]
    assert keys[0] and sid not in keys[0]
    assert keys[0] == keys[1] == keys[2] == keys[4] == keys[5] != keys[3]
    manager.delete(other)
    model.channels[1].close.assert_called_once()
    manager.close()
    model.channels[2].close.assert_called_once()


def test_cold_companionship_wake_sends_full_history_with_same_key(runtime: _Runtime) -> None:
    manager, model, _, probe = runtime
    sid = manager.create(
        persona="default",
        persona_id=BUILTIN_DEFAULT_PERSONA_ID,
        model=_DEFAULT,
        origin_kind="inner_world",
    ).session_id

    def wake(run_id: str) -> None:
        conversation = manager.start_conversation(manager.open_for_execution(sid), allow_inner=True)
        list(
            conversation.dispatch_system_turn(
                source_kind="companionship",
                system_prompt_addendum="Check recent changes",
                tool_mode="normal",
                presentation="none",
                run_id=run_id,
            )
        )

    model.invoke_tool = True
    wake("first")
    assert probe.calls == 1
    assert manager.release_idle_runtime(sid, manager.resident_states()[sid])
    wake("second")
    assert model.previous == [None, "response-1", None]
    keys = {frame["prompt_cache_key"] for frame in model.frames}
    assert len(keys) == 1 and all(key and sid not in key for key in keys)
    session = manager.open_for_execution(sid)
    event = next(e for e in reversed(session.events) if e.type == "assistant_message")
    observation = event.meta["context_usage"]["cache_diagnostics"]["observation"]
    structure = observation["structure"]
    assert structure["transport_mode"] == "ws_full"
    assert structure["comparison_scope"] == "cross_companionship_wake"
    assert structure["cross_turn_relation"] == "strict_extension"
    assert structure["lost_prefix_items"] == 0


@pytest.mark.parametrize("boundary", ["assistant_completed", "tool_call_received"])
def test_unpublished_response_cannot_be_used_or_dispatch_tools(
    runtime: _Runtime, boundary: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, model, store, probe = runtime
    conversation = manager.start_conversation(manager.open(_create(manager)))
    model.invoke_tool = boundary == "tool_call_received"
    append = store.append_events

    def reject_output(sid: str, events: list[Event]) -> None:
        if any(
            event.type == "rollout_commit" and event.payload["boundary"] == boundary
            for event in events
        ):
            raise SessionPersistError("output not committed")
        append(sid, events)

    monkeypatch.setattr(store, "append_events", reject_output)
    with pytest.raises(SessionPersistError, match="output not committed"):
        list(conversation.stream("request"))
    assert probe.calls == 0
    model.channels[0].close.assert_called_once()


def test_edit_first_question_replaces_tool_image_and_answer(runtime: _Runtime) -> None:
    manager, model, _, probe = runtime
    sid = _create(manager)
    model.invoke_tool = True
    conversation = manager.start_conversation(manager.open(sid))
    list(conversation.stream("original-question", user_event_id="original"))
    assert "data:image/" in str(model.frames[1]["input"])
    list(conversation.edit_resend_latest("replacement", expected_user_uuid="original"))
    model.channels[0].close.assert_called_once()
    assert model.previous == [None, "response-1", None]
    current = model.frames[-1]["input"]
    assert "replacement" in str(current)
    assert "original-question" not in str(current)
    assert "data:image/" not in str(current)
    assert not any(item.get("role") == "assistant" for item in current)
    assert probe.calls == 1


def test_steering_after_dispatch_sends_tool_image_and_new_input_once(runtime: _Runtime) -> None:
    manager, model, _, probe = runtime
    sid = _create(manager)
    model.invoke_tool = True
    conversation = manager.start_conversation(manager.open(sid))
    inputs = RunInputBuffer(sid, "run")
    inputs.offer(UserInput("first", "inspect", surface=DESKTOP_CHAT_SURFACE))
    for event in conversation.stream(
        "inspect",
        user_event_id="first",
        run_id="run",
        surface=DESKTOP_CHAT_SURFACE,
        input_buffer=inputs,
    ):
        if isinstance(event, ToolCallResult):
            inputs.offer(UserInput("second", "new-question", surface=DESKTOP_CHAT_SURFACE))
    assert probe.calls == 1
    assert model.previous == [None, "response-1"]
    suffix = str(model.frames[1]["input"])
    assert suffix.count("data:image/") == suffix.count("new-question") == 1
    assert "function_call_output" in suffix


def test_temporary_or_persisted_model_switch_clears_chain(runtime: _Runtime) -> None:
    manager, model, _, _ = runtime
    sid = _create(manager)
    conversation = manager.start_conversation(manager.open(sid))
    list(conversation.stream("first"))
    list(conversation.stream("temporary", model_override=default_model_runtime_config(_OTHER)))
    model.channels[0].close.assert_called_once()
    model.channels[1].close.assert_called_once()
    list(conversation.stream("default"))
    manager.update_model_config(sid, model=_DEFAULT, reasoning_preset=None)
    model.channels[2].close.assert_not_called()
    manager.update_model_config(sid, model=_OTHER, reasoning_preset=None)
    manager.update_model_config(sid, model=_DEFAULT, reasoning_preset=None)
    model.channels[2].close.assert_called_once()
    list(manager.start_conversation(manager.open(sid)).stream("restored"))
    assert model.previous == [None] * 4


def test_stop_after_completion_before_dispatch_drops_candidate(runtime: _Runtime) -> None:
    manager, model, _, probe = runtime
    conversation = manager.start_conversation(manager.open(_create(manager)))
    model.invoke_tool = True
    token = model.cancel_at_done = CancellationToken()
    with pytest.raises(RunCancelled):
        list(conversation.stream("request", cancel_check=token.raise_if_cancelled))
    assert probe.calls == 0
    assert model.previous == [None]
    model.channels[0].close.assert_called_once()


def test_private_system_generation_cannot_checkout_a_conversation(runtime: _Runtime) -> None:
    manager, model, _, _ = runtime
    conversation = manager.start_conversation(manager.open(_create(manager)))
    list(conversation.stream("question"))
    list(
        conversation.dispatch_system_turn(
            source_kind="idle_reflection",
            system_prompt_addendum="test",
            output_visibility="memory_only",
        )
    )
    assert model.requests[0].control.responses_run is not None
    assert model.requests[1].control.responses_run is None
    model.channels[0].close.assert_not_called()
