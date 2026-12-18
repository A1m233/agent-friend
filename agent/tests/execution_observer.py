"""Observe the actual executions created by the public conversation entry points."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest
    from agent.conversation_engine.execution import Execution

    from agent import Conversation


def observe_executions(
    conversation: Conversation, monkeypatch: pytest.MonkeyPatch
) -> list[Execution]:
    create = conversation.execution
    executions: list[Execution] = []

    def capture() -> Execution:
        execution = create()
        executions.append(execution)
        return execution

    monkeypatch.setattr(conversation, "execution", capture)
    return executions


def assert_execution_released(conversation: Conversation, previous: Execution) -> None:
    """Resources close even when the test retains the driver past its lifetime."""
    assert previous.run.model is None
    assert previous.run.tool_context is None
    following = conversation.execution()
    assert following.run is not previous.run
    assert following.run.run_id is None
    assert following.run.tool_state is None
    assert following.run.tool_context is None
    assert following.run.model is None
    assert following.skills.snapshot is None
