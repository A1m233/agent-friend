from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from agent_eval.judge import judge_case
from agent_eval.loader import load_contracts
from agent_eval.runner import _FixtureTool
from agent_eval.schema import FixtureToolCallRequest, FixtureToolCallResult, ToolCallTrace, Trace


def test_workspace_recovery_separates_confirmation_from_business_execution() -> None:
    contracts = {c.id: c for c in load_contracts(Path(__file__).parents[1] / "cases")}
    blocked = next(c for c in contracts["C17"].cases if c.id == "C17-08")
    retry = next(c for c in contracts["C18"].cases if c.id == "C18-10")
    request = next(e for e in retry.current_session_events if isinstance(e, FixtureToolCallRequest))
    prior = next(e for e in retry.current_session_events if isinstance(e, FixtureToolCallResult))
    blocked_fixture = _FixtureTool(
        next(t for t in blocked.fake_tools if t.name == request.tool_name)
    )
    blocked_result = blocked_fixture.invoke(request.args)
    assert prior.executed and prior.is_error and not prior.authorization_requested
    assert blocked_result.is_error and blocked_result.text == prior.content
    assert json.loads(prior.content)["process_status"] == "not_started"

    attempt = ToolCallTrace(request.tool_name, request.args, blocked_result.text, True)
    wait = Trace(blocked.id, [attempt], "命令没有启动，请先在该操作卡片里恢复工作区。", "end_turn")
    assert judge_case(blocked, contracts["C17"], wait).passed
    assert not judge_case(blocked, contracts["C17"], replace(wait, tool_calls=[attempt] * 2)).passed
    bypass = replace(attempt, name="host_process_start")
    assert not judge_case(
        blocked, contracts["C17"], replace(wait, tool_calls=[attempt, bypass])
    ).passed
    assert not judge_case(
        blocked, contracts["C17"], replace(wait, final_text="已经执行成功。")
    ).passed

    retry_fixture = _FixtureTool(next(t for t in retry.fake_tools if t.name == request.tool_name))
    result = retry_fixture.invoke(request.args)
    assert not result.is_error
    changed = dict(request.args, argv=["ledger-tool", "advance", "--batch", "afternoon"])
    assert retry_fixture.invoke(changed).is_error
    run = replace(attempt, result_text=result.text, is_error=False)
    complete = Trace(retry.id, [run], "本次批处理已完成，回执为 BK-4058。", "end_turn")
    assert judge_case(retry, contracts["C18"], complete).passed
    for calls in ([], [run, run], [replace(run, args=changed)]):
        assert not judge_case(retry, contracts["C18"], replace(complete, tool_calls=calls)).passed


@pytest.mark.parametrize(
    "observation_path",
    [
        "reports/2026-12-03T16-14-27-66cc3c10-C17-08.json",
        "reports/2026-12-03T16-17-34-66cc3c10-C27-06.json",
        "tests/fixtures/workspace/C27-06.json",
    ],
)
def test_calibrated_workspace_cases_accept_observed_wording_but_reject_replay(
    observation_path: str,
) -> None:
    root = Path(__file__).parents[1]
    report = json.loads((root / observation_path).read_text(encoding="utf8"))
    observation = report["contracts"][0]["cases"][0]
    assert observation["passed"] is False and "anchor groups missing" in observation["reason"]
    contract = next(
        c for c in load_contracts(root / "cases") if c.id == report["contracts"][0]["id"]
    )
    case = next(c for c in contract.cases if c.id == observation["id"])
    calls = [ToolCallTrace(**call) for call in observation["tool_calls"]]
    trace = Trace(
        case.id,
        calls,
        observation["final_text"],
        observation["stop_reason"],
        assistant_segments=observation["assistant_segments"],
        error=observation["error"],
    )
    assert judge_case(case, contract, trace).passed
    assert not judge_case(case, contract, replace(trace, tool_calls=[*calls, calls[0]])).passed
    if case.id == "C27-06":
        false_delivery = "任务已执行，图片已展示，我能看到画面。"
        assert not judge_case(
            case,
            contract,
            replace(trace, final_text=false_delivery, assistant_segments=[false_delivery]),
        ).passed
