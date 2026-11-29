"""Verify quoted message anchors against authoritative events in the same session."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from ..errors import AgentError
from .model import QuotedTextReference

if TYPE_CHECKING:
    from ..sessions.events import Event


def validate_reference_sources(
    references: Sequence[QuotedTextReference], events_by_uuid: Mapping[str, Event]
) -> list[QuotedTextReference]:
    validated: list[QuotedTextReference] = []
    for reference in references:
        if reference.source.kind == "external_message":
            validated.append(reference)
            continue
        source = events_by_uuid.get(reference.source.message_event_uuid or "")
        if source is None:
            raise AgentError("引用来源不属于当前会话或已经不可访问")
        if reference.locator.kind == "text_range":
            source = events_by_uuid.get(reference.source.text_block_id or "")
            if source is None:
                raise AgentError("引用文本块不属于当前会话或已经不可访问")
        if source.type not in {"user_message", "user_input_received", "assistant_message"}:
            raise AgentError("引用只能指向用户或 Agent 的文本消息")
        validated.append(
            reference.with_source_role(
                "assistant" if source.type == "assistant_message" else "user"
            )
        )
    return validated
