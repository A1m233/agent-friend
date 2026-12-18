"""Validate, adopt and persist user input and edits under the existing session protection."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from ..attachments import AttachmentRef
from ..errors import AgentError
from ..message_references import (
    QuotedTextReference,
    parse_quoted_text_references,
    quoted_text_references_fingerprint,
    quoted_text_references_to_dicts,
)
from ..messages import Message
from ..sessions import (
    Event,
    Session,
)
from ..sessions.mutations import append_to_session, serialized_session
from ..sessions.steering import steered_rewrite_prefix
from ..sessions.store_types import SourceVersion
from ..tool_runtime import (
    ToolRunContext,
)

if TYPE_CHECKING:
    from ..conversation import Conversation
    from ..session_requests.user_input import UserInput
    from .pending import RequestCommit
    from .run import RunScope
    from .skills import TurnSkills

_SESSION_CONTROL_EVENT_TYPES = frozenset(
    {"persona_change", "model_change", "model_config_change", "channel_change"}
)


_IMAGE_EVIDENCE_TURN_CONTEXT = """<image_evidence_boundary>
当前用户回合包含模型可读取的图片。回答时按证据层级处理：
1. 图片中直接可见且能够看清的内容；
2. 基于画面的合理推断，但图片没有直接证明；
3. 身份、出处、作者或账号、系列期数、流行程度、时间背景和因果关系等需要图片外证据的事实。
只把第一层当作图片直接支持的事实；第二层明确体现为推断；第三层没有画面文字、用户已提供信息或外部查证支持时不要确认。精确文字和数字只转写能看清的部分，不补全模糊内容。自然回答即可，不要向用户复述这段内部规则。
证据按原有范围和方向使用：单个样本不代表整体，来源未知不能反向确认来源，结果不能证明原因、机制或动机。只保留证据完整支持的部分，不用“大概率”“可能”保留无依据内容。问题确实需要图片外的来源、身份、系列情况、传播范围、时间背景或因果关系时，先用可用的搜索工具查证；没有直接结果就停在图片能确认和不能确认的边界。只有用户明确要求提出假设时，才给少量假设并就地标明依据和不确定性。
</image_evidence_boundary>"""


def _compose_turn_context(
    turn_context: str | None,
    attachments: list[AttachmentRef],
) -> str:
    """Merge caller-provided media fidelity with the current image evidence boundary."""
    parts = [turn_context.strip()] if turn_context and turn_context.strip() else []
    if any(item.kind == "image" for item in attachments):
        parts.append(_IMAGE_EVIDENCE_TURN_CONTEXT)
    return "\n\n".join(parts)


@dataclass(frozen=True)
class _RewritePlan:
    target_user_uuid: str
    target_user_content: str
    target_user_attachments: list[AttachmentRef]
    target_user_references: list[QuotedTextReference]
    inactive_event_uuids: list[str]
    prefix_events: list[Event]
    source_version: SourceVersion | None
    last_event_id: str
    delivery_checkpoint: Event | None


class TurnInputs:
    def __init__(
        self, owner: Conversation, run: RunScope, pending: RequestCommit, skills: TurnSkills
    ) -> None:
        self.run = run
        self.pending = pending
        self.skills = skills
        self.append_received_input = owner._append_received_input
        self.commit_input_checkpoint = owner._commit_input_checkpoint
        self.control_event_callback = owner._control_event_callback
        self._memory = owner._memory
        self._session = owner._session
        self._session_file_inputs = owner._session_file_inputs
        self._session_model_history = owner._session_model_history
        self._source_operations = owner._source_operations
        self._store = owner._store
        self.validate_references = owner._validate_references_for_session

    def edit_base_version(self) -> SourceVersion | None:
        version = getattr(self._store, "edit_base_version", None)
        return (
            cast(SourceVersion, version(self._session.session_id)) if version is not None else None
        )

    def latest_active_user_rewrite_plan(
        self,
        *,
        expected_user_uuid: str | None,
        expected_user_content: str | None,
        expected_reference_fingerprint: str | None,
        delivery_checkpoint: Event | None,
    ) -> _RewritePlan:
        active_events = self._session.active_events
        if delivery_checkpoint is not None:
            active_events.append(delivery_checkpoint)
        target_idx: int | None = None
        for idx in range(len(active_events) - 1, -1, -1):
            if active_events[idx].type in {"user_message", "user_input_received"}:
                target_idx = idx
                break
        if target_idx is None:
            raise AgentError("当前会话没有可编辑重发的用户消息")

        target = active_events[target_idx]
        if expected_user_uuid is not None and target.uuid != expected_user_uuid:
            raise AgentError("最后一条用户消息已变化，请刷新后再编辑重发")
        content = target.payload.get("content", "")
        if not isinstance(content, str):
            content = ""
        if expected_user_content is not None and content != expected_user_content:
            raise AgentError("最后一条用户消息已变化，请刷新后再编辑重发")

        try:
            references = parse_quoted_text_references(target.payload.get("references", []))
        except ValueError as exc:
            raise AgentError(f"最后一条用户消息的引用数据已损坏: {exc}") from exc
        if (
            expected_reference_fingerprint is not None
            and quoted_text_references_fingerprint(references) != expected_reference_fingerprint
        ):
            raise AgentError("最后一条用户消息的引用已变化，请刷新后再编辑重发")

        attachments = [
            AttachmentRef.from_dict(item)
            for item in target.payload.get("attachments", [])
            if isinstance(item, dict)
        ]
        prefix, inactive = steered_rewrite_prefix(
            active_events, target_idx, control_types=_SESSION_CONTROL_EVENT_TYPES
        )
        return _RewritePlan(
            target_user_uuid=target.uuid,
            target_user_content=content,
            target_user_attachments=attachments,
            target_user_references=references,
            inactive_event_uuids=inactive,
            prefix_events=prefix,
            source_version=self.edit_base_version(),
            last_event_id=self._session.events[-1].uuid,
            delivery_checkpoint=delivery_checkpoint,
        )

    def commit_edited_input(
        self,
        plan: _RewritePlan,
        prefix: list[Message],
        text: str,
        attachments: list[AttachmentRef],
        references: list[QuotedTextReference],
        *,
        cancel_check: Callable[[], None] | None,
    ) -> str:
        user_id = str(uuid4())
        marker = Event(
            type="turn_rewrite",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={
                "reason": "edit_resend_latest",
                "target_user_uuid": plan.target_user_uuid,
                "inactive_event_uuids": list(plan.inactive_event_uuids),
                "replacement_text_sha256": sha256(text.encode("utf-8")).hexdigest(),
                "replacement_user_uuid": user_id,
            },
            meta=self.run.event_meta({"model": self.run.model_id()}),
        )
        events = [marker]
        if plan.delivery_checkpoint is not None:
            events.append(replace(plan.delivery_checkpoint, ts=datetime.now(UTC)))
        if catalog := self.skills.skill_catalog_state_event():
            events.append(catalog)
        user = self.user_event(
            text, attachments=attachments, references=references, event_id=user_id
        )
        events.extend([user, *self.skills.skill_context_events(user.uuid)])
        session_id = self._session.session_id
        with serialized_session(session_id):
            if (
                plan.source_version != self.edit_base_version()
                or plan.last_event_id != self._session.events[-1].uuid
            ):
                raise AgentError("会话历史已变化，请刷新后再编辑重发")
            memory = self._memory if self._memory is not None else self._source_operations
            if memory is not None:
                memory.prepare_source_rewrite(
                    session_id,
                    marker.uuid,
                    set(plan.inactive_event_uuids),
                    source_order=[event.uuid for event in self._session.events],
                    creation_identity=self._session.created_at.isoformat(),
                )
            try:
                self.pending.commit_user_input(
                    prefix, user.uuid, edit_events=events, cancel_check=cancel_check
                )
            except BaseException:
                # An I/O error can follow publication. Only abort a prepared memory
                # change when the authoritative store proves the intent was absent.
                if memory is not None:
                    published = getattr(self._store, "edit_published", None)
                    if published is not None:
                        if published(session_id, marker.uuid):
                            memory.finish_source_rewrite(session_id, marker.uuid)
                        else:
                            memory.abort_source_rewrite(session_id, marker.uuid)
                raise
            if memory is not None:
                memory.finish_source_rewrite(session_id, marker.uuid)
        return user.uuid

    def user_event(
        self,
        content: str,
        *,
        attachments: list[AttachmentRef] | None = None,
        references: list[QuotedTextReference] | None = None,
        event_id: str | None = None,
        request_source: dict[str, Any] | None = None,
    ) -> Event:
        payload: dict[str, Any] = {"content": content}
        if request_source is not None:
            payload["request_source"] = dict(request_source)
        if attachments:
            payload["attachments"] = [item.to_dict() for item in attachments]
        if references:
            payload["references"] = quoted_text_references_to_dicts(references)
        return Event(
            type="user_message",
            uuid=event_id or str(uuid4()),
            ts=datetime.now(UTC),
            payload=payload,
            meta=self.run.event_meta({"model": self.run.model_id()}),
        )

    def append_user_event(
        self,
        content: str,
        *,
        attachments: list[AttachmentRef] | None = None,
        references: list[QuotedTextReference] | None = None,
        event_id: str | None = None,
        request_source: dict[str, Any] | None = None,
    ) -> str:
        event = self.user_event(
            content,
            attachments=attachments,
            references=references,
            event_id=event_id,
            request_source=request_source,
        )
        append_to_session(self._store, self._session, event)
        return event.uuid

    def current_tool_user_events(self, start: int | None) -> list[Event]:
        if start is None:
            return []
        rows = self._session.events_in_range(
            start, len(self._session.events), frozenset({"user_message", "input_applied"})
        )
        if all(row.type == "user_message" for _, row in rows):
            return [row for _, row in rows]
        # A receipt can predate the turn. Only its application in this range
        # grants a tool access to the input, in the model's adoption order.
        ids = {row.uuid for _, row in rows if row.type == "user_message"}
        for _, row in rows:
            if row.type == "input_applied":
                ids.update(row.payload["message_ids"])
        selected: list[Event] = []
        for row in self._session.reversed_review_events():
            if row.type == "user_message" and row.uuid in ids:
                selected.append(row)
                ids.remove(row.uuid)
                if not ids:
                    break
        selected.reverse()
        return selected

    def received_delivery_checkpoint(
        self, *, run_id: str | None, before: str | None = None
    ) -> Event | None:
        ids = self._session.delivery_events_before(before)
        if not ids:
            return None
        return Event(
            type="delivery_applied",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={"delivery_event_ids": ids},
            meta={"run_id": run_id},
        )

    def apply_received_deliveries(self, *, before: str | None = None) -> None:
        checkpoint = self.received_delivery_checkpoint(before=before, run_id=self.run.run_id)
        if checkpoint is not None:
            self.commit_input_checkpoint(checkpoint)

    def adopt(
        self,
        messages: tuple[UserInput, ...],
        context: ToolRunContext,
        cancel_check: Callable[[], None] | None,
    ) -> None:
        for message in messages:
            context.register_user_text_evidence(
                message.text, source_event_uuid=message.message_id, persistable_only=False
            )
            if message.attachments and self._session_file_inputs is not None:
                self._session_file_inputs.prepare(message.message_id, cancel_check)
            extra = _compose_turn_context(message.turn_context, list(message.attachments))
            if extra:
                self._session_model_history.append(
                    [
                        Message(
                            role="system",
                            content=extra,
                            meta={
                                "model_only": True,
                                "synthetic": "turn_context_override",
                                "prompt_cache_domain": "runtime",
                            },
                        )
                    ]
                )
            self.skills.adopt(message, context)

    def append_system_trigger_event(
        self,
        *,
        source_kind: str,
        system_prompt_addendum: str,
        output_visibility: str,
        presentation: str,
        event_metadata: dict[str, Any] | None = None,
    ) -> None:
        """落 ``system_trigger`` 事件（014）：non-user 触发轮的 marker。

        默认与 ``compaction`` 一样不参与 :attr:`Session.messages` 派生，避免污染
        历史；仅修复前缺少 ``todo_reminder`` 固定事件的 IM Reminder 会被
        :class:`Session` 合成只读已投递状态。session 文件始终可回放审计。
        """
        meta = self.run.event_meta()
        if event_metadata:
            meta.update(event_metadata)
        event = Event(
            type="system_trigger",
            uuid=str(uuid4()),
            ts=datetime.now(UTC),
            payload={
                "source_kind": source_kind,
                "system_prompt_addendum": system_prompt_addendum,
                "output_visibility": output_visibility,
                "presentation": presentation,
            },
            meta=meta,
        )
        append_to_session(self._store, self._session, event)

    def append_memory_observation_event(
        self,
        *,
        uuid: str,
        ts: datetime,
        text: str,
        source_kind: str,
        persona_id: str,
    ) -> None:
        """落 ``memory_observation`` 事件（014）：silent turn 的产物 marker。

        payload 含 LLM 反思文本，**不进入** :attr:`Session.messages` 派生（与
        ``system_trigger`` / ``compaction`` 同模式）。文件回放可见，便于复盘
        agent 自己对自己说了什么；下次 LLM 上下文构造看不到，避免"用户没听过"
        的内容污染对话历史。
        """
        event = Event(
            type="memory_observation",
            uuid=uuid,
            ts=ts,
            payload={
                "text": text,
                "source_kind": source_kind,
                "persona_id": persona_id,
            },
            meta=self.run.event_meta(),
        )
        append_to_session(self._store, self._session, event)

    @property
    def session(self) -> Session:
        return self._session

    def append_receipt(self, event: Event) -> None:
        append_to_session(self._store, self._session, event)

    def select_destination(self, message: UserInput) -> None:
        self.run.surface = message.surface
        self.run.destination = message.interaction_destination_id
