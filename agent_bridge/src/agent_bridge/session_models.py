"""Shared session-scoped model mutation service."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime

from agent.runtime import AgentRuntime
from llm_providers.model_identity import is_custom_model_reference

from agent import SessionManager
from llm_providers import (
    ModelRuntimeConfig,
    all_model_ids,
)

from .errors import (
    InvalidRuntimeConfigError,
    UnsupportedModelError,
    UnsupportedReasoningPresetError,
)
from .session_turns import SessionTurnCoordinator

__all__ = ["SessionModelConflict", "SessionModelService"]


class SessionModelConflict(RuntimeError):
    """A deferred operation no longer owns the selected session or configuration."""


class SessionModelService:
    def __init__(
        self,
        session_manager: SessionManager,
        turn_coordinator: SessionTurnCoordinator,
        agent_runtime: AgentRuntime | None,
    ) -> None:
        self._sessions = session_manager
        self._turns = turn_coordinator
        self._runtime = agent_runtime

    def update(
        self,
        session_id: str,
        *,
        model: str | None = None,
        reasoning_preset: str | None = None,
        expected_created_at: datetime | None = None,
        can_apply: Callable[[], bool] | None = None,
    ) -> ModelRuntimeConfig:
        if model is None and reasoning_preset is None:
            raise InvalidRuntimeConfigError()
        if (
            model is not None
            and model not in all_model_ids()
            and not is_custom_model_reference(model)
        ):
            raise UnsupportedModelError(model)
        with ExitStack() as stack:
            if self._runtime is not None:
                stack.enter_context(self._runtime.try_reserve_session_mutation(session_id))
            stack.enter_context(self._turns.try_hold(session_id))
            if can_apply is not None and not can_apply():
                raise SessionModelConflict(session_id)
            try:
                return self._sessions.update_model_config(
                    session_id,
                    model=model,
                    reasoning_preset=reasoning_preset,
                    expected_created_at=expected_created_at,
                )
            except ValueError as exc:
                raise UnsupportedReasoningPresetError(str(exc)) from exc

    def switch(self, session_id: str, model: str) -> str:
        return self.update(session_id, model=model).model_id
