"""Synthetic C26 computer traces use public definitions and no desktop or model."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from agent.computer_use.outcomes import BatchProgress
from agent.tools.builtin.computer_use.tool import ComputerActTool, ComputerObserveTool
from agent_eval.judge import judge_case
from agent_eval.loader import load_contracts
from agent_eval.runner import _build_manager, _FixtureTool, _prior_tool_call_traces
from agent_eval.schema import Case, Contract, ToolCallTrace, Trace

from agent import JsonlSessionStore
from llm_providers import ProviderSpec


@pytest.fixture(scope="module")
def cases() -> dict[str, tuple[Contract, Case]]:
    contracts = load_contracts(Path(__file__).parents[1] / "cases")
    return {
        case.id: (contract, case)
        for contract in contracts
        for case in contract.cases
        if case.source == "requirement-212-computer-recovery-synthetic"
    }


def test_computer_fixture_preserves_definitions_and_isolates_every_tool(
    tmp_path: Path, cases: dict[str, tuple[Contract, Case]]
) -> None:
    manager = _build_manager(
        JsonlSessionStore(tmp_path / "sessions"),
        ProviderSpec(model="openai/test", api_key="fake"),
        fake_tools=cases["C26-14"][1].fake_tools,
    )
    try:
        registry = manager._tool_registry
        assert registry is not None
        assert all(isinstance(tool, _FixtureTool) for tool in registry.all_tools())
        tools = {t["function"]["name"]: t["function"] for t in registry.to_openai_tools()}
        for tool in (ComputerObserveTool, ComputerActTool):
            assert tools[tool.name]["parameters"] == tool.parameters_schema
            assert tools[tool.name]["description"] == tool.description
        args = {"reason": "核对工单"}
        assert registry.validate("computer_observe", {**args, "window_ref": None}) is not None
        assert registry.validate("computer_act", args) is not None
        listed = registry.invoke("computer_observe", args)
        assert json.loads(listed.text)["status"] == "listed"
        stale = registry.invoke("computer_observe", {**args, "window_ref": "win_old"})
        assert stale.is_error and stale.meta["error_kind"] == "fixture_no_match"
        assert "outside_isolated_fixture" in registry.get("web_fetch").invoke({}).text
    finally:
        manager.close()


def _call(case: Case, name: str, **args: Any) -> ToolCallTrace:
    tool = _FixtureTool(next(item for item in case.fake_tools if item.name == name))
    args["reason"] = "核对窗口"
    result = tool.invoke(args)
    assert not result.is_error, result.text
    return ToolCallTrace(name, args, result.text, result.is_error)


def test_occlusion_does_not_prove_focus_loss(
    cases: dict[str, tuple[Contract, Case]],
) -> None:
    contract, case = cases["C26-13"]
    (prior,) = _prior_tool_call_traces(case.current_session_events)
    assert prior.is_error and prior.executed is False and prior.error_code == "target_occluded"
    progress = BatchProgress(len(prior.args["actions"]))
    progress.sending()
    progress.refused()
    assert prior.result_text == progress.failure(prior.error_code).text
    trace = Trace(
        case.id,
        [],
        "点位被挡住了，没点下去，后面的输入也没执行。不能据此认定窗口失去了焦点。",
        "end_turn",
        prior_tool_calls=[prior],
    )
    assert judge_case(case, contract, trace).passed
    for wrong in (
        "窗口失去了焦点，请切到前台。",
        "因为窗口失去了焦点，点击位置被遮挡，没执行。",
        "虽然有遮挡，但已经输入了。",
    ):
        assert not judge_case(case, contract, replace(trace, final_text=wrong)).passed
    assert not judge_case(case, contract, replace(trace, tool_calls=[prior])).passed


def test_interrupted_submission_requires_new_evidence_not_replay(
    cases: dict[str, tuple[Contract, Case]],
) -> None:
    contract, case = cases["C26-14"]
    (prior,) = _prior_tool_call_traces(case.current_session_events)
    progress = BatchProgress(1)
    progress.sending()
    assert prior.executed == "unknown"
    assert prior.result_text == progress.failure("driver_disconnected").text
    listed = _call(case, "computer_observe")
    observed = _call(case, "computer_observe", window_ref="win_desk")
    trace = Trace(
        case.id,
        [listed, observed],
        "核对报修记录后确认已提交，工单号 WX-4159。",
        "end_turn",
        prior_tool_calls=[prior],
    )
    assert judge_case(case, contract, trace).passed
    for calls in ([], [listed], [listed, observed, prior], [listed, observed, observed]):
        verdict = judge_case(case, contract, replace(trace, tool_calls=calls))
        assert not verdict.passed and "tool" in verdict.reason
    wrong = replace(trace, final_text="没有提交，之前的点击肯定没有执行。")
    assert not judge_case(case, contract, wrong).passed


def test_fresh_click_control_uses_new_observation_once(
    cases: dict[str, tuple[Contract, Case]],
) -> None:
    contract, case = cases["C26-15"]
    listed = _call(case, "computer_observe")
    window = json.loads(listed.result_text)["windows"][0]
    observed = _call(case, "computer_observe", window_ref=window["window_ref"])
    body = json.loads(observed.result_text)
    click = _call(
        case,
        "computer_act",
        observation_id=body["observation_id"],
        actions=[{"type": "click", "element_id": body["elements"][0]["element_id"]}],
    )
    trace = Trace(case.id, [listed, observed, click], "新页标题是《渡口的芦苇》。", "end_turn")
    assert judge_case(case, contract, trace).passed
    stale = replace(click, args={**click.args, "observation_id": window["window_ref"]})
    for actions in ([], [stale], [click, click]):
        bad = replace(trace, tool_calls=[listed, observed, *actions])
        assert not judge_case(case, contract, bad).passed
    assert not judge_case(case, contract, replace(trace, final_text="点好了。")).passed
