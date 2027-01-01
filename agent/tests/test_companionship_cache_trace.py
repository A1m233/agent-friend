"""Exercise cross-wake comparisons through the normal session writer and recovery path."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from llm_providers.prompt_cache_observation import build_prompt_cache_observation
from llm_providers.request_witness import witness_from_body

from agent import BUILTIN_DEFAULT_PERSONA_ID, SessionManager, ToolRegistry
from llm_providers import (
    LLMResponseDiagnostics,
    LLMStreamEvent,
    LLMTurnDone,
    LLMUsage,
    ModelRequest,
    ProviderRequestWitness,
)

from .test_session_rollout import _CountingEcho, _manager, _ToolLoopLLM


@dataclass
class _WakeModel(_ToolLoopLLM):
    requests: list[ModelRequest] = field(default_factory=list)
    witnesses: list[ProviderRequestWitness] = field(default_factory=list)
    transform: str = "test:v1"

    def stream(self, request: ModelRequest) -> Iterator[LLMStreamEvent]:
        self.requests.append(request)
        witness = witness_from_body(
            json.dumps({"messages": request.messages, "tools": request.tools}).encode(),
            provider_id="fake",
            transport="test",
            transform_identity=self.transform,
        )
        self.witnesses.append(witness)
        for event in super().stream(request):
            if isinstance(event, LLMTurnDone):
                diagnostics = LLMResponseDiagnostics(
                    request_witness=witness,
                    request_relation=witness.relation_to(request.control.previous_request_witness),
                )
                usage = LLMUsage(prompt_tokens=400, cached_prompt_tokens=0)
                observation = build_prompt_cache_observation(
                    requested_model="fake",
                    provider_id="fake",
                    message_count=len(request.messages),
                    tool_count=len(request.tools or []),
                    control=request.control,
                    usage=usage,
                    diagnostics=diagnostics,
                )
                event = replace(
                    event,
                    usage=usage,
                    diagnostics=replace(diagnostics, cache_observation=observation),
                )
            yield event


def _wake(manager: SessionManager, sid: str, run_id: str, source: str = "companionship") -> int:
    conv = manager.start_conversation(manager.open_for_execution(sid), allow_inner=True)
    list(
        conv.dispatch_system_turn(
            source_kind=source,
            system_prompt_addendum="Check recent changes",
            tool_mode="normal",
            presentation="none",
            run_id=run_id,
        )
    )
    generation = conv.cache_epoch_diagnostics["generation"]
    assert isinstance(generation, int)
    return generation


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("transform_changed", [False, True])
def test_wake_uses_last_completed_tool_followup_only_for_diagnostics(
    tmp_path: Path, restart: bool, transform_changed: bool
) -> None:
    model = _WakeModel()
    registry = ToolRegistry([_CountingEcho()])
    manager = _manager(tmp_path, model, registry=registry)
    try:
        sid = manager.create(
            persona="default",
            persona_id=BUILTIN_DEFAULT_PERSONA_ID,
            model="deepseek/deepseek-chat",
            origin_kind="inner_world",
        ).session_id
        generation = _wake(manager, sid, "first")
        initial, followup = (request.control for request in model.requests)
        assert initial.trace_context is not None
        assert initial.trace_context.comparison_precision == "unavailable"
        assert followup.trace_context is not None
        assert followup.trace_context.comparison_scope == "within_run"
        assert followup.previous_request_witness == model.witnesses[0]
        assert followup.trace_context.comparison_witness is None
        if restart:
            manager.close()
            manager = _manager(tmp_path, model, registry=registry)
        if transform_changed:
            model.transform = "test:v2"
        assert _wake(manager, sid, "second") == generation
        current = model.requests[-1].control
        assert current.previous_request_witness is None
        trace = current.trace_context
        assert trace is not None
        assert trace.comparison_scope == "cross_companionship_wake"
        assert trace.comparison_precision == "exact_item"
        assert trace.comparison_witness == model.witnesses[1]
        assert trace.comparison and trace.comparison["previous_input_tokens"] == 400
        session = manager.open_for_execution(sid)
        event = next(e for e in reversed(session.events) if e.type == "assistant_message")
        durable = event.meta["context_usage"]["cache_diagnostics"]
        assert durable["comparison_source"] == "companionship"
        assert "cross_turn_lineage" not in durable
        assert "transcript_item_digests" not in json.dumps(durable)
        structure = durable["observation"]["structure"]
        assert structure["raw_final_wire_relation"] == "baseline"
        assert structure["cross_turn_relation"] == (
            "rebase" if transform_changed else "strict_extension"
        )
    finally:
        manager.close()


@pytest.mark.parametrize(
    ("origin", "source"), [(None, "companionship"), ("inner_world", "todo_reminder")]
)
def test_wake_requires_both_session_origin_and_trigger(
    tmp_path: Path, origin: str | None, source: str
) -> None:
    model = _WakeModel()
    manager = _manager(tmp_path, model, registry=ToolRegistry([_CountingEcho()]))
    try:
        sid = manager.create(
            persona="default",
            persona_id=BUILTIN_DEFAULT_PERSONA_ID,
            model="deepseek/deepseek-chat",
            origin_kind=origin,
        ).session_id
        _wake(manager, sid, "first", source)
        _wake(manager, sid, "second", source)
        trace = model.requests[-1].control.trace_context
        assert trace is not None
        assert trace.comparison_scope == "unavailable"
        assert trace.comparison_witness is None
    finally:
        manager.close()


@pytest.mark.parametrize("restart", [False, True])
def test_user_comparison_never_uses_a_system_commit_as_its_predecessor(
    tmp_path: Path, restart: bool
) -> None:
    model = _WakeModel()
    registry = ToolRegistry([_CountingEcho()])
    manager = _manager(tmp_path, model, registry=registry)
    try:
        sid = manager.create(
            persona="default",
            persona_id=BUILTIN_DEFAULT_PERSONA_ID,
            model="deepseek/deepseek-chat",
        ).session_id
        first = manager.start_conversation(manager.open_for_execution(sid))
        list(first.stream("Hello", run_id="user-1"))
        user_witness = model.witnesses[-1]
        _wake(manager, sid, "reminder", "todo_reminder")
        assert model.witnesses[-1] != user_witness
        if restart:
            manager.close()
            manager = _manager(tmp_path, model, registry=registry)
        second = manager.start_conversation(manager.open_for_execution(sid))
        list(second.stream("Continue", run_id="user-2"))
        control = model.requests[-1].control
        trace = control.trace_context
        assert trace is not None and trace.comparison_witness is None
        if restart:
            # The latest verified commit is a reminder. Only the user-only
            # lineage from an older assistant event remains available.
            assert control.previous_request_witness is None
            assert trace.comparison_scope == "cross_process_resume"
            assert trace.comparison_precision == "domain_only"
        else:
            assert control.previous_request_witness == user_witness
            assert trace.comparison_scope == "cross_user_turn"
            assert trace.comparison_precision == "exact_item"
    finally:
        manager.close()
