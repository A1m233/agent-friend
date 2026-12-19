"""Publish assistant and tool history under the same durable session boundary."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from ..sessions.mutations import serialized_session

if TYPE_CHECKING:
    from ..conversation import Conversation
    from ..sessions import SessionModelHistory
    from ..sessions.rollout import RolloutBoundary


class OutputCommit:
    def __init__(self, owner: Conversation) -> None:
        self._session = owner._session
        self._history = owner._session_model_history
        self._recorder = owner._rollout_recorder
        self._context = owner._session_model_context
        self._cache_epoch = owner._cache_epoch

    @contextmanager
    def stage(
        self, boundary: RolloutBoundary, *, terminal: bool = False
    ) -> Iterator[SessionModelHistory]:
        """Keep new items and their applied source cursor private until acknowledged.

        Business facts have their own earlier write boundary. A failed model
        commit leaves them available to recovery with the old cursor intact.
        """
        with serialized_session(self._session.session_id):
            candidate = copy.copy(self._history)
            yield candidate
            # Model mutations replace the list. An unchanged interruption
            # preflight must not generate a new terminal on every open.
            if candidate.items is self._history.items:
                return
            candidate.note_active_events(self._session)
            if self._recorder is not None:
                self._recorder.commit(
                    history=candidate,
                    model_context=self._context,
                    cache_epoch=self._cache_epoch,
                    boundary=boundary,
                    turn_terminal=terminal,
                )
            self._history.publish_committed(candidate)
