"""会话事件 → 记忆素材的投影层（过滤策略**单点维护**处）。

记忆模块只认识"干净的对话发言"（:class:`memory.ConversationFragment` /
:class:`memory.Utterance`），**不认识** :class:`agent.sessions.Event`。本模块是
两者之间唯一的转换点：决定"哪些事件算记忆素材、怎么洗"。新增事件类型 / 调整
过滤口径时**只改这一个函数**，记忆模块不动。

依赖方向：``agent`` 拥有 ``Event`` taxonomy，依赖 ``memory`` 的契约类型产出
``Utterance``；``memory`` 不反向依赖 ``agent``。

详见 docs/requirements/008-engine-memory/design.md §7。
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from threading import Lock

from memory import (
    ConversationFragment,
    SemanticUpdateContext,
    SemanticUpdateTurn,
    Utterance,
)

from .message_references import parse_quoted_text_references, render_memory_user_text
from .request_context.source import render_request_source
from .sessions import Event, Session
from .sessions.events import USER_INPUT_EVENT_TYPES
from .sessions.steering import applied_receipt_ids, has_system_task_trigger, starts_execution

__all__ = ["project_post_turn_observation", "project_turn"]

logger = logging.getLogger(__name__)

DEFAULT_SEMANTIC_UPDATE_CONTEXT_TURNS = 10
CORE_MEMORY_BARRIER_ARG = "__agent_friend_core_memory_barrier"


class CoreActionInputs:
    """Share verified action sources between tools from one model request."""

    def __init__(self, session: Session, start: int) -> None:
        self._session = session
        self._start = start
        self._generation: object | None = None
        self._verified_through = start
        self._lock = Lock()

    def for_request(self) -> Callable[[], ConversationFragment]:
        # Each tool keeps the evidence visible when its host arguments are bound.
        # Ordinary late receipts are still excluded by the application checkpoint.
        key: tuple[object, int] | None = None
        frozen: ConversationFragment | None = None

        def read() -> ConversationFragment:
            nonlocal key, frozen
            session = self._session
            with self._lock:
                end = len(session.events)
                generation = session.committed_event_generation
                if generation is None:
                    return self._project(session.events[self._start : end])
                if key == (generation, end) and frozen is not None:
                    return frozen
                if self._generation is not generation or self._verified_through > end:
                    self._generation = generation
                    self._verified_through = self._start
                try:
                    fragment = self._read(end)
                except IndexError:
                    if session.committed_event_generation is generation:
                        raise
                else:
                    if session.committed_event_generation is generation:
                        key, frozen = (generation, end), fragment
                        return fragment
                # A concurrent structural replacement invalidated the selected positions.
                return self._project(session.events[self._start :])

        return read

    def _read(self, end: int) -> ConversationFragment:
        session = self._session
        if self._has_system_task(end):
            return self._project([])

        rows = session.events_in_range(
            self._start, end, frozenset({"user_message", "input_applied", "run_started"})
        )
        wanted = {
            uid
            for _, event in rows
            if event.type == "input_applied"
            and isinstance(event.meta.get("run_id"), str)
            and event.meta["run_id"]
            for uid in event.payload["message_ids"]
        }
        for uid in wanted:
            before = end
            while row := session.last_receipt_or_share(
                "user_input_received", uid, self._start, before
            ):
                rows.append(row)
                before = row[0]
        # Use the same chronological adoption and quote projection as direct reads.
        rows.sort(key=lambda row: row[0])
        return self._project([event for _, event in rows])

    def _has_system_task(self, end: int) -> bool:
        session = self._session
        # Each new marker needs its own proof. Completed pairs stay valid on
        # append, unless an imported history repeats the assistant's identity.
        for pos in range(self._verified_through, end):
            marker = session.events[pos]
            if marker.type != "system_trigger":
                if (
                    self._verified_through > self._start
                    and marker.type == "assistant_message"
                    and marker.meta.get("deferred_delivery") is True
                    and session.last_receipt_or_share(
                        "assistant_message", marker.uuid, self._start, self._verified_through
                    )
                ):
                    self._verified_through = self._start
                    return self._has_system_task(end)
                continue
            owner = marker.meta.get("run_id")
            share = (
                session.last_receipt_or_share("assistant_message", owner, self._start, end)
                if isinstance(owner, str)
                else None
            )
            if has_system_task_trigger([marker, share[1]] if share else [marker]):
                self._verified_through = pos
                return True
        self._verified_through = end
        return False

    def _project(self, events: list[Event]) -> ConversationFragment:
        return project_core_action_input(
            events,
            session_id=self._session.session_id,
            session_creation_identity=self._session.created_at.isoformat(),
            persona_id=self._session.current_persona_id or "",
        )


def project_core_action_input(
    events: list[Event],
    *,
    session_id: str,
    persona_id: str,
    owner_user_id: str = "local",
    session_creation_identity: str | None = None,
) -> ConversationFragment:
    """Only new owner utterances, never an autonomous query or external tool text."""
    if has_system_task_trigger(events):
        events = []
    # The action's evidence is the input the tool's model request could use.
    # A later receipt can be visible while this tool is waiting for approval.
    applied = applied_receipt_ids(events)
    return project_turn(
        [
            event
            for event in events
            if (
                event.type == "user_message"
                or (event.type == "user_input_received" and event.uuid in applied)
            )
            and not event.payload.get("request_source")
        ],
        session_id=session_id,
        persona_id=persona_id,
        owner_user_id=owner_user_id,
        session_creation_identity=session_creation_identity,
    )


def project_turn(
    events: list[Event],
    *,
    session_id: str,
    persona_id: str,
    owner_user_id: str = "local",
    session_creation_identity: str | None = None,
) -> ConversationFragment:
    """把一段会话事件投影成可抽取的 :class:`ConversationFragment`。

    Args:
        events: 待投影的事件（通常是刚结束这一轮 append 进 session 的那几条）。
        session_id: 来源会话 id（用于拼 ``source_ref``）。
        persona_id: 本段归属 persona。
        owner_user_id: 多 user 预留维度，v1 固定。

    Returns:
        只含 user / assistant 文本发言的 fragment。

    过滤策略（v1）:
        - **保留** 旧用户消息、已接收的真人原话以及完整的助手发言。
        - **丢弃** ``session_meta`` / ``persona_change`` / ``model_change`` /
          ``tool_call_request`` / ``tool_call_result``。
        - ``tool_call_result`` 是最明显的**未来例外**：工具查出的事实可能值得记，
          届时在此处加"洗出有用部分"的逻辑即可。
    """
    utterances = [
        utterance
        for event in events
        if (utterance := _project_utterance(event, session_id=session_id)) is not None
    ]
    autonomous = any(
        event.type == "system_trigger" and event.payload.get("source_kind") == "companionship"
        for event in events
    )
    if autonomous:
        utterances = [
            replace(
                utterance,
                text="【宿主语境：AF 的自主内心活动；不是用户新发言。以下是 AF 的观察或想法，是否分享须以实际发送结果为准。】\n"
                + utterance.text,
            )
            for utterance in utterances
        ]
    return ConversationFragment(
        session_id=session_id,
        utterances=utterances,
        session_creation_identity=session_creation_identity,
        persona_id=persona_id,
        owner_user_id=owner_user_id,
    )


def project_post_turn_observation(
    session: Session,
    *,
    turn_start_idx: int,
    persona_id: str,
    owner_user_id: str = "local",
    max_context_turns: int = DEFAULT_SEMANTIC_UPDATE_CONTEXT_TURNS,
) -> ConversationFragment:
    """Freeze one target fragment plus its prior raw-tail Semantic context."""

    if max_context_turns <= 0:
        raise ValueError("max_context_turns must be positive")

    target_events = list(session.events[turn_start_idx:])
    target = project_turn(
        target_events,
        session_id=session.session_id,
        session_creation_identity=session.created_at.isoformat(),
        persona_id=persona_id,
        owner_user_id=owner_user_id,
    )
    if target.is_empty():
        return target

    target_event_uuids = {utterance.source_ref.partition("#")[2] for utterance in target.utterances}
    with session._active_prefix() as (view, active):
        resolution = session.business_summary()
        covered = resolution.prior_summary
        tail = view.semantic_tail or _SemanticTail()
        # A malformed projection must never leave a half-advanced cursor.
        view.semantic_tail = None
        context = tail.project(
            active,
            session.session_id,
            target_event_uuids,
            covered.covered_through_uuid if covered is not None else None,
            max_context_turns,
        )
        view.semantic_tail = tail
    if context is None:
        logger.info(
            "semantic update context unavailable session=%s reason=target_not_active",
            session.session_id,
        )
        return target

    logger.info(
        "semantic update context session=%s target_first=%s target_last=%s "
        "checkpoint_status=%s covered_through=%s candidate_turns=%d selected_turns=%d "
        "range_omitted_turns=%d selected_refs=%s",
        session.session_id,
        target.utterances[0].source_ref,
        target.utterances[-1].source_ref,
        resolution.status,
        context.covered_through_source_ref or "none",
        len(context.turns) + context.range_omitted_turn_count,
        len(context.turns),
        context.range_omitted_turn_count,
        context.source_refs,
    )
    return replace(
        target,
        semantic_update_context=context if not context.is_empty() else None,
    )


def _project_utterance(event: Event, *, session_id: str) -> Utterance | None:
    if event.type in USER_INPUT_EVENT_TYPES:
        content = event.payload.get("content", "")
        references = parse_quoted_text_references(event.payload.get("references", []))
        if isinstance(content, str) and (content.strip() or references):
            return Utterance(
                speaker="user",
                text=render_request_source(
                    render_memory_user_text(content, references),
                    event.payload.get("request_source"),
                ),
                ts=event.ts,
                source_ref=f"{session_id}#{event.uuid}",
            )
    elif event.type == "assistant_message":
        if event.payload.get("partial"):
            return None
        content = event.payload.get("content", "")
        if isinstance(content, str) and content.strip():
            return Utterance(
                speaker="agent",
                text=content,
                ts=event.ts,
                source_ref=f"{session_id}#{event.uuid}",
            )
    return None


@dataclass
class _SemanticTail:
    """A bounded projection of prior raw turns for one active branch.

    An omission can freeze memory's cutoff for the rest of a long session.
    Keep one extra completed turn for the omitted-through reference and keep
    the open turn separate: another interjection may still be appended to it.
    """

    indexed: int = 0
    positions: dict[str, int] = field(default_factory=dict)
    start: int = 0
    cursor: int = 0
    closed: deque[SemanticUpdateTurn] = field(default_factory=deque)
    count: int = 0
    first: str | None = None
    current: list[Utterance] = field(default_factory=list)

    def _complete(self) -> SemanticUpdateTurn | None:
        if any(item.speaker == "agent" for item in self.current):
            return SemanticUpdateTurn(utterances=tuple(self.current))
        return None

    def project(
        self,
        events: list[Event],
        session_id: str,
        targets: set[str],
        covered: str | None,
        limit: int,
    ) -> SemanticUpdateContext | None:
        for i in range(self.indexed, len(events)):
            self.positions.setdefault(events[i].uuid, i)
        self.indexed = len(events)
        end = min((self.positions[uid] for uid in targets if uid in self.positions), default=None)
        if end is None:
            return None
        boundary = self.positions.get(covered) if covered is not None else None
        start = boundary + 1 if boundary is not None and boundary < end else 0
        if start != self.start or end < self.cursor or self.closed.maxlen != limit + 1:
            self.start = self.cursor = start
            self.closed = deque(maxlen=limit + 1)
            self.count = 0
            self.first = None
            self.current.clear()
        for i in range(self.cursor, end):
            event = events[i]
            if event.type in USER_INPUT_EVENT_TYPES:
                if starts_execution(event):
                    if complete := self._complete():
                        self.closed.append(complete)
                        self.count += 1
                        self.first = self.first or complete.utterances[0].source_ref
                    self.current.clear()
            elif event.type != "assistant_message" or not self.current:
                continue
            if item := _project_utterance(event, session_id=session_id):
                self.current.append(item)
        self.cursor = end

        turns = list(self.closed)
        pending = self._complete()
        if pending:
            turns.append(pending)
        return SemanticUpdateContext(
            turns=tuple(turns[-limit:]),
            covered_through_source_ref=f"{session_id}#{covered}" if covered is not None else None,
            candidate_first_source_ref=(
                self.first or (turns[0].utterances[0].source_ref if turns else None)
            ),
            candidate_last_source_ref=turns[-1].utterances[-1].source_ref if turns else None,
            range_omitted_turn_count=max(0, self.count + int(pending is not None) - limit),
            range_omitted_through_source_ref=(
                turns[-limit - 1].utterances[-1].source_ref if len(turns) > limit else None
            ),
        )
